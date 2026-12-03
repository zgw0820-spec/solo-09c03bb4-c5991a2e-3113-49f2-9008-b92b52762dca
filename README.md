# 冷备恢复制品仓（FastAPI + SQLite）

制品仓从冷备快照恢复期间，已紧急下架的包**任何时候都不能重新被拉取**。
本服务用两阶段恢复 + 独立下架库实现这一保证，并对坏快照和下架库失效做 fail-closed 处理。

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
  - 全量校验快照（库可读、索引自洽、每个 blob 存在且 SHA-256 与索引一致、size 一致），复制到 `staging/` 暂存
  - **不触碰现库**，准备期间索引查询、下载、下架全部照常
  - 坏快照返回 400，现库保持不变
- `POST /admin/recovery/commit`
  - 提交前再次校验暂存副本 + 确认下架库可读
  - 暂存目录提升为新版本 `releases/r-NNNN`，通过 `os.replace` **原子换链** `current`，请求只能看到旧版或新版
  - 切换后下架记录继续生效：恢复前下架、恢复途中确认下架的包，索引和下载均 404
- `POST /admin/recovery/abort` 丢弃暂存，回到 idle
- `GET /admin/recovery`、`GET /admin/recovery/events` 状态机与事件审计
- `GET /admin/snapshots` 列出快照并标注校验结果（预置一个好快照、一个坏快照）

### 安全兜底
- **坏快照不能替换现库**：校验失败的快照进不了暂存/提交，`current` 链接不变
- **下架记录读不到就暂停供包**：下架库丢失或损坏时，所有供包接口（列表/索引/下载/上传）返回 **503**，`/health` 标记 `paused`；恢复提交同样被 503 拒绝。下架库恢复后供包自动恢复，无需重启

## 2. 目录布局

```
data/
├── current -> releases/r-0002      # 原子切换的符号链接
├── releases/r-0001/…               # 每次提交一个完整自包含版本
│   ├── registry.db                 # 现库索引（随恢复替换）
│   └── blobs/<sha256>
├── takedowns.db                    # 下架记录，独立持久，不随备份回滚
├── control.db                      # 恢复状态机 + 事件审计
├── snapshots/                      # 预置冷备快照（含 snap-…-bad）
└── staging/                        # prepare 暂存，commit/abort 后清空
```

关键不变量：**下架判定发生在每个供包请求上，数据源是独立的 `takedowns.db` 而不是现库**，
所以无论 `current` 指向哪个版本，下架集合始终连续。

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
./demo/demo.sh                  # 默认 http://127.0.0.1:8000，可重复执行
BASE_URL=http://host:port ./demo/demo.sh
```

脚本按顺序演示：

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
| GET | `/admin/snapshots` | 快照清单及校验结果 |
| POST | `/admin/recovery/prepare` | 两阶段恢复：校验 + 暂存 |
| POST | `/admin/recovery/commit` | 原子切换（下架库不可读则 503） |
| POST | `/admin/recovery/abort` | 放弃暂存 |
| GET | `/admin/recovery` `/events` | 状态机与审计事件 |

## 6. 自测结果

测试：`pip install -r requirements-dev.txt && python -m pytest tests/ -q`

```
12 passed
```

覆盖：供包/上传、下架后索引与下载 404、恢复准备期间照常服务、准备期间下架在 commit 后继续生效（含仅快照存在的包）、abort、坏快照被拒且现库不变、重复 prepare 冲突、未知快照、下架库丢失/损坏时供包 503 且 commit 被拒、恢复后自动恢复供包。

另在真实 uvicorn 进程上执行 `demo/demo.sh` 两轮（均 exit 0），并手工验证下架库丢失时
`/v1/artifacts`、`/v1/blobs/*` 返回 503、`commit` 返回 503，恢复库文件后供包回到 200。

## 7. 剩余工作 / 已知边界

- 本环境无 Docker 守护进程，Compose 仅做了 YAML/ Dockerfile 静态校验，未实际 `docker compose up`；容器构建逻辑与本地运行入口一致，建议在有 Docker 的环境执行一次 `./demo/reset-via-docker.sh` 复核
- 管理接口未加鉴权，生产部署应放在内网或加网关认证
- 历史 release 目录未做自动垃圾回收（保留是为了可回滚审计），需要时可按保留策略清理
- 大文件目前整包读入内存返回，未做流式/分块与 Range 支持
- 单实例设计；多实例部署需要把状态机锁换成分布式锁，并考虑共享卷的语义
