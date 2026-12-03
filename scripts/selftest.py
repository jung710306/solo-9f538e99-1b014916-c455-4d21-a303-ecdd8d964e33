"""Self-test suite for the shared artifact volume.

Run inside the container (or locally with the app on PYTHONPATH)::

    python scripts/selftest.py

The suite uses its own throw-away artifact root, so it never touches the
seeded demo data. It verifies:

  1. per-project inode de-duplication (one inode billed once per project)
  2. cross-project hard links bill independently but consume no extra inode
  3. a successful handover is a same-volume rename that preserves hard links
  4. quota rejection leaves the source directory exactly where it was
  5. name-conflict rejection leaves the source directory exactly where it was
  6. shared inodes are not double-billed on handover (shared-bytes delta)
  7. concurrency: a small handover completes while a large accounting walk is
     still running, and both projects end in a consistent state
  8. concurrency: two handovers racing for the same source directory, one
     wins and the other fails cleanly
  9. unsafe path components are rejected
 10. mid-walk source modification is re-accounted at commit time
 11. trees whose full path exceeds PATH_MAX are accounted per-inode and
     survive handover to a longer-named project with hard links intact
 12. an unreadable subdirectory fails accounting loudly: the handover is
     rejected before the rename and usage is never silently under-counted
 13. post-rename verification failure rolls the directory back to the source
 14. if the rollback itself fails, the error reports the confirmable
     location of the directory and asks for a manual check
 15. while a large directory is being verified, a small handover between two
     other projects completes first; a request touching the busy target is
     told to retry, and after the state settles quota is re-evaluated
"""

from __future__ import annotations

import errno
import json
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from storage import HandoverError, Store, account_tree  # noqa: E402

PASS = 0
FAIL = 0

PATH_MAX = 4096


def check(label: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label} {detail}")


