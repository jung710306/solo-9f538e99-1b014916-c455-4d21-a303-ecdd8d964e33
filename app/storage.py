"""Shared artifact volume storage layer.

Design rules
------------
* Every artifact project lives under ``$ARTIFACT_ROOT/projects/<name>`` on one
  data volume, so handing a directory over is a same-filesystem ``rename(2)``
  and existing hard links are preserved.
* Project usage is the sum of ``st_size`` of the distinct
  ``(st_dev, st_ino)`` pairs reachable inside the project. A hard-linked inode
  is therefore billed exactly once per project, regardless of how many links
  to it exist in that project.
* Accounting walks are **fd-relative** (``openat``-style, one directory file
  descriptor at a time, ascending via ``..`` with identity checks). A tree
  whose *full path* exceeds Linux ``PATH_MAX`` is still accounted correctly —
  only per-level readability is required. Unreadable subdirectories make the
  walk fail loudly (``accounting_failed``); usage is never silently
  under-counted, so an over-quota handover cannot slip through.
* The long accounting walk holds no project lock. The commit + post-rename
  verification section holds only the two involved project locks (acquired
  non-blocking, in a deterministic order). While a large directory is being
  verified, handovers between *other* projects still complete; a request that
  touches a busy project is rejected fast with ``project_busy`` and can be
  retried — quota is always determined against the settled state.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional


class HandoverError(Exception):
    """Raised when a handover is rejected or cannot be completed safely."""

    def __init__(self, code: str, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True)
class TreeAccount:
    """Result of walking a directory tree."""

    inodes: dict  # {(st_dev, st_ino): logical size in bytes}
    file_entries: int  # number of regular file entries (links counted)

    @property
    def usage_bytes(self) -> int:
        return sum(self.inodes.values())

    @property
    def unique_inodes(self) -> int:
        return len(self.inodes)


# Open directories read-only, and never follow a symlink that was swapped in
# concurrently (O_NOFOLLOW -> ELOOP instead of escaping the tree).
_DIR_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

# Errors that mean "the entry vanished / was swapped while we were walking":
# a concurrent rename is in progress, so the entry is simply skipped. The
# commit-time revalidation still sees a consistent final state.
_TRANSIENT_ERRNOS = {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}


def _shorten(path: str, limit: int = 160) -> str:
    """Keep messages readable even for paths beyond PATH_MAX."""
    if len(path) <= limit:
        return path
    half = limit // 2 - 2
    return f"{path[:half]}…{path[-half:]}"


def _accounting_error(path: str, exc: OSError) -> HandoverError:
    return HandoverError(
        "accounting_failed",
        f"目录无法完整读取（{exc.strerror or exc}），核算中止: {_shorten(path)}",
        {"path": path, "errno": exc.errno, "error": str(exc)},
    )


def _fd_identity(fd: int) -> tuple:
    st = os.fstat(fd)
    return (st.st_dev, st.st_ino)


def _join_display(parent: str, name: str) -> str:
    if parent == os.sep:
        return os.sep + name
    return parent + os.sep + name


def _walk_regular_files(
    root: str,
    per_file: Optional[Callable] = None,
    dir_hook: Optional[Callable] = None,
):
    """Yield (dev, ino, size, path) for regular files only.

    The traversal is fd-relative: each syscall names a single path component
    relative to an open directory fd, so the *full* path may exceed
    ``PATH_MAX``. At most two directory fds are open at any moment (parent +
    child while descending/ascending), so arbitrarily deep trees are fine.

    Symlinks (to files or directories) are deliberately skipped: they do not
    own bytes on this volume and must not influence accounting.

    Failure semantics:

    * entries that vanish or are swapped mid-walk are skipped (a concurrent
      rename is in flight; the commit-time revalidation is authoritative);
    * a directory that cannot be opened/listed, or a file that cannot be
      stat'ed, raises ``HandoverError("accounting_failed")`` — accounting is
      never silently incomplete;
    * if ascending via ``..`` does not lead back to the directory we
      descended from, the tree was moved concurrently and
      ``HandoverError("accounting_unstable")`` is raised.

    ``per_file`` / ``dir_hook`` are test hooks invoked with the (possibly
    over-long) display path of each file / entered directory.
    """
    try:
        fd = os.open(root, _DIR_OPEN_FLAGS)
    except OSError as exc:
        if exc.errno in _TRANSIENT_ERRNOS:
            return  # root vanished or is not a real directory: empty tree
        raise _accounting_error(os.fspath(root), exc) from exc

    frames: list = []  # [(identity, display_path, pending_subdirs)] of ancestors
    path = os.fspath(root)
    pending: Optional[list] = None
    try:
        while True:
            if pending is None:
                if dir_hook is not None:
                    try:
                        dir_hook(path)
                    except OSError as exc:
                        raise _accounting_error(path, exc) from exc
                pending = []
                try:
                    names = os.listdir(fd)
                except OSError as exc:
                    raise _accounting_error(path, exc) from exc
                for name in names:
                    display = _join_display(path, name)
                    try:
                        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    except OSError as exc:
                        if exc.errno in _TRANSIENT_ERRNOS:
                            continue  # vanished mid-walk
                        raise _accounting_error(display, exc) from exc
                    if stat.S_ISREG(st.st_mode):
                        if per_file is not None:
                            per_file(display)
                        yield st.st_dev, st.st_ino, st.st_size, display
                    elif stat.S_ISDIR(st.st_mode):
                        pending.append((name, display))
            if pending:
                name, display = pending.pop(0)
                try:
                    child = os.open(name, _DIR_OPEN_FLAGS, dir_fd=fd)
                except OSError as exc:
                    if exc.errno in _TRANSIENT_ERRNOS:
                        continue  # vanished or swapped mid-walk
                    raise _accounting_error(display, exc) from exc
                frames.append((_fd_identity(fd), path, pending))
                old, fd = fd, child
                os.close(old)
                path = display
                pending = None
                continue
            if not frames:
                break  # back at the root: walk complete
            parent_id, parent_path, parent_pending = frames.pop()
            try:
                up = os.open("..", _DIR_OPEN_FLAGS, dir_fd=fd)
            except OSError as exc:
                raise _accounting_error(parent_path, exc) from exc
            os.close(fd)
            fd = -1
            if _fd_identity(up) != parent_id:
                os.close(up)
                raise HandoverError(
                    "accounting_unstable",
                    "核算期间目录树被并发移动，结果不可信，已中止",
                    {"path": parent_path},
                )
            fd = up
            path = parent_path
            pending = parent_pending
    finally:
        if fd >= 0:
            os.close(fd)


def account_tree(
    root: str,
    per_file: Optional[Callable] = None,
    dir_hook: Optional[Callable] = None,
) -> TreeAccount:
    """Account a tree, charging every inode only once."""
    inodes: dict = {}
    entries = 0
    for dev, ino, size, _path in _walk_regular_files(root, per_file, dir_hook):
        entries += 1
        key = (dev, ino)
        # Same inode always has the same size; first occurrence wins.
        if key not in inodes:
            inodes[key] = size
    return TreeAccount(inodes, entries)


def safe_component(name: str) -> str:
    """Reject anything that is not a single, safe path component."""
    if not name or not isinstance(name, str):
        raise HandoverError("invalid_name", "目录名不能为空")
    if name in (".", "..") or "/" in name or "\x00" in name or name != os.path.basename(name):
        raise HandoverError("invalid_name", f"非法目录名: {name!r}")
    return name


def _is_real_dir(path: str) -> bool:
    """True only for a real directory (not a symlink)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode)


