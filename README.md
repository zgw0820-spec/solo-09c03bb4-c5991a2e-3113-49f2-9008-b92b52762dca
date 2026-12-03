# 冷备恢复制品仓（FastAPI + SQLite）

制品仓从冷备快照恢复期间，已紧急下架的包**任何时候都不能重新被拉取**。
本服务用两阶段恢复 + 独立下架库实现这一保证，并对坏快照和下架库失效做 fail-closed 处理。

> **WAL 冷备修复说明**：冷备的 SQLite 主文件通常是只读的，最近提交的记录可能还留在
> `registry.db-wal` 里。旧实现把快照直接 `copytree` 后用读写连接打开，并在提交时
> **直接删除 `-wal` 边车**——WAL 中已提交的记录因此被静默丢弃，接口却返回成功，
> 切换后这些包按标签查不到、按摘要下不了。当前实现改为：prepare 全程不写备份原件，
> 先复制到可写暂存，在暂存里做 WAL 崩溃恢复与 `wal_checkpoint(TRUNCATE)` 合并，
> 撕裂帧/未提交帧由 SQLite 丢弃，已提交帧并入主库后再校验、对账、提交。

## 1. 做成的功能

### 供包（任何阶段可用，受下架约束）
- `GET /v1/artifacts?name=` 制品列表，已下架制品自动过滤
- `GET /v1/artifacts/{name}/tags/{tag}` 按标签查索引；已下架与不存在同样返回 **404**
- `GET /v1/blobs/{sha256}` 按 SHA-256 摘要拉包；已下架返回 **404**，下载前重新校验摘要
- `POST /v1/artifacts`（请求体即制品内容，`X-Artifact-Name`/`X-Artifact-Tag` 头定位）上传，重复内容 409

### 紧急下架
- `POST /admin/takedowns` 按 SHA-256 下架，可带 `reason`，重复下架幂等；允许预先下架索引里尚不存在的摘要（恢复后才出现的包也能提前封死）
- `GET /admin/takedowns` 下架记录管理视图
- 下架记录存放在**独立的 `takedowns.db`**，恢复流程只换现库版本，永不写入或回滚该库

### 冷备快照恢复（两阶段，可中止）
- `POST /admin/recovery/prepare {"snapshot": "..."}`
  - **只读结构预检**：以 `immutable=1` 打开备份主库，不写主库/`-wal`/`-shm`，备份目录字节级不变（只读目录、缺失 `-shm` 也不会失败）
  - 复制快照到**可写暂存副本**，在副本上完成 WAL 崩溃恢复：撕裂帧/未提交帧丢弃，已提交帧通过 `PRAGMA wal_checkpoint(TRUNCATE)` 并入主库并删除边车，得到自包含单库
  - 对合并后的暂存单库全量校验（库可读、索引自洽、每个 blob 存在且 SHA-256 与 size 一致），并把“准备时确认的记录清单”固化为 `recovery-manifest.json`
  - **不触碰现库**，准备期间索引查询、下载、下架、上传全部照常
  - 坏快照返回 400，现库保持不变；不带 WAL 的旧快照走同一路径（checkpoint 为空操作），仍可恢复
- `POST /admin/recovery/commit`
  - 提交前再次全量校验暂存副本，并与 manifest **对账**：待上线索引丢失准备时确认的记录、冒出未确认记录，或 blob 与索引对不上，一律 **400 拒绝切换，继续用原库供包**（状态停在 preparing，可 abort 后重来）
  - 确认下架库可读
  - 暂存目录提升为新版本 `releases/r-NNNN`，通过 `os.replace` **原子换链** `current`，请求只能看到旧版或新版
  - 切换后：备份中**已提交且未下架**的包可按标签查到、按摘要下载；**未提交记录不上线**；新库仍可上传；下架记录继续生效
- `POST /admin/recovery/abort` 丢弃暂存，回到 idle
- `GET /admin/recovery`、`GET /admin/recovery/events` 状态机与事件审计
- `GET /admin/snapshots` 列出快照、标注校验结果与是否带 WAL（预置好/坏/WAL 三个快照）

### 安全兜底
- **坏快照不能替换现库**：校验失败的快照进不了暂存/提交，`current` 链接不变
- **备份原件不可变**：恢复流程从不以读写方式打开备份目录；prepare/commit/abort 前后备份文件内容与权限保持不变
- **下架记录读不到就暂停供包**：下架库丢失或损坏时，所有供包接口（列表/索引/下载/上传）返回 **503**，`/health` 标记 `paused`；恢复提交同样被 503 拒绝。下架库恢复后供包自动恢复，无需重启