def write(path: str, size: int, tag: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    line = f"t:{tag}\n".encode()
    with open(path, "wb") as fh:
        left = size
        while left:
            chunk = line[: min(left, len(line))]
            fh.write(chunk)
            left -= len(chunk)


def link(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.link(src, dst)


def new_store(root: str, quotas: dict | None = None) -> Store:
    os.makedirs(os.path.join(root, "projects"), exist_ok=True)
    cfg = os.path.join(root, "config")
    os.makedirs(cfg, exist_ok=True)
    with open(os.path.join(cfg, "quotas.json"), "w", encoding="utf-8") as fh:
        json.dump(quotas or {}, fh)
    return Store(root=root)


# ----------------------------------------------------------- deep-tree utils
# Trees whose full path exceeds PATH_MAX cannot be created or accessed via
# normal path strings; every operation names one component relative to an
# open directory fd (openat-style), exactly like the storage layer's walk.

def deep_open(root: str, parts: list[str]) -> int:
    """Open root/parts[0]/.../parts[-1] component by component; returns fd."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    for part in parts:
        nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
        os.close(fd)
        fd = nxt
    return fd


def deep_mkdirs(root: str, parts: list[str]) -> None:
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts:
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nxt
    finally:
        os.close(fd)


def deep_write(root: str, parts: list[str], name: str, size: int, tag: str) -> None:
    fd = deep_open(root, parts)
    try:
        fdo = os.open(name, os.O_WRONLY | os.O_CREAT, 0o644, dir_fd=fd)
        try:
            line = f"t:{tag}\n".encode()
            left = size
            while left:
                chunk = line[: min(left, len(line))]
                os.write(fdo, chunk)
                left -= len(chunk)
        finally:
            os.close(fdo)
    finally:
        os.close(fd)


def deep_link(root_a: str, parts_a: list[str], name_a: str,
              root_b: str, parts_b: list[str], name_b: str) -> None:
    fd_a = deep_open(root_a, parts_a)
    try:
        fd_b = deep_open(root_b, parts_b)
        try:
            os.link(name_a, name_b, src_dir_fd=fd_a, dst_dir_fd=fd_b)
        finally:
            os.close(fd_b)
    finally:
        os.close(fd_a)


def deep_stat(root: str, parts: list[str], name: str):
    fd = deep_open(root, parts)
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    finally:
        os.close(fd)


# --------------------------------------------------------------------- tests
def test_inode_dedup(root: str) -> None:
    print("\n[1] 项目内 inode 去重计费")
    store = new_store(root)
    p = os.path.join(root, "projects", "p1")
    write(os.path.join(p, "d", "a.bin"), 5_000, "a")
    write(os.path.join(p, "d", "b.bin"), 7_000, "b")
    link(os.path.join(p, "d", "a.bin"), os.path.join(p, "d", "a-link.bin"))
    write(os.path.join(p, "e", "c.bin"), 3_000, "c")
    link(os.path.join(p, "d", "b.bin"), os.path.join(p, "e", "b-link.bin"))

    detail = store.project_detail("p1")
    # inodes: a(5000), b(7000), c(3000) -> 15000 from 5 file entries
    check("项目用量按唯一 inode 计 = 15000", detail["usage_bytes"] == 15_000,
          f"got {detail['usage_bytes']}")
    check("唯一 inode 数 = 3", detail["unique_inodes"] == 3,
          f"got {detail['unique_inodes']}")
    check("文件条目仍为 5（硬链接各算一个条目）", detail["file_entries"] == 5,
          f"got {detail['file_entries']}")
    d = next(x for x in detail["directories"] if x["name"] == "d")
    check("子目录 d 同样去重 = 12000", d["usage_bytes"] == 12_000,
          f"got {d['usage_bytes']}")


def test_cross_project_links(root: str) -> None:
    print("\n[2] 跨项目硬链接：各项目独立计费")
    store = new_store(root)
    pa = os.path.join(root, "projects", "alpha")
    pb = os.path.join(root, "projects", "beta")
    write(os.path.join(pa, "data", "shared.bin"), 100_000, "s")
    write(os.path.join(pa, "data", "own.bin"), 40_000, "o")
    link(
        os.path.join(pa, "data", "shared.bin"),
        os.path.join(pb, "inbox", "shared.bin"),
    )
    a = store.project_detail("alpha")
    b = store.project_detail("beta")
    check("alpha 计费 140000", a["usage_bytes"] == 140_000, f"got {a['usage_bytes']}")
    check("beta 计费 100000", b["usage_bytes"] == 100_000, f"got {b['usage_bytes']}")
    ino_a = os.stat(os.path.join(pa, "data", "shared.bin")).st_ino
    ino_b = os.stat(os.path.join(pb, "inbox", "shared.bin")).st_ino
    check("两文件确为同一 inode", ino_a == ino_b, f"{ino_a} != {ino_b}")
    check("磁盘链接计数 = 2",
          os.stat(os.path.join(pb, "inbox", "shared.bin")).st_nlink == 2)


def test_successful_handover_preserves_links(root: str) -> None:
    print("\n[3] 成功移交：同卷 rename，硬链接保留")
    store = new_store(root, quotas={"alpha": 10 ** 9, "beta": 10 ** 9})
    pa = os.path.join(root, "projects", "alpha")
    pb = os.path.join(root, "projects", "beta")
    write(os.path.join(pa, "ship", "f1.bin"), 9_000, "f1")
    write(os.path.join(pa, "keep", "f2.bin"), 2_000, "f2")
    link(os.path.join(pa, "ship", "f1.bin"),
         os.path.join(pa, "keep", "f1-link.bin"))
    # External hard link into the moving directory must survive the rename.
    write(os.path.join(pb, "other", "anchor.bin"), 5_000, "anchor")
    link(os.path.join(pb, "other", "anchor.bin"),
         os.path.join(pa, "ship", "anchor-link.bin"))

    before_dev = os.stat(os.path.join(pa, "ship", "f1.bin")).st_dev
    before_ino = os.stat(os.path.join(pa, "ship", "f1.bin")).st_ino
    result = store.handover("alpha", "beta", "ship")

    check("接口返回成功", result["status"] == "ok")
    check("来源目录已消失", not os.path.exists(os.path.join(pa, "ship")))
    check("目标目录已存在", os.path.isdir(os.path.join(pb, "ship")))
    st = os.stat(os.path.join(pb, "ship", "f1.bin"))
    check("移动后 inode 不变（硬链接保留）", st.st_ino == before_ino)
    check("移动后仍在同一设备/卷", st.st_dev == before_dev)
    check("指向同 inode 的跨项目链接仍有效",
          os.path.exists(os.path.join(pa, "keep", "f1-link.bin"))
          and os.stat(os.path.join(pa, "keep", "f1-link.bin")).st_ino == before_ino)
    check("anchor 链接计数仍为 2",
          os.stat(os.path.join(pb, "ship", "anchor-link.bin")).st_nlink == 2)
    detail = store.project_detail("alpha")
    check("alpha 移走后用量 = 11000（f2 + f1 仍经 keep 链接计费一次）",
          detail["usage_bytes"] == 11_000, f"got {detail['usage_bytes']}")


def test_quota_rejection_keeps_source(root: str) -> None:
    print("\n[4] 超额拒绝：原目录留在来源项目")
    store = new_store(root, quotas={"small": 100_000, "big": 10 ** 9})
    ps = os.path.join(root, "projects", "small")
    pb = os.path.join(root, "projects", "big")
    write(os.path.join(pb, "bulk", "x.bin"), 80_000, "x")
    write(os.path.join(pb, "bulk", "y.bin"), 40_000, "y")
    # Target keeps unrelated content in a differently named directory so that
    # the rejection is purely the quota, not a name conflict.
    write(os.path.join(ps, "existing", "old.bin"), 10_000, "e")
    src_before = account_tree(os.path.join(pb, "bulk"))
    try:
        store.handover("big", "small", "bulk")
        check("应抛出 quota_exceeded", False)
    except HandoverError as exc:
        check("错误码 = quota_exceeded", exc.code == "quota_exceeded", exc.code)
        check("携带核算明细",
              exc.details.get("projected_usage_bytes") == 130_000
              and exc.details.get("quota_bytes") == 100_000
              and exc.details.get("current_usage_bytes") == 10_000
              and exc.details.get("delta_bytes") == 120_000,
              str(exc.details))
    check("来源 bulk 原样保留", os.path.isdir(os.path.join(pb, "bulk")))
    check("来源项目用量未变化",
          account_tree(os.path.join(pb, "bulk")).usage_bytes == src_before.usage_bytes)
    check("目标项目未新增 bulk 目录",
          not os.path.exists(os.path.join(ps, "bulk")))
    check("目标原有内容完好",
          os.path.exists(os.path.join(ps, "existing", "old.bin")))
    check("失败事件已记录",
          any(e["status"] == "failed" and e["code"] == "quota_exceeded"
              for e in store.events()))


def test_name_conflict_keeps_source(root: str) -> None:
    print("\n[5] 重名拒绝：原目录留在来源项目")
    store = new_store(root, quotas={"a": 10 ** 9, "b": 10 ** 9})
    pa = os.path.join(root, "projects", "a")
    pb = os.path.join(root, "projects", "b")
    write(os.path.join(pa, "dup", "src.bin"), 1_000, "s")
    write(os.path.join(pb, "dup", "dst.bin"), 2_000, "d")
    try:
        store.handover("a", "b", "dup")
        check("应抛出 name_conflict", False)
    except HandoverError as exc:
        check("错误码 = name_conflict", exc.code == "name_conflict", exc.code)
    check("来源 dup 原样保留",
          os.path.isdir(os.path.join(pa, "dup"))
          and os.path.exists(os.path.join(pa, "dup", "src.bin")))
    check("目标 dup 内容未被改动",
          os.path.exists(os.path.join(pb, "dup", "dst.bin"))
          and not os.path.exists(os.path.join(pb, "dup", "src.bin")))


def test_shared_inode_delta(root: str) -> None:
    print("\n[6] 共享 inode 移交时不重复计费")
    store = new_store(root, quotas={"a": 10 ** 9, "b": 10 ** 9})
    pa = os.path.join(root, "projects", "a")
    pb = os.path.join(root, "projects", "b")
    # Target already owns shared.bin via its own hard link.
    write(os.path.join(pa, "pack", "shared.bin"), 30_000, "sh")
    write(os.path.join(pa, "pack", "new.bin"), 12_000, "new")
    link(os.path.join(pa, "pack", "shared.bin"),
         os.path.join(pb, "cache", "shared.bin"))
    result = store.handover("a", "b", "pack")
    check("共享 inode 数 = 1", result["shared_inodes"] == 1,
          str(result["shared_inodes"]))
    check("共享免计字节 = 30000", result["shared_bytes"] == 30_000,
          str(result["shared_bytes"]))
    # Target had 30000, only the 12000 of genuinely new inode is added.
    check("实际增量 = 12000", result["delta_bytes"] == 12_000,
          str(result["delta_bytes"]))
    check("目标移交流量 = 42000",
          store.project_detail("b")["usage_bytes"] == 42_000)
    check("事件记录与实际一致",
          store.events()[-1]["delta_bytes"] == 12_000)


def test_concurrent_large_and_small(root: str) -> None:
    print("\n[7] 并发：大目录核算期间，小目录可先移入同一目标")
    store = new_store(
        root,
        quotas={"src": 10 ** 9, "dst": 10 ** 9, "other": 10 ** 9},
    )
    src = os.path.join(root, "projects", "src")
    dst = os.path.join(root, "projects", "dst")
    other = os.path.join(root, "projects", "other")

    # Large directory: enough files that the walk is still inside the
    # accounting callback when the small handover runs.
    big = os.path.join(src, "big")
    os.makedirs(big, exist_ok=True)
    for i in range(600):
        write(os.path.join(big, f"f{i:04d}.bin"), 4_096, f"big{i}")
    write(os.path.join(other, "small", "s.bin"), 7_000, "small")
    # Give the otherwise-empty target project a real directory entry.
    os.makedirs(os.path.join(dst, "placeholder"), exist_ok=True)

    large_entered = threading.Event()
    release_large = threading.Event()
    errors: list[BaseException] = []

    def gate(path: str) -> None:
        if os.path.basename(path.rstrip(os.sep)) == "big":
            large_entered.set()
            release_large.wait(timeout=10)

    store.accounting_callback = gate

    def large_job() -> None:
        try:
            store.handover("src", "dst", "big")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=large_job)
    t.start()
    check("大目录核算已开始且尚未提交", large_entered.wait(timeout=5))

    start = time.monotonic()
    small_result = store.handover("other", "dst", "small")
    elapsed = time.monotonic() - start
    check("小目录在大目录核算期间直接完成（未被阻塞）",
          small_result["status"] == "ok" and elapsed < 5,
          f"elapsed={elapsed:.2f}s")
    check("小目录已先落入同一目标 dst",
          os.path.isdir(os.path.join(dst, "small")))

    release_large.set()
    t.join(timeout=15)
    check("大目录核算线程正常结束", not t.is_alive())
    check("并发过程无异常", not errors, str(errors))

    # Reconcile post-handover state against a fresh full walk.
    dst_detail = store.project_detail("dst")
    expected = account_tree(dst)
    check("dst 接口用量与独立重算一致",
          dst_detail["usage_bytes"] == expected.usage_bytes,
          f"{dst_detail['usage_bytes']} != {expected.usage_bytes}")
    check("dst 同时包含 small 与 big",
          os.path.isdir(os.path.join(dst, "small"))
          and os.path.isdir(os.path.join(dst, "big")))
    check("src 中 big 已移走", not os.path.exists(os.path.join(src, "big")))
    check("other 中 small 已移走",
          not os.path.exists(os.path.join(other, "small")))
    big_account = account_tree(os.path.join(dst, "big"))
    check("big 600 个文件全部到达", big_account.file_entries == 600,
          str(big_account.file_entries))
    check("成功事件数 = 2",
          sum(1 for e in store.events() if e["status"] == "success") == 2)


def test_race_same_source(root: str) -> None:
    print("\n[8] 并发：同一来源目录竞争，一成一败且无丢失")
    store = new_store(root, quotas={"s": 10 ** 9, "x": 10 ** 9, "y": 10 ** 9})
    ps = os.path.join(root, "projects", "s")
    os.makedirs(os.path.join(root, "projects", "x", "placeholder"), exist_ok=True)
    os.makedirs(os.path.join(root, "projects", "y", "placeholder"), exist_ok=True)
    write(os.path.join(ps, "hot", "h.bin"), 4_242, "h")
    outcomes: list[str] = []
    lock = threading.Lock()

    def job(target: str) -> None:
        try:
            store.handover("s", target, "hot")
            with lock:
                outcomes.append(f"{target}:ok")
        except HandoverError as exc:
            with lock:
                outcomes.append(f"{target}:{exc.code}")

    threads = [threading.Thread(target=job, args=(t,)) for t in ("x", "y")]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10)
    check("恰好一个成功", outcomes.count("x:ok") + outcomes.count("y:ok") == 1,
          str(outcomes))
    # The loser either finds the directory gone, or is told the project is
    # busy and to retry — both are clean, loss-free outcomes.
    check("另一个干净失败（directory_not_found / project_busy）",
          any(o.endswith(":directory_not_found") or o.endswith(":project_busy")
              for o in outcomes),
          str(outcomes))
    landed = [t for t in ("x", "y") if os.path.isdir(
        os.path.join(root, "projects", t, "hot"))]
    check("目录物理上只存在于一个项目", landed.__len__() == 1, str(landed))
    check("来源项目已无 hot", not os.path.exists(os.path.join(ps, "hot")))


def test_unsafe_names(root: str) -> None:
    print("\n[9] 非法路径组件拒绝")
    store = new_store(root)
    for bad in ("../etc", "a/b", "", ".", ".."):
        try:
            store.handover("s", "t", bad)
            check(f"拒绝 {bad!r}", False)
        except HandoverError as exc:
            check(f"拒绝 {bad!r}", exc.code == "invalid_name" or exc.code == "invalid_handover")
        except ValueError:
            check(f"拒绝 {bad!r}", True)


def test_concurrent_modification_revalidation(root: str) -> None:
    print("\n[10] 核算期间来源被改动：按提交时实际状态重新核算")
    store = new_store(root, quotas={"s": 10 ** 9, "t": 10 ** 9})
    ps = os.path.join(root, "projects", "s")
    pt = os.path.join(root, "projects", "t")
    os.makedirs(os.path.join(pt, "placeholder"), exist_ok=True)
    drift = os.path.join(ps, "drift")
    os.makedirs(drift, exist_ok=True)
    for i in range(300):
        write(os.path.join(drift, f"f{i:04d}.bin"), 4_096, f"f{i}")
    write(os.path.join(drift, "old.bin"), 10_000, "old")
    seen = {"count": 0}

    def mutate_mid_walk(path: str) -> None:
        # Deterministic injection point: grow the tree while it is being walked.
        seen["count"] += 1
        if seen["count"] == 50:
            write(os.path.join(drift, "new.bin"), 4_000, "new")

    store.per_file_callback = mutate_mid_walk

    expected = 300 * 4_096 + 10_000 + 4_000  # 1242800
    result = store.handover("s", "t", "drift")
    check("注入点在遍历过程中触发", seen["count"] >= 50)
    check("标记了提交时重新核算", result["revalidated_at_commit"] is True)
    check("增量按提交时实际状态 = 1242800", result["delta_bytes"] == expected,
          str(result["delta_bytes"]))
    check("目标目录含新增文件 new.bin",
          os.path.exists(os.path.join(pt, "drift", "new.bin")))
    check("目标实际用量与重新核算一致",
          store.project_detail("t")["usage_bytes"] == expected)


def test_deep_tree_beyond_path_max(root: str) -> None:
    print("\n[11] 深目录（全路径超 PATH_MAX）移交到名字更长的项目")
    long_name = "project-target-" + "long" * 40  # 175 chars, one component
    store = new_store(root, quotas={"src": 10 ** 9, long_name: 10 ** 9})
    ps = os.path.join(root, "projects", "src")
    pt = os.path.join(root, "projects", long_name)
    deep_parent = os.path.join(ps, "deep")
    os.makedirs(deep_parent, exist_ok=True)
    os.makedirs(os.path.join(pt, "anchor"), exist_ok=True)

    # Pick a depth where the source path still fits PATH_MAX but the path
    # inside the longer-named target does not (the original failure mode).
    comp = lambda i: ("d" * 100) + f"{i:04d}"  # noqa: E731
    parts: list[str] = []
    while True:
        parts = parts + [comp(len(parts))]
        dst_len = len(os.path.join(pt, "deep", *parts, "payload.bin"))
        if dst_len > PATH_MAX:
            break
    src_file = os.path.join(deep_parent, *parts, "payload.bin")
    dst_file = os.path.join(pt, "deep", *parts, "payload.bin")
    check("源侧全路径仍可按路径访问（< PATH_MAX）",
          len(src_file) < PATH_MAX, f"len={len(src_file)}")
    check("目标侧全路径超出 PATH_MAX", len(dst_file) > PATH_MAX,
          f"len={len(dst_file)}")

    deep_mkdirs(deep_parent, parts)
    deep_write(deep_parent, parts, "payload.bin", 6_000, "deep-payload")
    # A second hard link to the same inode inside the deep tree.
    deep_link(deep_parent, parts, "payload.bin", deep_parent, parts, "payload-link.bin")
    # A cross-project hard link: target already owns this inode via anchor/.
    write(os.path.join(pt, "anchor", "shared.bin"), 4_000, "shared")
    deep_link(pt, ["anchor"], "shared.bin", deep_parent, parts, "anchor-link.bin")

    ino_before = deep_stat(deep_parent, parts, "payload.bin").st_ino
    before = account_tree(deep_parent)
    check("深树可按 inode 去重计费：2 个唯一 inode",
          before.unique_inodes == 2, f"got {before.unique_inodes}")
    check("深树文件条目 = 3", before.file_entries == 3,
          f"got {before.file_entries}")
    check("深树用量 = 6000 + 4000", before.usage_bytes == 10_000,
          f"got {before.usage_bytes}")

    result = store.handover("src", long_name, "deep")
    check("移交成功（旧实现在此 500 或误判复核失败）",
          result["status"] == "ok")
    check("共享 inode（anchor-link）未重复计费",
          result["shared_inodes"] == 1 and result["shared_bytes"] == 4_000,
          f"shared={result['shared_inodes']}/{result['shared_bytes']}")
    check("实际增量 = 6000（payload）+ 0（shared 已有）",
          result["delta_bytes"] == 6_000, str(result["delta_bytes"]))

    moved = account_tree(os.path.join(pt, "deep"))
    check("移交后深树用量不变", moved.usage_bytes == before.usage_bytes,
          f"{moved.usage_bytes} != {before.usage_bytes}")
    check("移交后深树条目数不变", moved.file_entries == 3,
          str(moved.file_entries))
    st_after = deep_stat(os.path.join(pt, "deep"), parts, "payload.bin")
    check("移动后 inode 不变（硬链接保留）", st_after.st_ino == ino_before)
    check("深树内硬链接计数仍为 2", st_after.st_nlink == 2)
    check("跨项目链接在深树内仍有效",
          deep_stat(os.path.join(pt, "deep"), parts, "anchor-link.bin").st_nlink == 2)
    # Sanity: the moved file really is beyond path-based reach now.
    check("目标侧路径确实无法按全路径 stat（ENAMETOOLONG）",
          not os.path.exists(dst_file))
    try:
        os.lstat(dst_file)
        check("lstat 超长路径应抛 ENAMETOOLONG", False)
    except OSError as exc:
        check("lstat 超长路径应抛 ENAMETOOLONG",
              exc.errno == errno.ENAMETOOLONG, f"errno={exc.errno}")
    detail = store.project_detail(long_name)
    check("目标项目用量 = anchor(4000) + deep 增量(6000)",
          detail["usage_bytes"] == 10_000, f"got {detail['usage_bytes']}")
    check("来源项目 deep 已移走",
          not os.path.exists(os.path.join(ps, "deep")))


def test_unreadable_subdir_rejects(root: str) -> None:
    print("\n[12] 读不到的子目录：核算失败即拒绝，不少计用量")
    store = new_store(root, quotas={"s": 10 ** 9, "t": 10 ** 9})
    ps = os.path.join(root, "projects", "s")
    pt = os.path.join(root, "projects", "t")
    write(os.path.join(ps, "pack", "good.bin"), 5_000, "good")
    write(os.path.join(ps, "pack", "locked", "secret.bin"), 9_000, "secret")
    os.makedirs(os.path.join(pt, "placeholder"), exist_ok=True)

    # Simulate an unreadable subdirectory (chmod 000 does not stop root,
    # so the storage layer's dir hook raises EACCES like the kernel would).
    def deny_locked(path: str) -> None:
        if path.rstrip(os.sep).endswith("locked"):
            raise PermissionError(errno.EACCES, "Permission denied")

    store.dir_open_hook = deny_locked
    try:
        store.handover("s", "t", "pack")
        check("读不全应拒绝移交", False)
    except HandoverError as exc:
        check("错误码 = accounting_failed", exc.code == "accounting_failed",
              exc.code)
    check("来源 pack 原样保留",
          os.path.isdir(os.path.join(ps, "pack"))
          and os.path.exists(os.path.join(ps, "pack", "locked", "secret.bin")))
    check("目标未新增 pack", not os.path.exists(os.path.join(pt, "pack")))
    check("失败事件已记录",
          any(e["status"] == "failed" and e["code"] == "accounting_failed"
              for e in store.events()))

    # Usage reporting must fail loudly too, never silently under-count.
    try:
        store.project_detail("s")
        check("项目用量读不全应报错而非少计", False)
    except HandoverError as exc:
        check("项目用量读不全应报错而非少计",
              exc.code == "accounting_failed", exc.code)
    entry = next(p for p in store.overview() if p["name"] == "s")
    check("overview 标记核算失败而非展示偏低用量",
          entry.get("error") == "accounting_failed"
          and entry.get("usage_bytes") is None,
          str(entry.get("error")))

    # Restore readability: the handover goes through and bills everything.
    store.dir_open_hook = None
    result = store.handover("s", "t", "pack")
    check("恢复可读后移交成功", result["status"] == "ok")
    check("全部字节（含此前读不到的 9000）都计入增量",
          result["delta_bytes"] == 14_000, str(result["delta_bytes"]))


def test_verification_failure_rolls_back(root: str) -> None:
    print("\n[13] 复核失败：目录移回来源项目")
    store = new_store(root, quotas={"s": 10 ** 9, "t": 10 ** 9})
    ps = os.path.join(root, "projects", "s")
    pt = os.path.join(root, "projects", "t")
    write(os.path.join(ps, "pack", "f.bin"), 5_000, "f")
    os.makedirs(os.path.join(pt, "placeholder"), exist_ok=True)

    def tamper_after_rename(dst_root: str) -> None:
        # Out-of-band change landing in the target right after the rename.
        write(os.path.join(dst_root, "pack", "stowaway.bin"), 1_234, "stow")

    store.verification_callback = tamper_after_rename
    try:
        store.handover("s", "t", "pack")
        check("复核不一致应失败", False)
    except HandoverError as exc:
        check("错误码 = verification_failed",
              exc.code == "verification_failed", exc.code)
        check("已回滚（rolled_back=True）",
              exc.details.get("rolled_back") is True, str(exc.details))
        check("无需人工核查标记",
              exc.details.get("manual_check_required") is False)
    check("目录已移回来源项目",
          os.path.isdir(os.path.join(ps, "pack"))
          and os.path.exists(os.path.join(ps, "pack", "f.bin")))
    check("目标项目不再持有 pack", not os.path.exists(os.path.join(pt, "pack")))
    check("失败事件已记录",
          any(e["status"] == "failed" and e["code"] == "verification_failed"
              for e in store.events()))


def test_rollback_failure_reports_location(root: str) -> None:
    print("\n[14] 复核失败且移不回去：报告可确认归属，提示人工核查")
    store = new_store(root, quotas={"s": 10 ** 9, "t": 10 ** 9})
    ps = os.path.join(root, "projects", "s")
    pt = os.path.join(root, "projects", "t")
    write(os.path.join(ps, "pack", "f.bin"), 5_000, "f")
    os.makedirs(os.path.join(pt, "placeholder"), exist_ok=True)

    def tamper_and_block(dst_root: str) -> None:
        write(os.path.join(dst_root, "pack", "stowaway.bin"), 1_234, "stow")
        # A same-named *file* at the source makes the rollback rename fail.
        with open(os.path.join(ps, "pack"), "wb") as fh:
            fh.write(b"blocker")

    store.verification_callback = tamper_and_block
    try:
        store.handover("s", "t", "pack")
        check("复核不一致应失败", False)
    except HandoverError as exc:
        check("错误码 = verification_failed",
              exc.code == "verification_failed", exc.code)
        check("回滚失败（rolled_back=False）",
              exc.details.get("rolled_back") is False, str(exc.details))
        check("标记需要人工核查",
              exc.details.get("manual_check_required") is True)
        check("报告可确认归属 = target",
              exc.details.get("directory_location") == "target",
              str(exc.details))
        check("消息提示人工核查", "人工核查" in exc.message, exc.message)
    check("目录物理上仍在接手方",
          os.path.isdir(os.path.join(pt, "pack"))
          and os.path.exists(os.path.join(pt, "pack", "f.bin")))
    check("来源侧只有占位阻塞文件（目录未回来）",
          os.path.isfile(os.path.join(ps, "pack")))


def test_interleaved_handover_during_verification(root: str) -> None:
    print("\n[15] 交错移交：复核大目录时小目录先行，忙项目提示重试")
    big_bytes = 300 * 4_096          # 1_228_800
    xt_bytes = 7_000
    quotas = {
        "bigsrc": 10 ** 9,
        # Fits big exactly, but not big + xt: proves the retried request is
        # quota-checked against the settled state.
        "tgt": big_bytes + xt_bytes - 1,
        "x": 10 ** 9,
        "y": 10 ** 9,
    }
    store = new_store(root, quotas=quotas)
    p_big = os.path.join(root, "projects", "bigsrc")
    p_tgt = os.path.join(root, "projects", "tgt")
    p_x = os.path.join(root, "projects", "x")
    p_y = os.path.join(root, "projects", "y")
    big = os.path.join(p_big, "big")
    os.makedirs(big, exist_ok=True)
    for i in range(300):
        write(os.path.join(big, f"f{i:04d}.bin"), 4_096, f"big{i}")
    write(os.path.join(p_x, "xt", "xt.bin"), xt_bytes, "xt")
    write(os.path.join(p_x, "xy", "xy.bin"), 2_000, "xy")
    os.makedirs(os.path.join(p_tgt, "placeholder"), exist_ok=True)
    os.makedirs(os.path.join(p_y, "placeholder"), exist_ok=True)

    big_verifying = threading.Event()
    release_big = threading.Event()
    big_done = threading.Event()
    errors: list[BaseException] = []

    def hold_verification(root_path: str) -> None:
        if os.path.basename(root_path.rstrip(os.sep)) == "tgt":
            big_verifying.set()
            release_big.wait(timeout=15)

    store.verification_callback = hold_verification

    def big_job() -> None:
        try:
            store.handover("bigsrc", "tgt", "big")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            big_done.set()

    t = threading.Thread(target=big_job)
    t.start()
    check("大目录已进入复核阶段", big_verifying.wait(timeout=5))

    # A request touching the busy target is told to retry, fast.
    start = time.monotonic()
    try:
        store.handover("x", "tgt", "xt")
        busy_code = None
    except HandoverError as exc:
        busy_code = exc.code
    elapsed = time.monotonic() - start
    check("涉及复核中项目的请求立即提示重试（project_busy）",
          busy_code == "project_busy" and elapsed < 5,
          f"code={busy_code} elapsed={elapsed:.2f}s")
    check("xt 仍留在 x（未被移动）", os.path.isdir(os.path.join(p_x, "xt")))

    # A small handover between two other projects completes first, even
    # though x also has a pending handover destined for the busy target.
    small = store.handover("x", "y", "xy")
    check("小目录 x→y 在大目录复核期间先完成", small["status"] == "ok")
    check("xy 已落入 y", os.path.isdir(os.path.join(p_y, "xy")))
    check("大目录复核仍未结束（未被小移交干扰）", not big_done.is_set())

    release_big.set()
    t.join(timeout=20)
    check("大目录移交线程正常结束", not t.is_alive())
    check("并发过程无异常", not errors, str(errors))
    check("big 已落入 tgt", os.path.isdir(os.path.join(p_tgt, "big")))

    # Retrying the busy request now re-evaluates quota against the settled
    # state (big has landed), so it is rejected as over-quota.
    try:
        store.handover("x", "tgt", "xt")
        check("落定后重试应按新盘面核定配额（应超额拒绝）", False)
    except HandoverError as exc:
        check("落定后重试按新盘面核定配额（quota_exceeded）",
              exc.code == "quota_exceeded", exc.code)
        check("核定基准含已落定的 big（current=1228800）",
              exc.details.get("current_usage_bytes") == big_bytes,
              str(exc.details))
    check("xt 仍留在 x", os.path.isdir(os.path.join(p_x, "xt")))

    successes = [e for e in store.events() if e["status"] == "success"]
    check("事件顺序：xy 先于 big 完成",
          [e["directory"] for e in successes] == ["xy", "big"],
          str([e["directory"] for e in successes]))
    check("project_busy 已记录为失败事件",
          any(e["status"] == "failed" and e["code"] == "project_busy"
              for e in store.events()))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="artifact-selftest-") as tmp:
        tests = [
            test_inode_dedup,
            test_cross_project_links,
            test_successful_handover_preserves_links,
            test_quota_rejection_keeps_source,
            test_name_conflict_keeps_source,
            test_shared_inode_delta,
            test_concurrent_large_and_small,
            test_race_same_source,
            test_unsafe_names,
            test_concurrent_modification_revalidation,
            test_deep_tree_beyond_path_max,
            test_unreadable_subdir_rejects,
            test_verification_failure_rolls_back,
            test_rollback_failure_reports_location,
            test_interleaved_handover_during_verification,
        ]
        for idx, fn in enumerate(tests):
            case_root = os.path.join(tmp, f"case{idx}")
            os.makedirs(case_root, exist_ok=True)
            fn(case_root)
    print(f"\n结果: {PASS} 通过, {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