class Store:
    """Facade over the artifact volume."""

    def __init__(self, root: str, quota_file: Optional[str] = None):
        self.root = os.path.abspath(root)
        self.projects_root = os.path.join(self.root, "projects")
        self.quota_file = quota_file or os.path.join(self.root, "config", "quotas.json")
        self._project_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._events: deque = deque(maxlen=100)
        self._events_lock = threading.Lock()
        # Test/extension hooks:
        #   accounting_callback:   invoked once before the phase-1 walk starts;
        #   per_file_callback:     invoked with each file path *during* walks;
        #   dir_open_hook:         invoked before entering each directory
        #                          (may raise OSError to simulate an
        #                          unreadable directory);
        #   verification_callback: invoked after the rename, before the
        #                          post-rename verification walk.
        self.accounting_callback: Optional[Callable[[str], None]] = None
        self.per_file_callback: Optional[Callable[[str], None]] = None
        self.dir_open_hook: Optional[Callable[[str], None]] = None
        self.verification_callback: Optional[Callable[[str], None]] = None
        self.quotas = self._load_quotas()

    # ------------------------------------------------------------------ setup
    def _load_quotas(self) -> dict:
        try:
            with open(self.quota_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return {str(k): int(v) for k, v in data.items()}
        except FileNotFoundError:
            return {}

    def _project_lock(self, name: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._project_locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._project_locks[name] = lock
            return lock

    def _project_path(self, project: str) -> str:
        safe_component(project)
        path = os.path.join(self.projects_root, project)
        if not _is_real_dir(path):
            raise HandoverError("unknown_project", f"项目不存在: {project}")
        return path

    def _account(self, path: str) -> TreeAccount:
        return account_tree(path, self.per_file_callback, self.dir_open_hook)

    # ------------------------------------------------------------------ reads
    def list_projects(self) -> list[str]:
        if not os.path.isdir(self.projects_root):
            return []
        return sorted(
            name
            for name in os.listdir(self.projects_root)
            if _is_real_dir(os.path.join(self.projects_root, name))
        )

    def project_detail(self, project: str) -> dict:
        path = self._project_path(project)
        # Read-only snapshot: do not serialise with handovers, so the console
        # stays responsive while a long verification holds the project lock.
        # ``busy`` tells the UI a handover/verification is in flight.
        busy = self._project_lock(project).locked()
        account = self._account(path)
        try:
            names = sorted(os.listdir(path))
        except OSError as exc:
            raise _accounting_error(path, exc) from exc
        dirs = []
        for name in names:
            child = os.path.join(path, name)
            if _is_real_dir(child):
                sub = self._account(child)
                dirs.append(
                    {
                        "name": name,
                        "usage_bytes": sub.usage_bytes,
                        "file_entries": sub.file_entries,
                        "unique_inodes": sub.unique_inodes,
                    }
                )
        return {
            "name": project,
            "quota_bytes": self.quotas.get(project),
            "usage_bytes": account.usage_bytes,
            "available_bytes": (
                self.quotas[project] - account.usage_bytes
                if project in self.quotas
                else None
            ),
            "unique_inodes": account.unique_inodes,
            "file_entries": account.file_entries,
            "directories": dirs,
            "busy": busy,
        }

    def overview(self) -> list[dict]:
        """One entry per project; a project that cannot be fully accounted is
        reported with an explicit error instead of a silently low usage."""
        out = []
        for name in self.list_projects():
            try:
                out.append(self.project_detail(name))
            except HandoverError as exc:
                out.append(
                    {
                        "name": name,
                        "error": exc.code,
                        "error_message": exc.message,
                        "quota_bytes": self.quotas.get(name),
                        "usage_bytes": None,
                        "available_bytes": None,
                        "unique_inodes": None,
                        "file_entries": None,
                        "directories": [],
                        "busy": self._project_lock(name).locked(),
                    }
                )
        return out

    def events(self) -> list[dict]:
        with self._events_lock:
            return list(self._events)

    def _record(self, event: dict) -> None:
        event.setdefault(
            "timestamp",
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        with self._events_lock:
            event["id"] = len(self._events) + 1
            self._events.append(event)

    def _reject(
        self, source: str, target: str, directory: str, err: HandoverError
    ) -> HandoverError:
        """Record a failed handover event and return the error to raise."""
        self._record(
            {
                "type": "handover",
                "status": "failed",
                "from": source,
                "to": target,
                "directory": directory,
                "code": err.code,
                "message": err.message,
            }
        )
        return err

    # ---------------------------------------------------------------- handover
    def _try_lock_projects(self, *names: str) -> list:
        """Acquire the named project locks non-blocking, in sorted order.

        Fails fast with ``project_busy`` so that e.g. a small handover between
        two other projects is never queued behind a long verification of an
        unrelated one — the caller is simply told to retry.
        """
        acquired: list = []
        try:
            for name in sorted(set(names)):
                lock = self._project_lock(name)
                if not lock.acquire(blocking=False):
                    raise HandoverError(
                        "project_busy",
                        f"项目 {name} 正在移交或复核中，请稍后重试",
                        {"project": name, "retry": True},
                    )
                acquired.append(lock)
        except BaseException:
            for lock in acquired:
                lock.release()
            raise
        return acquired

    @staticmethod
    def _confirm_location(src_dir: str, dst_dir: str) -> str:
        """Where the directory verifiably is right now (for manual checks)."""
        at_dst = _is_real_dir(dst_dir)
        at_src = _is_real_dir(src_dir)
        if at_dst and not at_src:
            return "target"
        if at_src and not at_dst:
            return "source"
        return "unknown"

    def handover(self, source: str, target: str, directory: str) -> dict:
        """Move artifact ``directory`` from ``source`` project to ``target``.

        On failure (quota, name conflict, unreadable tree, vanished source,
        failed verification) the source directory is left untouched in the
        source project; if the post-rename rollback itself fails, the error
        reports the directory's confirmable location for manual inspection.
        """
        safe_component(source)
        safe_component(target)
        safe_component(directory)
        if source == target:
            raise HandoverError(
                "invalid_handover", "接手项目必须与来源项目不同"
            )

        src_root = self._project_path(source)
        dst_root = self._project_path(target)
        src_dir = os.path.join(src_root, directory)
        dst_dir = os.path.join(dst_root, directory)
        if not _is_real_dir(src_dir):
            raise HandoverError(
                "directory_not_found",
                f"来源项目中不存在目录: {directory}",
            )

        # Phase 1: the potentially long accounting walk. No project locks are
        # held here, so other handovers targeting other projects (including
        # the same target project) can commit concurrently. If the tree
        # cannot be read completely, the handover is rejected *before* the
        # rename and the source is left untouched.
        if self.accounting_callback is not None:
            self.accounting_callback(src_dir)
        try:
            planned = self._account(src_dir)
        except HandoverError as exc:
            raise self._reject(source, target, directory, exc)

        # Phase 2: short commit + verification section, holding only the two
        # involved project locks (non-blocking, sorted: no deadlocks).
        try:
            locks = self._try_lock_projects(source, target)
        except HandoverError as exc:
            raise self._reject(source, target, directory, exc)
        try:
            # Revalidate against commit-time state, not accounting-time.
            if not _is_real_dir(src_dir):
                raise self._reject(
                    source,
                    target,
                    directory,
                    HandoverError(
                        "directory_not_found",
                        f"目录在移交前已被移走: {directory}",
                    ),
                )

            try:
                current = self._account(src_dir)
            except HandoverError as exc:
                raise self._reject(source, target, directory, exc)
            revalidated = current.inodes != planned.inodes
            planned = current

            if os.path.lexists(dst_dir):
                raise self._reject(
                    source,
                    target,
                    directory,
                    HandoverError(
                        "name_conflict",
                        f"目标项目已存在同名目录: {directory}",
                        {"conflict_path": dst_dir},
                    ),
                )

            # Quota is determined against the settled state: both project
            # locks are held, so no other handover can be mid-flight here.
            try:
                src_before = self._account(src_root)
                dst_before = self._account(dst_root)
            except HandoverError as exc:
                raise self._reject(source, target, directory, exc)

            # Inodes the target already owns (possibly via hard links)
            # must not be billed again.
            union_inodes = dict(dst_before.inodes)
            shared_keys = set(union_inodes).intersection(planned.inodes)
            shared_bytes = sum(planned.inodes[k] for k in shared_keys)
            union_inodes.update(planned.inodes)
            projected_usage = sum(union_inodes.values())
            delta_bytes = projected_usage - dst_before.usage_bytes

            quota = self.quotas.get(target)
            if quota is not None and projected_usage > quota:
                raise self._reject(
                    source,
                    target,
                    directory,
                    HandoverError(
                        "quota_exceeded",
                        (
                            f"移交后 {target} 用量 {projected_usage} 字节 "
                            f"超过配额 {quota} 字节"
                        ),
                        {
                            "quota_bytes": quota,
                            "current_usage_bytes": dst_before.usage_bytes,
                            "projected_usage_bytes": projected_usage,
                            "delta_bytes": delta_bytes,
                        },
                    ),
                )

            # Same volume -> atomic rename, hard links survive intact.
            try:
                os.rename(src_dir, dst_dir)
            except OSError as exc:
                raise self._reject(
                    source,
                    target,
                    directory,
                    HandoverError("rename_failed", f"目录移动失败: {exc}"),
                ) from exc

            # Verify the post-rename reality matches the prediction. The
            # verification walk is fd-relative, so a directory whose path
            # became over-long by moving into a longer-named project is
            # still fully accounted.
            verify_error: Optional[HandoverError] = None
            dst_after: Optional[TreeAccount] = None
            if self.verification_callback is not None:
                try:
                    self.verification_callback(dst_root)
                except Exception as exc:  # noqa: BLE001 - test hook seam
                    verify_error = HandoverError(
                        "verification_failed", f"复核阶段出现异常: {exc}"
                    )
            if verify_error is None:
                try:
                    dst_after = self._account(dst_root)
                except HandoverError as exc:
                    verify_error = exc
                else:
                    if dst_after.inodes != union_inodes:
                        verify_error = HandoverError(
                            "verification_failed",
                            "移交后用量与核算结果不一致",
                        )
            if verify_error is not None:
                # Best-effort rollback so the source never silently loses
                # a directory.
                rollback_error = None
                try:
                    os.rename(dst_dir, src_dir)
                    rolled_back = True
                except OSError as exc:
                    rolled_back = False
                    rollback_error = str(exc)
                location = self._confirm_location(src_dir, dst_dir)
                location_text = {
                    "target": f"接手项目 {target}",
                    "source": f"来源项目 {source}",
                    "unknown": "无法确认的位置",
                }[location]
                details = {
                    "rolled_back": rolled_back,
                    "expected_bytes": projected_usage,
                    "actual_bytes": (
                        dst_after.usage_bytes if dst_after is not None else None
                    ),
                    "directory_location": location,
                    "manual_check_required": not rolled_back,
                }
                if rollback_error:
                    details["rollback_error"] = rollback_error
                if verify_error.details:
                    details["verify_error"] = verify_error.details
                raise self._reject(
                    source,
                    target,
                    directory,
                    HandoverError(
                        "verification_failed",
                        (
                            "移交后复核未通过，目录已移回来源项目"
                            if rolled_back
                            else (
                                "移交后复核未通过且无法移回来源项目；"
                                f"当前可确认目录位于{location_text}，请人工核查"
                            )
                        ),
                        details,
                    ),
                )

            src_after = self._account(src_root)
        finally:
            for lock in locks:
                lock.release()

        result = {
            "status": "ok",
            "from": source,
            "to": target,
            "directory": directory,
            "moved_path": dst_dir,
            "revalidated_at_commit": revalidated,
            "moved_file_entries": planned.file_entries,
            "moved_unique_inodes": planned.unique_inodes,
            "shared_inodes": len(shared_keys),
            "shared_bytes": shared_bytes,
            "delta_bytes": delta_bytes,
            "before": {
                source: {"usage_bytes": src_before.usage_bytes},
                target: {"usage_bytes": dst_before.usage_bytes},
            },
            "after": {
                source: {"usage_bytes": src_after.usage_bytes},
                target: {"usage_bytes": dst_after.usage_bytes},
            },
        }
        self._record(
            {
                "type": "handover",
                "status": "success",
                "from": source,
                "to": target,
                "directory": directory,
                "delta_bytes": delta_bytes,
                "shared_bytes": shared_bytes,
            }
        )
        return result
