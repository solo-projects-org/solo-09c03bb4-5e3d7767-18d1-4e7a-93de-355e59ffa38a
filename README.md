# 港区环保组 · 月度风向分布报送与偏角更正服务

FastAPI + SQLite + Docker Compose 实现。面向“月度风向分布缩小扬尘排查范围 → 发现风向标装偏 → 更正历史分布”的业务闭环：

- **报送**：保存测点、UTC 秒、原始风向（正北 0°，顺时针 0～359° 整数）；
- **供数**：按测点 + UTC 月返回 **16 个等宽方位箱**计数，查询只读预聚合表，不扫描原始记录；
- **更正**：校准员成批提交“指定测点 × UTC 小时 × 整数偏角”，两阶段事务（准备 → 整批生效 / 失败撤销），准备期间报送与查数照常且沿用旧偏角，生效后整批偏角一同生效并按新偏角重建月分布（含准备期间已受理读数），失败则旧偏角与已受理读数全部保留。

交互式 API 文档：服务启动后访问 <http://127.0.0.1:8000/docs>（Swagger）或 `/redoc`。

---

## 1. 需求对照

| 需求 | 实现 |
| --- | --- |
| FastAPI 报送 + 供数接口 | `app/main.py`，OpenAPI 可见 13 个路径、共 16 个操作，另有 `/api/distribution/monthly` 与 `/commit` 两个兼容别名，自动生成 `/docs` |
| SQLite 保存测点、UTC 秒、原始风向 | `stations` / `readings(station_id, ts_utc, direction)`，`UNIQUE(station_id, ts_utc)` |
| 正北 0°、顺时针 0～359° 整数 | Pydantic `StrictInt` + `Field(0..359)`，非法值 422；分箱纯函数 `app/domain.py` |
| 同点同秒同值重报只计一次 | 服务层先查历史 + 批内去重，同值计 `duplicates`，不插行、不重复累加 |
| 同点同秒异值退回整批 | 单事务 `BEGIN IMMEDIATE`，抛 `reading_conflict` → 409 并 `rollback`，批内先前新读数一并回滚（有测试） |
| 成批更正指定测点各 UTC 小时整数偏角，未报按 0 | `correction_batches/items` + `offsets(station_id, hour_ts, offset_deg)`；小时接受整点 Unix 秒或 ISO（`...Z`）；计算时 `offsets.get(hour, 0)` |
| 按测点 + UTC 月查 16 等宽方位计数 | `GET /api/distributions/monthly`；读 `month_bins` 聚合表 |
| 查询无需读取原始记录 | 分布接口只查 `month_bins` + `stations`；原始记录仅用于报送增量与更正时重建 |
| 风向 + 所在小时偏角后绕回再分箱 | `wind_bin_index((direction + offset) % 360)` |
| 正北居中、边界归顺时针一侧 | 16 箱宽 22.5°，0 号箱中心 0°、跨北覆盖 `[348.75, 11.25)`；以 0.25° 整数单位平移半箱宽整除箱宽，精确实现边界归属（见 `app/domain.py`） |
| 准备期间照常补报/查数，查询沿用旧偏角 | `preparing` 批次不写 `offsets`、不动聚合；报送按当前生效偏角增量入箱，查询读现有聚合 |
| 更正成功整批一同生效，期间受理读数按新偏角计入 | apply 在**一个事务**内整批 upsert `offsets`，并对受影响 (测点, 月) 从 `readings` 全量重建 `month_bins`（准备期间读数自然包含），最后置 `applied` |
| 更正失败保留旧偏角和已受理读数 | 任何异常事务回滚（含重建注入故障的测试）；`/abort` 置 `aborted`，不碰 offsets/读数/聚合 |
| Docker Compose 启动 + 可试跑 API 请求 | `Dockerfile` + `docker-compose.yml`（命名卷持久化）；`examples/curl_walkthrough.sh`、`examples/api_examples.http`、`scripts/demo_flow.py`（23 项断言） |

---

## 2. 已做成的功能（交付清单）

**核心 API**