## 2. 目录布局

```
data/
├── current -> releases/r-0002      # 原子切换的符号链接
├── releases/r-0001/…               # 每次提交一个完整自包含版本
│   ├── registry.db                 # 现库索引（WAL 已合并的单库，随恢复替换）
│   ├── recovery-manifest.json      # 准备时确认的记录清单（随版本审计）
│   └── blobs/<sha256>
├── takedowns.db                    # 下架记录，独立持久，不随备份回滚
├── control.db                      # 恢复状态机 + 事件审计
├── snapshots/                      # 预置冷备快照（好 / 坏 / 只读 WAL 三种）
│   └── snap-2026-12-wal/           # 主库只读：registry.db + -wal（含撕裂帧）+ -shm
└── staging/                        # prepare 暂存（可写副本，commit/abort 后清空）
```

关键不变量：
- **下架判定发生在每个供包请求上，数据源是独立的 `takedowns.db` 而不是现库**，
  所以无论 `current` 指向哪个版本，下架集合始终连续。
- **备份原件只读且永不被恢复流程写入**：所有 WAL 恢复动作都发生在 staging 的可写副本上。

## 3. 用 Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health
# 交互式 API 文档： http://127.0.0.1:8000/docs
```

数据全部持久化在宿主机 `./data`（容器内 `/data`）。重置演示环境：

```bash
./demo/reset-via-docker.sh
```

不用 Docker 时也可本地运行：

```bash
pip install -r requirements.txt
ARTIFACT_DATA_DIR=./data python -m uvicorn app.__main__:app --host 0.0.0.0 --port 8000
```

## 4. 演示：恢复与下架交错的 API 请求

```bash
./demo/demo.sh                  # 恢复 × 紧急下架交错（默认 http://127.0.0.1:8000，可重复执行）
BASE_URL=http://host:port ./demo/demo.sh

./demo/demo-wal-recovery.sh     # 带 WAL 的只读冷备恢复（本次修复的主场景）
BASE_URL=http://host:port ./demo/demo-wal-recovery.sh
```

### `demo-wal-recovery.sh` 演示的 WAL 冷备序列

预置快照 `snap-2026-12-wal` 模拟真实冷备：`registry.db` 与目录只读，
已提交的 `libwal:1.0` 只存在于 `registry.db-wal`，WAL 尾部还有一帧
撕裂（未提交）的 `libwal:0.1`。脚本依次验证：

1. 恢复前 WAL 中的包在现库 404；`GET /admin/snapshots` 标注该快照带 WAL 且只读探测通过
2. `prepare` 200，响应 `wal_recovered=true`、确认 2 条记录；备份原件零改动
3. 准备期间现库照常供包，暂存内容不影响现库（`libwal` 仍 404）
4. `commit` 原子换链
5. 切换后 `libwal:1.0` 按标签 200、按摘要 200 且内容一致
6. 未提交的 `libwal:0.1` 索引与下载均 404，发布目录里没有 `-wal/-shm` 边车
7. 新库上传新包 201 并可立即下载
8. 下架在新库继续生效（独立下架库不回滚）

### `demo.sh` 演示的恢复 × 下架交错序列

1. 正常按标签查索引、按摘要拉包
2. `prepare` 好快照（现库不动，供包照常）
3. 准备期间紧急下架两个包：一个现库/快照都有，一个仅快照里有（提前封死）
4. `commit` 原子切换
5. 切换后验证：两个已下架包索引/下载全部 404，未下架包正常，下架记录仍在
6. 对坏快照 `prepare` 被 400 拒绝、现库不受影响
7. 再 `prepare` 后 `abort`，现库保持不变

### 等价的手工请求序列

```bash
# 查索引 -> 拿摘要 -> 拉包
curl -s http://127.0.0.1:8000/v1/artifacts/libalpha/tags/1.0
curl -s -OJ http://127.0.0.1:8000/v1/blobs/<sha256>

# prepare 期间一切照常
curl -s -X POST http://127.0.0.1:8000/admin/recovery/prepare \
  -H 'Content-Type: application/json' -d '{"snapshot":"snap-2026-11-good"}'

# 恢复途中确认下架（可针对快照里才出现的摘要）
curl -s -X POST http://127.0.0.1:8000/admin/takedowns \
  -H 'Content-Type: application/json' \
  -d '{"sha256":"<sha256>","reason":"emergency during recovery"}'

