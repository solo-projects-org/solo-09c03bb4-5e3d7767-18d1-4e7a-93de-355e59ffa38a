# 港区环保组 · 月度风向分布报送与偏角更正服务

FastAPI + SQLite + Docker Compose 实现。面向“月度风向分布缩小扬尘排查范围 → 发现风向标装偏 → 更正历史分布”的业务闭环：

- **报送**：保存测点、UTC 秒、原始风向（正北 0°，顺时针 0～359° 整数）；
- **供数**：按测点 + UTC 月返回 **16 个等宽方位箱**计数，查询只读预聚合表，不扫描原始记录；
- **更正**：校准员成批提交“指定测点 × UTC 小时 × 整数偏角”，两阶段事务（准备 → 整批生效 / 失败撤销），准备期间报送与查数照常且沿用旧偏角，生效后整批偏角一同生效并按新偏角重建月分布（含准备期间已受理读数），失败则旧偏角与已受理读数全部保留。
- **跨月直更入口 `/api/corrections`（本次修复）**：一次请求可带跨月多个小时的偏角；建批、偏角生效、各受影响月计数重建、批次置 applied 在**同一个 SQLite 事务**内提交。生效前失败整体回滚、**列表不留新批次（服务重启后也一样）**，已受理读数继续按已生效偏角统计；提交成功后即使批次回读暂时失败，也按原格式返回 201 成功回执（含批次号 `id` 与 `rebuilt_months` 各月重算条数）。原有两步更正的 `preparing` 批次（含旧入口故障残留在数据卷里的批次）仍可独立 apply/abort。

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
| `/api/corrections` 跨月一次更正，后月重算失败不留待处理批次 | 直更改为**单事务**：批次直接以 `applied` 插入、`correction_items`、upsert `offsets`、各月重建全部在一个 `BEGIN IMMEDIATE` 事务；后一个月重建失败即 ROLLBACK，批次/条目从未提交，列表与 SQLite 文件中均无新批次（有子进程只读核对 + 重启核验） |
| 更正已生效但回读批次出错时接口不得报失败 | 提交后先 `get_batch` 回读；回读异常时返回事务内组装的同构回执 `_direct_receipt`（`id` + `items` + `rebuilt_months`），HTTP 仍 201；有 monkeypatch 回读故障测试 |
| 成功时批次/偏角/各月计数一起生效，期间读数各计一次 | 同一事务提交；`rebuild_month_bins` 从 `readings` 全量 DELETE+INSERT 当月 16 箱，提交前已受理读数自然包含且只计一次 |
| 同测点同 UTC 小时以最后成功生效偏角为准 | `offsets` 主键 `(station_id, hour_ts)` + `ON CONFLICT DO UPDATE`；直更/两步多个批次先后成功时后提交者覆盖；失败事务回滚不覆盖（有测试） |
| 旧两步更正的待处理批次（含旧版直更残留）仍可独立处理 | `/api/correction-batches` create/apply/abort 语义不变；apply 核心抽为 `_apply_offsets_and_rebuild` 与直更共用；实测向持久卷预置旧残留 `preparing` 跨月批次并经 HTTP apply 成功、重启后仍 applied |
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
  - `POST /api/corrections`：**跨月直更入口**。请求体与建批相同（`operator/note/items`，items 可跨多个 UTC 月）；服务端在**单个事务**内完成“写 applied 批次+条目 → upsert 偏角 → 重建所有受影响月聚合 → 提交”，返回与两步 apply 同构的 201 回执（`id` 批次号、`status=applied`、`items`、`rebuilt_months:[{station_id,month,readings_rebuilt}]`）。生效前失败整体回滚且不留批次；提交后回读失败也返回该回执（事务内数据组装兜底）。

**工程与质量**