- `GET /healthz`：健康检查（含 SQLite 连通性），供 Docker healthcheck；
- `GET /`：服务信息与端点地图；`GET /api/meta/binning`：16 箱几何与边界规则；
- 测点：`POST /api/stations`（注册/幂等 upsert）、`GET /api/stations`（含每点原始读数数）；
- 报送：
  - `POST /api/readings`：单条 `{station_id, ts_utc, direction}`；
  - `POST /api/reports`：批次 `{"readings":[...]}`，兼容批次顶层 `station_id` 给条目补全；
  - `GET /api/readings?station_id=&from_ts=&to_ts=&limit=`：原始记录核对（供数分布不走此接口）；
- 供数：
  - `GET /api/distributions/monthly?station_id=MG-01&month=2026-11`（主接口）；
  - `GET /api/distribution/monthly`（单数列别名）；
  - `GET /api/stations/{station_id}/distributions/monthly?month=2026-11`（路径式）；
  - 响应含 `counts[16]`（按箱索引 0=正北顺时针）、每箱 `index/center_deg/lower_bound_deg/upper_bound_deg/count`、`total`、规则说明与数据来源；
- 校准更正：
  - `POST /api/correction-batches`：建准备批次（201，状态 `preparing`）；
  - `GET /api/correction-batches[?status=preparing|applied|aborted]`、`GET /api/correction-batches/{id}`；
  - `POST /api/correction-batches/{id}/apply`（别名 `/commit`）：原子生效 + 重建；
  - `POST /api/correction-batches/{id}/abort`（body 可选 `{"reason": "..."}`）：失败/撤销；
  - `POST /api/corrections`：建批并立即原子应用的便捷接口。

**工程与质量**

- 严格整数校验（方向/秒/偏角均 `StrictInt`，拒绝浮点与字符串数字之外的脏值）；
- 结构化错误体 `{"error":{"code","message","details"}}`：冲突 `409 reading_conflict`、批次状态 `409 batch_state_conflict`、不存在 `404 not_found`、校验 `422`、未预期错误 `500`（记日志）；
- SQLite WAL + `busy_timeout` + 进程内写锁 + 显式 `BEGIN IMMEDIATE` 事务，并发报送不丢计数（有 8 线程 × 100 条测试）；
- 46 个 pytest 用例覆盖分箱边界、去重/整批回滚、两阶段全流程、故障回滚、并发与校验；
- 零第三方依赖的端到端演示脚本（标准库 urllib），可对任意运行中的服务跑 23 项断言；
- 可执行 curl 走查脚本与 REST Client 请求集合。

---

## 3. 目录结构

```
.
├── Dockerfile                  # python:3.12-slim + uvicorn，含 HEALTHCHECK
├── docker-compose.yml          # 一键启动，8000 端口 + 命名卷 wind-data:/data
├── requirements.txt            # fastapi / uvicorn / pydantic
├── requirements-dev.txt        # + pytest / httpx（跑测试用）
├── pyproject.toml              # pytest 配置（pythonpath=.）
├── .dockerignore / .gitignore
├── app/
│   ├── main.py                 # FastAPI 路由、异常处理、lifespan 建表
│   ├── services.py             # 报送事务、聚合增量、更正两阶段与整月重建
│   ├── db.py                   # SQLite 连接、schema、写锁
│   ├── domain.py               # 16 箱整数分箱、UTC 小时/月份规则（纯函数）
│   ├── schemas.py              # Pydantic 严格模型
│   ├── errors.py               # 业务异常 -> HTTP 状态码
│   └── config.py               # WIND_DB_PATH 环境变量
├── tests/                      # 46 个用例（pytest + TestClient + 临时库）
├── scripts/
│   └── demo_flow.py            # 端到端断言演示（仅标准库）
└── examples/
    ├── curl_walkthrough.sh     # 可直接 bash 运行的 curl 全流程
    └── api_examples.http       # VS Code / JetBrains HTTP Client 请求集
```

数据库默认路径：本地 `./data/wind.db`（已 gitignore）；容器内 `/data/wind.db`（由 `WIND_DB_PATH` 指定，挂载命名卷 `minato-wind-data`）。

