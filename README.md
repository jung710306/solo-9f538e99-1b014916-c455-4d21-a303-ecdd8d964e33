# 共享制品盘 · 目录移交台

同一数据卷上的多个制品项目通过**硬链接**共用文件。本服务提供 Flask 网页，
查看各项目配额/用量，并把制品目录在项目之间移交。

## 计费模型

- 项目用量 = 项目目录下所有可达**常规文件**按 `(st_dev, st_ino)` 去重后的
  `st_size` 之和。同一 inode 在一个项目内无论有多少个硬链接，只计一次逻辑字节。
- 跨项目的硬链接各自独立计费（两个项目都看得到这份文件），但磁盘只占一份。
- 符号链接不计入（不拥有本卷字节）。
- **不受全路径长度限制**：核算是 fd 相对的逐级遍历（openat 风格，任意时刻
  最多两个目录 fd，经 `..` 回溯并校验 inode 身份）。只要每一级目录可读，
  即使全路径超过 Linux `PATH_MAX`（4096 字节）也能正确按 inode 去重计费。
- **读不全就报错，绝不少计**：任何打不开/列不出/stat 不到的目录或文件都会
  让核算以 `accounting_failed` 失败；项目用量读不全时接口返回错误并在网页上
  标记「核算失败」，而不是展示偏低的用量放行超额移交。

## 移交语义

1. **核算阶段不持锁**：遍历来源目录统计 inode/字节，期间其他项目（甚至同一目标
   项目）的小目录移交可以正常完成。此阶段读不全 → 直接拒绝，来源目录不动。
2. **提交 + 复核阶段只持两个项目锁**（按项目名排序、非阻塞获取，无全局提交锁）：
   - 目标已存在同名目录 → `name_conflict`，原目录留在来源项目；
   - 移交后预计用量 > 目标配额 → `quota_exceeded`，原目录留在来源项目；
   - 目标已持有的 inode（硬链接共享）自动从增量中剔除（`shared_bytes`）；
   - 配额一律按**落定后的盘面**核定（锁内重新核算，不受核算期并发改动影响）。
3. **忙即提示重试**：复核大目录期间，其余项目之间的小目录移交照常完成；涉及
   复核中项目的请求立即以 `project_busy` 拒绝（HTTP 409），稍后重试即可，
   重试时按落定后的状态重新核定配额。
4. 检查通过后用同卷 `rename(2)` 移动目录——硬链接全部保留，即使移动后全路径
   超出 `PATH_MAX`（例如接手项目名更长）也能完成复核。
5. **改名后复核**：独立重算目标项目 inode 集合并与预计值比对。不一致则把目录
   移回来源项目（`verification_failed`，`rolled_back=true`）；移不回去时报错中
   给出**可确认的归属**（`directory_location`: source/target/unknown）并标记
   `manual_check_required`，提示人工核查。

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 命名卷 `artifact-data` 挂载到容器 `/data`，三个样例项目和它们共享的硬链接
  都在这一个卷上，保证移交是同文件系统 rename。
- 容器启动时 `entrypoint.sh` 幂等执行 `scripts/init_data.py` 预置样例数据，
  然后用 gunicorn（1 worker / 8 线程）启动服务。单进程保证进程内锁即为权威锁，
  线程提供真实并发。

样例项目（配额可在 `scripts/init_data.py` 调整，写入 `/data/config/quotas.json`）：

| 项目 | 配额 | 预置内容 |
| --- | --- | --- |
| project-a | 8 MiB | blueprints/、shared-assets/（logo、font） |
| project-b | 6 MiB | builds/、shared-assets/（与 a 共享 logo/font 的硬链接） |
| project-c | 3 MiB | releases/（含指向同一 logo inode 的第三个硬链接） |

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 移交台页面 |
| GET | `/api/projects` | 全部项目的配额、用量、目录清单（含 `busy` 标记；核算失败的项目带 `error`） |
| POST | `/api/handover` | 入参 `{source,target,directory}`，执行移交 |
| GET | `/api/events` | 最近 100 条移交事件（成功/失败） |

失败返回 HTTP 400/409，JSON 含 `code`：

| code | 含义 |
| --- | --- |
| `quota_exceeded` | 移交后超出目标配额，来源未动 |
| `name_conflict` | 目标已有同名目录，来源未动 |
| `directory_not_found` | 来源目录不存在或移交前被移走 |
| `invalid_name` / `invalid_handover` / `unknown_project` | 请求参数问题 |
| `accounting_failed` / `accounting_unstable` | 目录读不全 / 核算期被并发移动，已在改名前拒绝 |
| `project_busy` | 涉及的项目正在移交/复核，请稍后重试 |
| `verification_failed` | 改名后复核未通过；`details.rolled_back` 表示是否已移回，`directory_location` 给出可确认归属 |
| `rename_failed` | 底层 rename 失败 |

## 自测

```bash
# 容器内（推荐，等价于 Compose 环境）
docker compose run --rm artifact-console python /app/scripts/selftest.py

# 或本地（仅需 Python 3.11，自测只用标准库）
python scripts/selftest.py
```

自测使用独立临时目录，不触碰演示数据，覆盖：inode 去重、跨项目硬链接、
rename 后硬链接保留、超额/重名拒绝且来源不动、共享 inode 增量剔除、
大目录核算期间小目录并发先入同一目标、同来源竞争一成一败、非法路径拒绝、
核算期来源改动按提交时重算、**全路径超 PATH_MAX 的深目录移交到长名项目**
（含硬链接保留与共享 inode 免计）、**读不到的子目录拒绝移交且不少计用量**、
**复核失败回滚**、**回滚失败报告可确认归属并提示人工核查**、**复核大目录时
其他项目间小目录先行且忙项目提示重试**。

## 目录结构

```
app/storage.py            存储层：fd 相对遍历计费、项目锁、移交与复核
app/web.py                Flask API
app/templates/index.html  移交台页面（原生 JS）
scripts/init_data.py      幂等预置三个样例项目与硬链接
scripts/selftest.py       自测套件
Dockerfile / docker-compose.yml / entrypoint.sh
```