- 严格整数校验（方向/秒/偏角均 `StrictInt`，拒绝浮点与字符串数字之外的脏值）；
- 结构化错误体 `{"error":{"code","message","details"}}`：冲突 `409 reading_conflict`、批次状态 `409 batch_state_conflict`、不存在 `404 not_found`、校验 `422`、未预期错误 `500`（记日志）；
- SQLite WAL + `busy_timeout` + 进程内写锁 + 显式 `BEGIN IMMEDIATE` 事务，并发报送不丢计数（有 8 线程 × 100 条测试）；
- 53 个 pytest 用例覆盖分箱边界、去重/整批回滚、两阶段全流程、故障回滚、并发与校验，以及本次 `/api/corrections` 跨月直更的原子性、两处故障注入与旧残留批次处理；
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
├── tests/                      # 53 个用例（pytest + TestClient + 临时库）
│   ├── test_binning.py
│   ├── test_reporting.py
│   ├── test_correction_flow.py
│   └── test_corrections_direct.py  # 本次新增：跨月直更原子性 + 两处故障注入
├── scripts/
│   ├── demo_flow.py            # 端到端断言演示（仅标准库，23 项）
│   └── verify_cross_month_live.py  # 跨月直更真实 HTTP 核验（phase1/phase2 含重启）
└── examples/
    ├── curl_walkthrough.sh     # 可直接 bash 运行的 curl 全流程（含跨月 /api/corrections）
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
- `POST /api/corrections` 是不需要准备期的直更入口，本次修复后不再是“两个独立事务拼接”，而是与两步 apply 共用同一生效核心 `_apply_offsets_and_rebuild`、但把**批次行本身也放进同一事务**：

```
POST /api/corrections（items 可跨月）
  规范化/去重/批内冲突校验（422）
  with write_lock:  BEGIN IMMEDIATE
    校验测点存在（404）
    INSERT correction_batches(status='applied', applied_at=...)   -- 直接以终态落库
    INSERT correction_items
    upsert offsets（同点同小时最后成功提交为准）
    对每个受影响 (测点,月) rebuild_month_bins（跨月依次重建，各月计数一次成型）
    COMMIT
  提交后 get_batch 回读 -> 成功则返回标准回执；回读异常 -> 返回事务内同构回执
  任一步异常 -> ROLLBACK 并抛出（4xx/500）：批次/条目/偏角/聚合全部回到请求前
```

  - **生效前失败**（例如跨月请求中后一个月重建注入/真实出错）：事务回滚，`correction_batches/items` 中没有本次请求的任何行——`GET /api/correction-batches?status=preparing` 不会出现新待处理批次；已提交的旧偏角与 `month_bins` 原样保留，已受理读数继续按已生效偏角统计；进程重启（或容器重启、重新挂载同一 SQLite 卷）后结论不变。校准员修正问题后原样重发即可，重试是幂等安全的（偏角 upsert + 整月重建）。
  - **提交后回读失败**：事务已 COMMIT，更正事实上生效；回执由事务内已知的批次号、条目与 `rebuilt_months` 组装，字段与旧版成功响应完全一致（`id`、`operator`、`note`、`status`、`item_count`、`created_at`、`applied_at`、`aborted_at`、`error`、`items`、`rebuilt_months`），客户端收到 201，不会因 500 误重试。
  - **与两步流程的边界**：`POST /api/correction-batches`（create preparing）+ `/{id}/apply|abort` 的语义完全不变；历史数据卷中旧版直更遗留的 `preparing` 批次与普通两步批次同构，照样可以 apply（成功后 applied）或 abort，不需要迁移、不做启动时自动清理（避免吞掉校准员待处理工作）。

---

## 6. 自测与实测结果（交付前已执行）

测试环境（本次修复自测）：沙箱 Python 3.11.2，经 get-pip 安装 pip 后 `pip install --user -r requirements-dev.txt`，实测 FastAPI 0.165.0 / Pydantic 2.14.4 / uvicorn / pytest 9.2.0 / httpx 0.29.0（`requirements.txt` 只声明下限，Docker 镜像用 `python:3.12-slim`）。

### 6.1 自动化测试

```
$ python3 -m pytest tests/ -q
53 passed, 1 warning in 4.75s
```

覆盖：