---

## 4. 快速开始

### 方式 A：Docker Compose（交付要求的启动方式）

```bash
# 在 /workspace（本仓库根目录）
docker compose up --build -d

# 查看日志 / 健康
docker compose logs -f wind-api
curl http://127.0.0.1:8000/healthz
# {"status":"ok","db":"/data/wind.db"}

# 跑可试跑请求（宿主机需 curl + python3 做 JSON 美化；断言版见下）
bash examples/curl_walkthrough.sh

# 或在容器内跑带断言的端到端演示（脚本已 COPY 进镜像）
docker compose exec wind-api python scripts/demo_flow.py

# 停止 / 清空数据重跑
docker compose down            # 保留数据卷
docker compose down -v         # 删除 wind-data 卷，得到全新库
```

启动后打开 <http://127.0.0.1:8000/docs> 可直接在 Swagger 上试发请求。

### 方式 B：本地 Python 环境（本次自测采用）

```bash
python3 -m pip install --user -r requirements-dev.txt   # 或自建 venv
WIND_DB_PATH=/tmp/wind-demo/wind.db python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# 另开终端：
python3 scripts/demo_flow.py http://127.0.0.1:8000
python3 -m pytest tests/ -q
```

### 最小请求示例

```bash
# 1) 注册测点
curl -X POST http://127.0.0.1:8000/api/stations \
  -H 'Content-Type: application/json' \
  -d '{"id":"MG-01","name":"港区风向标-01"}'

# 2) 报送（ts_utc 为 UTC 秒；direction 为原始风向整数）
curl -X POST http://127.0.0.1:8000/api/reports \
  -H 'Content-Type: application/json' \
  -d '{"readings":[
        {"station_id":"MG-01","ts_utc":1794729610,"direction":0},
        {"station_id":"MG-01","ts_utc":1794729620,"direction":11},
        {"station_id":"MG-01","ts_utc":1794729630,"direction":12}
      ]}'

# 3) 查 2026-11 的 16 方位分布
curl 'http://127.0.0.1:8000/api/distributions/monthly?station_id=MG-01&month=2026-11'

# 4) 建更正批次（2026-11-15 08:00Z 这个 UTC 小时偏角 +11°）
curl -X POST http://127.0.0.1:8000/api/correction-batches \
  -H 'Content-Type: application/json' \
  -d '{"operator":"calibrator-wang","items":[
        {"station_id":"MG-01","hour":"2026-11-15T08:00:00Z","offset_deg":11}]}'
# -> 响应里的 id（CB-xxxxxxxxxxxx）用于下一步

# 5) 整批应用（原子生效 + 重建该月聚合）
curl -X POST http://127.0.0.1:8000/api/correction-batches/CB-xxxxxxxxxxxx/apply
```

`hour` 也接受整点 Unix 秒（如 `1794729600`）；非整点秒会向下取整到所在小时。

---

## 5. 关键规则与一致性设计

### 5.1 16 箱几何（正北居中、边界归顺时针）

- 箱宽 `360/16 = 22.5°`，箱 `k` 中心 `22.5k°`（`k=0` 即正北 0°）；
- 箱 `k` 覆盖 `[22.5k − 11.25, 22.5k + 11.25)`，左闭右开；上边界正好是顺时针方向下一箱的左边界，因此**边界点归顺时针一侧**；
- 0 号箱跨正北：`[348.75, 360) ∪ [0, 11.25)`；
- 实现用 0.25° 为整数单位避免浮点边界问题：`bin = ((4*a + 45) // 90) % 16`（`app/domain.py:wind_bin_index`）。例如精确边界 11.25°（=45 单位）算出箱 1，348.75°（=1395 单位）算出箱 0。

### 5.2 报送去重与整批退回

- `readings` 对 `(station_id, ts_utc)` 建唯一约束；服务在事务内先查库、再查批内 `seen` 表：
  - 键已存在且风向相同 → 计 `duplicates`，不插入、不增加聚合；
  - 键已存在但风向不同（库内或批内）→ 抛 `ReadingConflictError`，事务回滚，HTTP 409，响应 `details` 带测点/秒/新旧风向/来源；
  - 新读数 → 插入原始记录，并按**当前生效偏角**算出箱索引，对 `month_bins` 做 `count = count + 1` 的 upsert。