curl -s -X POST http://127.0.0.1:8000/admin/recovery/commit
# 之后 GET 索引和下载该摘要均为 404
```

带 WAL 的只读冷备等价手工请求：

```bash
# 准备（备份原件只读，WAL 在暂存副本里合并，响应 wal_recovered=true）
curl -s -X POST http://127.0.0.1:8000/admin/recovery/prepare \
  -H 'Content-Type: application/json' -d '{"snapshot":"snap-2026-12-wal"}'
# 提交（再校验 + manifest 对账后原子换链）
curl -s -X POST http://127.0.0.1:8000/admin/recovery/commit
# WAL 中已提交的包：200；撕裂帧对应的未提交包：404
curl -s http://127.0.0.1:8000/v1/artifacts/libwal/tags/1.0
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/v1/artifacts/libwal/tags/0.1
```

## 5. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康态，含下架库可读性与恢复状态机 |
| GET | `/v1/artifacts[?name=]` | 列表（过滤下架） |
| GET | `/v1/artifacts/{name}/tags/{tag}` | 按标签查索引，下架/不存在 → 404 |
| GET | `/v1/blobs/{sha256}` | 按摘要下载，下架/不存在 → 404 |
| POST | `/v1/artifacts` | 上传（Header 带 name/tag，body 为内容） |
| POST | `/admin/takedowns` | 按 SHA-256 下架（幂等） |
| GET | `/admin/takedowns` | 下架记录 |
| GET | `/admin/snapshots` | 快照清单、校验结果及 `has_wal` 标记 |
| POST | `/admin/recovery/prepare` | 两阶段恢复：只读预检 + 暂存 WAL 合并 + 全量校验 |
| POST | `/admin/recovery/commit` | 原子切换（再校验+manifest 对账；失败 400 不换链；下架库不可读 503） |
| POST | `/admin/recovery/abort` | 放弃暂存 |
| GET | `/admin/recovery` `/events` | 状态机与审计事件 |

## 6. 自测结果

测试：`pip install -r requirements-dev.txt && python -m pytest tests/ -q`

```
23 passed
```

原有 12 个用例（供包/上传、下架 404、准备期间照常服务、准备期间下架在 commit 后
继续生效、abort、坏快照拒绝、重复 prepare、未知快照、下架库失效 503 等）全部保持通过；
新增 `tests/test_wal_recovery.py` 11 个用例覆盖：

- 只读 WAL 快照的预置形态（主库/目录只读、带 `-wal`、清单标注 `has_wal`）
- prepare 前后备份原件**内容哈希与权限完全不变**、不产生新文件
- WAL 已提交记录恢复后按标签/摘要可用，撕裂帧对应的未提交记录 404，发布版本是无边车单库
- 恢复后新库仍可上传
- 不带 WAL 的旧快照仍可恢复
- commit 对账：暂存丢记录、多记录、blob 摘要不符、blob 丢失、manifest 丢失 → 400 且 `current` 不换链、现库继续 200
- abort 后备份与现库均不变、staging 清空

另在真实 uvicorn 进程上验证：

- `demo/demo-wal-recovery.sh` 两轮、`demo/demo.sh` 一轮，均 exit 0
- 连续 3 次 prepare/commit 加 1 次 abort 后，WAL 快照目录文件哈希与权限逐项不变
- 删掉 WAL 快照的 `-shm` 并保持目录只读（冷备工具只带走 db+wal 的形态），prepare/commit 仍成功，且备份目录未被写入
- HTTP 手工篡改暂存索引后 commit 返回 400 并给出 `missing=[...]` 明细，`current` 链接不变、供包 200

## 7. 剩余工作 / 已知边界

- 本环境无 Docker 守护进程，Compose 仅做了 YAML/Dockerfile 静态校验，未实际 `docker compose up`；容器构建逻辑与本地运行入口一致，建议在有 Docker 的环境执行一次 `./demo/reset-via-docker.sh` 后再跑两个 demo 复核
- `GET /admin/snapshots` 的只读探测（`immutable=1`）只能看到主库内的行，WAL 独有行不计入该接口的计数；完整记录数以 prepare/commit 返回的 `summary` 为准
- 管理接口未加鉴权，生产部署应放在内网或加网关认证
- 历史 release 目录未做自动垃圾回收（保留是为了可回滚审计），需要时可按保留策略清理
- 大文件目前整包读入内存返回，未做流式/分块与 Range 支持
- 单实例设计；多实例部署需要把状态机锁换成分布式锁，并考虑共享卷的语义