- `tests/test_binning.py`（30 项参数/用例）：正北居中、两条精确边界归属、21 个代表角度、0～359 整数角完整 Partition（每箱整数角数为 22 或 23、各 8 箱）、偏角绕回与负偏角、箱间距、UTC 小时/月份解析与跨年；
- `tests/test_reporting.py`（9 项）：健康/元数据、注册与单条报送幂等、与历史异值整批回滚（夹带新读数消失）、批内冲突回滚先前条目、批内同值去重、严格整数 422、两种批次形状、未知测点 404、8 线程 100 条并发不丢计数；
- `tests/test_correction_flow.py`（7 项）：**完整 prepare→期间补报/查旧→apply→新分布**、无 body abort、不存在批次 404、未知测点建批 404、批内冲突偏角 422、直连接口立即生效、**monkeypatch 注入重建故障验证 apply 500 回滚（offsets 0 行、聚合仍旧、读数保留、故障恢复后同批可成功应用）**；
- `tests/test_corrections_direct.py`（**本次新增 7 项**）：
  1. 跨月直更成功：201 回执原格式（`id`/`items`/`rebuilt_months` 各月条数）、两月计数按新偏角正确、聚合总数=原始读数数（各计一次）、独立子进程只读打开 SQLite 文件核对持久化、`db.init_db()` 重启式再初始化后依旧；
  2. 同测点同 UTC 小时两次直更以最后成功偏角为准；注入重建故障的失败尝试（提议 +45）不覆盖已生效的 +30、不留批次；
  3. **故障一**：跨月请求中第二个月（2026-12）重建注入异常 → `/api/corrections` 返回 500；批次列表与数据库均无本次新批次（旧的已成功批次保留）；offsets 仍是旧偏角（11 月 +11、12 月无记录按 0）；两月分布仍按已生效偏角；子进程只读快照确认文件层面干净（= 重启后也一样）；解除注入后原样重试 → 201，两月计数一起生效；
  4. 未知测点直更 → 404 且列表无批次；
  5. **故障二**：monkeypatch `services.get_batch` 让提交后的回读抛错 → 接口仍返回 **201** 且回执含批次号与两月重算条数；DB 中批次已 applied、分布已更新；恢复回读后 GET 批次正常；
  6. 模拟旧入口残留的跨月 `preparing` 批次经两步 apply 独立成功（11 月 +11→bin0、12 月 -15→bin15）；
  7. 旧残留批次 apply 遇第二个月重建故障时仍保持 `preparing`（两步语义不变），恢复后重试 apply 成功；另一残留批次可 abort 且 abort 后 apply 409。

**变异校验（证明新测试能抓住旧缺陷）**：把 `app/services.py` 临时换回基线 HEAD 版本后运行新测试，恰好 3 项失败——`test_same_hour_last_successful_offset_wins`（旧直更失败留下第 3 个 preparing 批次）、`test_fault_cross_month__..._leaves_no_batch`（跨月后月失败残留 preparing）、`test_fault_readback_failure_..._receipt`（回读故障导致 500 而非 201 回执）；恢复修复版后 7 项全过，全套 53 项通过。

### 6.2 真实 HTTP 端到端（uvicorn 实跑 + 全新 SQLite 库）