- 一个批次要么全部受理（重复项跳过），要么因任何异值整批不入库。

### 5.3 供数不读原始记录

`month_bins(station_id, month, bin_index, count)` 是唯一供数数据源，主键 `(测点, 月, 箱)`。分布接口只执行该表的等值查询并补零为 16 个计数。原始 `readings` 只在两个地方被读：报送时的同秒查重、更正 apply 时的整月重建。

### 5.4 更正两阶段与并发语义

```
POST /correction-batches  ->  status=preparing
        │  （offsets 与 month_bins 完全不动；报送继续按旧偏角增量入箱；查询=旧分布）
        ├── POST /{id}/apply   -> 单事务：
        │        1) 整批 upsert offsets（整批一同生效）
        │        2) 对每个受影响 (测点, UTC月) 用新 offsets 从 readings 全量重建 month_bins
        │           —— 准备期间受理的读数已在 readings 中，重建时自然按新偏角计入
        │        3) 批次置 applied
        │     任一步失败 => ROLLBACK：旧 offsets、旧聚合、已受理 readings 全部保留，批次仍 preparing
        └── POST /{id}/abort   ->  status=aborted（不触碰任何业务数据；幂等；applied 后拒绝 abort）
```

- 写操作共用进程内 `threading.RLock` + 每事务 `BEGIN IMMEDIATE` + SQLite WAL/busy_timeout，保证批次应用与报送串行、事务原子；
- 多个更正批次可先后创建；同一 `(测点, 小时)` 以最后成功 apply 的偏角为准（upsert），不同小时互不影响；未在任何已应用批次中出现的 `(测点, 小时)` 偏角按 0；
- `POST /api/corrections` 是“建批 + 立即 apply”的便捷封装，适合不需要准备期的直接更正。

---

## 6. 自测与实测结果（交付前已执行）

测试环境：容器内 Python 3.11.2，已装 FastAPI 0.165.0 / Pydantic 2.14.4 / uvicorn / pytest 9.2.0 / httpx 0.29.0（`requirements.txt` 只声明下限，Docker 用 `python:3.12-slim`）。

### 6.1 自动化测试

```
$ python3 -m pytest tests/ -q
46 passed, 1 warning in 1.34s
```

覆盖：

- `tests/test_binning.py`（30 项参数/用例）：正北居中、两条精确边界归属、21 个代表角度、0～359 整数角完整 Partition（每箱整数角数为 22 或 23、各 8 箱）、偏角绕回与负偏角、箱间距、UTC 小时/月份解析与跨年；
- `tests/test_reporting.py`（9 项）：健康/元数据、注册与单条报送幂等、与历史异值整批回滚（夹带新读数消失）、批内冲突回滚先前条目、批内同值去重、严格整数 422、两种批次形状、未知测点 404、8 线程 100 条并发不丢计数；
- `tests/test_correction_flow.py`（7 项）：**完整 prepare→期间补报/查旧→apply→新分布**、无 body abort、不存在批次 404、未知测点建批 404、批内冲突偏角 422、直连接口立即生效、**monkeypatch 注入重建故障验证 apply 500 回滚（offsets 0 行、聚合仍旧、读数保留、故障恢复后同批可成功应用）**。

### 6.2 真实 HTTP 端到端（uvicorn 实跑 + 全新 SQLite 库）

```
$ WIND_DB_PATH=/tmp/wind-demo/wind.db python3 -m uvicorn app.main:app --port 8000
$ python3 scripts/demo_flow.py http://127.0.0.1:8000
=== 全部 23 项断言通过 ✅  服务: http://127.0.0.1:8000 ===
DEMO_EXIT=0
```

演示数据集（测点 `MG-01`，UTC 月 `2026-11`，校正小时 `2026-11-15T08:00Z` 偏角 +11°）实测计数演变：