```
$ WIND_DB_PATH=/tmp/wind-demo/wind.db python3 -m uvicorn app.main:app --port 8001
$ python3 scripts/demo_flow.py http://127.0.0.1:8001
=== 全部 23 项断言通过 ✅  服务: http://127.0.0.1:8001 ===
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

### 6.3 本次修复的跨月场景真实进程核验（持久化目录模拟 Docker 命名卷 + 真实重启）

沙箱无 Docker daemon（见第 7 节），改用与容器完全相同的启动命令 `python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000`，并把 `WIND_DB_PATH` 指向持久目录 `/tmp/wind-live/wind.db`（等价于 Compose 卷 `minato-wind-data` 内的 `/data/wind.db`）：

1. **预置旧数据卷残留**：用服务层在该库写入测点 `MG-LEG` 的 11/12 月各 1 条读数，以及一个 `operator=legacy-residue-seed` 的**跨月 `preparing` 批次**（+11°@2026-11-15T08Z、+30°@2026-12-15T08Z），精确复现旧版 `/api/corrections`“create 已提交、后月 apply 失败”留下的待处理批次；
2. **首次启动 + phase1**（`python3 scripts/verify_cross_month_live.py phase1 ...`）：**20 项断言全部通过**——跨月直更 `CB-B9D70E1A7B54` 返回 201 且回执 `rebuilt_months=[2026-11:3 条, 2026-12:1 条]`；11 月计数 `[1,1,1,...]`（0+22=22→bin1、12+22=34→bin2、0 无偏角→bin0）、12 月 `bin1=1`（0+30=30）；两步批次对另一小时 -15 apply 后 11 月变为 `bin1=1,bin2=1,bin15=1`；abort 路径与 409 正常；**预置的旧残留批次经 `POST /api/correction-batches/{id}/apply` 独立处理成功**（两月重算各 1 条，分布正确）；
3. **真实重启**：`pkill` 停止 uvicorn 后用同一 `WIND_DB_PATH` 重新启动（等价 `docker compose restart`/容器重建挂同一卷），运行 phase2：**10 项断言全部通过**——直更/两步/abort 批次状态不变、两月聚合计数与重启前一致、preparing 列表为空、旧残留批次仍为 applied 且计数一致；
4. **可试跑请求脚本实测**：`bash examples/curl_walkthrough.sh` 退出码 0；新增的第 13 步跨月 `/api/corrections` 实测返回 `CB-DE0E58E84518`，回执含 `rebuilt_months` 两个月各 `readings_rebuilt=1`，随后两月分布均为 `counts[1]=1`；第 14 步两步跨月批次 `CB-8E6E6924C1F1` 创建 preparing 后 apply 成功。结束时 `GET /api/correction-batches?status=preparing` 为 `[]`。
5. 另起全新库端口 8001 重跑 `scripts/demo_flow.py`，**23/23 断言通过**，确认重构未破坏原有两阶段流程。

两处故障的确定性自测由 6.1 的注入测试承担（故障一=后月重建异常的原子回滚/无批次/重启干净/重试成功；故障二=提交后回读异常仍返回 201 回执），并附变异对照证明旧代码必失败。

---

## 7. 未完成事项与限制（如实说明）

1. **Docker Compose 未在本构建沙箱内实际执行**：该环境没有 `docker`/`podman` 等 CLI 与 daemon、无 `/var/run/docker.sock`，且内核禁止非特权用户命名空间（`unshare -Ur` 被拒），无法在沙箱内 `docker compose build && up`。已完成的替代验证：`docker-compose.yml` 通过 PyYAML 解析与关键字段核对（镜像、`8000:8000`、`WIND_DB_PATH=/data/wind.db`、命名卷 `wind-data:/data` 且卷名 `minato-wind-data`）；`Dockerfile` 为标准 `python:3.12-slim` 写法；用与镜像相同的 uvicorn 启动命令 + 持久 SQLite 文件完成了上述真实进程、真实 HTTP、真实重启与旧卷残留处理核验。**在装有 Docker 的机器上执行 `docker compose up --build -d` 后，可直接 `bash examples/curl_walkthrough.sh` 与 `python3 scripts/verify_cross_month_live.py phase1 http://127.0.0.1:8000 /tmp/state.json`（重启后再跑 phase2）复验**；Compose 沿用原卷名与 DB 路径、schema 仅 `CREATE TABLE IF NOT EXISTS` 且本次无 schema 变更，旧卷数据与残留批次可直接复用。
2. **未做身份认证与权限分级**：需求提到“校准员”，当前仅用可选 `operator` 字段做审计留痕，报送/更正接口均开放（便于试运行与黑盒评测）。生产化时建议在网关或 FastAPI 依赖中加 API Key/OAuth2，并把 apply/abort 限制为校准角色。
3. **单机 SQLite 架构**：写串行锁 + WAL 适合区级环保组的报送量级与单实例部署；未做多副本/水平扩展、读写分离或定时备份策略（建议定期备份 `/data/wind.db` 或对卷做快照）。
4. **更正流程是“批次两阶段 + 同步原子提交”**，未引入多人审批/异步任务队列；`preparing` 批次长期挂起不会自动过期，可随时 apply/abort。
5. **小时键口径**：偏角按“绝对 UTC 整点小时桶”键控（ISO 时间或整点 Unix 秒，非整点向下取整），这与“按 UTC 月统计历史”的场景一致；若业务实际想表达“一天内的小时序号 0–23 且每月循环套用”，需要再明确口径并调整键设计。
6. 未提供前端页面（`/docs` 即交互界面）；`examples/` 提供 curl/HTTP Client/断言脚本三种试跑方式。

---

## 8. 复现实验命令汇总

```bash
# 单元/集成测试（53 项；含两处故障注入）
python3 -m pytest tests/ -q
python3 -m pytest tests/test_corrections_direct.py -v   # 跨月直更修复专项（7 项）

# 方式一：Docker（沿用命名卷 minato-wind-data，旧数据/旧残留批次保留）
docker compose up --build -d
bash examples/curl_walkthrough.sh                    # 含第 13 步跨月 /api/corrections
docker compose exec wind-api python scripts/demo_flow.py
# 跨月直更真实 HTTP 核验：phase1 后重启服务（docker compose restart wind-api）再跑 phase2
python3 scripts/verify_cross_month_live.py phase1 http://127.0.0.1:8000 /tmp/wind-live/state.json
python3 scripts/verify_cross_month_live.py phase2 http://127.0.0.1:8000 /tmp/wind-live/state.json

# 方式二：本地直跑
pip install -r requirements-dev.txt
WIND_DB_PATH=/tmp/wind-demo/wind.db python3 -m uvicorn app.main:app --port 8000 &
python3 scripts/demo_flow.py http://127.0.0.1:8000
```