| 阶段 | counts[0..15] | total | 说明 |
| --- | --- | --- | --- |
| 首批 5 条报送后（旧偏角 0） | `[2,1,0,0,1,0,0,0,0,1,0,0,0,0,0,0]` | 5 | 0°/11°→bin0(2)，12°→bin1，90°→bin4，200°→bin9 |
| 准备期间补报 340° 后、apply 前 | `[2,1,0,0,1,0,0,0,0,1,0,0,0,0,0,1]` | 6 | 340° 按旧偏角落 bin15；查询确实沿用旧偏角 |
| apply +11° 后 | `[2,2,0,0,1,0,0,0,0,1,0,0,0,0,0,0]` | 6 | 340+11=351 跨北入 bin0；11+11=22、12+11=23 入 bin1；重建读数 6 条 |
| 对另一小时（09Z）-5° 批次 abort 后 | 同上不变 | 6 | 失败/撤销不改变旧偏角与已生效分布 |

同次实测还确认：

- 同点同秒异值批次返回 `409 reading_conflict`，批内 `ts=H+700` 的夹带读数经 `GET /api/readings` 核查为 0 条；
- 重复 apply、对 aborted 批次 apply 均返回 `409 batch_state_conflict`；
- 风向 `360`、偏角非整数均返回 `422`；
- `bash examples/curl_walkthrough.sh` 退出码 0，日志中两个预期冲突点均为 `HTTP_STATUS=409`；脚本在同一库重复执行时首批返回 `inserted:0, duplicates:5`，证明重跑幂等；
- `/openapi.json` 正常生成（13 个公开路径），隐藏别名 `/api/distribution/monthly`、`.../apply` 的 `/commit` 均实测可达。

---

## 7. 未完成事项与限制（如实说明）

1. **Docker Compose 未在本构建沙箱内实际执行**：该环境没有 `docker` CLI/daemon（仅有容器自身的 entrypoint 脚本），因此未能真实 `docker compose build && up`。已完成的替代验证：应用在与镜像相同的 Python/FastAPI 技术栈下以 uvicorn 真实进程跑通全部端到端断言；`docker-compose.yml` 通过 YAML 解析与字段核对，`Dockerfile` 为标准 `python:3.12-slim` 写法、依赖均有预编译 wheel。**在装有 Docker 的机器上执行 `docker compose up --build -d` 即可复验**（这是交付前唯一未能本机闭环的环节）。
2. **未做身份认证与权限分级**：需求提到“校准员”，当前仅用可选 `operator` 字段做审计留痕，报送/更正接口均开放（便于试运行与黑盒评测）。生产化时建议在网关或 FastAPI 依赖中加 API Key/OAuth2，并把 apply/abort 限制为校准角色。
3. **单机 SQLite 架构**：写串行锁 + WAL 适合区级环保组的报送量级与单实例部署；未做多副本/水平扩展、读写分离或定时备份策略（建议定期备份 `/data/wind.db` 或对卷做快照）。
4. **更正流程是“批次两阶段 + 同步原子提交”**，未引入多人审批/异步任务队列；`preparing` 批次长期挂起不会自动过期，可随时 apply/abort。
5. **小时键口径**：偏角按“绝对 UTC 整点小时桶”键控（ISO 时间或整点 Unix 秒，非整点向下取整），这与“按 UTC 月统计历史”的场景一致；若业务实际想表达“一天内的小时序号 0–23 且每月循环套用”，需要再明确口径并调整键设计。
6. 未提供前端页面（`/docs` 即交互界面）；`examples/` 提供 curl/HTTP Client/断言脚本三种试跑方式。

---

## 8. 复现实验命令汇总

```bash
# 单元/集成测试（46 项）
python3 -m pytest tests/ -v

# 方式一：Docker
docker compose up --build -d
bash examples/curl_walkthrough.sh
docker compose exec wind-api python scripts/demo_flow.py

# 方式二：本地直跑
pip install -r requirements-dev.txt
WIND_DB_PATH=/tmp/wind-demo/wind.db python3 -m uvicorn app.main:app --port 8000 &
python3 scripts/demo_flow.py http://127.0.0.1:8000
```
