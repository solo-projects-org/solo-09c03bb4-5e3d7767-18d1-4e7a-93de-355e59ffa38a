"""校准更正两阶段流程测试：

- preparing 期间报送/查数沿用旧偏角；
- apply 整批原子生效，准备期间受理的读数按新偏角计入；
- abort / 重复 apply 的状态冲突；
- apply 中途失败回滚，旧偏角与已受理读数保留；
- 便捷直连接口与批次校验。
"""

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app import db, services
from app.main import app

MONTH = "2026-11"
H = int(datetime(2026, 11, 15, 8, 0, tzinfo=timezone.utc).timestamp())
H_ISO = "2026-11-15T08:00:00Z"
H2_ISO = "2026-11-15T09:00:00Z"
DIST = f"/api/distributions/monthly?station_id=MG-01&month={MONTH}"

# 种子：5 条读数（H 小时 4 条 + H2 小时 1 条）
SEED_READINGS = [
    {"station_id": "MG-01", "ts_utc": H + 10, "direction": 0},    # 旧: bin0
    {"station_id": "MG-01", "ts_utc": H + 20, "direction": 11},   # 旧: bin0
    {"station_id": "MG-01", "ts_utc": H + 30, "direction": 12},   # 旧: bin1
    {"station_id": "MG-01", "ts_utc": H + 50, "direction": 200},   # bin9
    {"station_id": "MG-01", "ts_utc": H + 3600, "direction": 90},  # H2, bin4
]

OLD_COUNTS = [2, 1, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0]
# H 小时偏角 +11 后：
#   0+11=11 -> bin0；11+11=22 -> bin1；12+11=23 -> bin1；200+11=211 -> bin9
# 准备期间补报的 340 与 +11 后 = 351 -> bin0
NEW_COUNTS = [2, 2, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0]
# 准备期间、尚未 apply 时，补报的 340 按旧偏角 0 落在 bin15
DURING_PREP_COUNTS = [2, 1, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 1]


def _seed(client):
    r = client.post("/api/stations", json={"id": "MG-01", "name": "港区风向标-01"})
    assert r.status_code == 201, r.text
    r = client.post("/api/reports", json={"readings": SEED_READINGS})
    assert r.status_code == 200, r.text
    assert r.json()["inserted"] == 5


def test_full_prepare_apply_workflow_with_reports_during_prep(client):
    _seed(client)

    old = client.get(DIST).json()
    assert old["counts"] == OLD_COUNTS
    assert old["total"] == 5
    assert "month_bins" in old["data_source"]

    # 1) 创建更正批次（preparing），H 小时 +11°
    r = client.post("/api/correction-batches", json={
        "operator": "calibrator-wang",
        "note": "风向标装偏 11°",
        "items": [{"station_id": "MG-01", "hour": H_ISO, "offset_deg": 11}],
    })
    assert r.status_code == 201, r.text
    batch = r.json()
    bid = batch["id"]
    assert bid.startswith("CB-")
    assert batch["status"] == "preparing"
    assert batch["item_count"] == 1
    assert batch["items"][0]["hour_ts"] == H
    assert batch["items"][0]["offset_deg"] == 11

    # 2) 准备期间查数：沿用旧偏角，结果不变
    assert client.get(DIST).json()["counts"] == OLD_COUNTS

    # 3) 准备期间照常补报：340°（按旧偏角应进 bin15）
    r = client.post("/api/readings", json={
        "station_id": "MG-01", "ts_utc": H + 40, "direction": 340})
    assert r.status_code == 200
    assert r.json()["inserted"] == 1

    during = client.get(DIST).json()
    assert during["counts"] == DURING_PREP_COUNTS
    assert during["total"] == 6

    # 同值重报仍只计一次
    dup = client.post("/api/reports", json={"readings": [
        {"station_id": "MG-01", "ts_utc": H + 10, "direction": 0}]})
    assert dup.json()["inserted"] == 0
    assert dup.json()["duplicates"] == 1
    assert client.get(DIST).json()["total"] == 6

    # 4) 准备期间发生异值冲突批次：整批退回，不影响流程
    conflict = client.post("/api/reports", json={"readings": [
        {"station_id": "MG-01", "ts_utc": H + 10, "direction": 250},
        {"station_id": "MG-01", "ts_utc": H + 700, "direction": 7},
    ]})
    assert conflict.status_code == 409
    assert client.get("/api/readings", params={
        "station_id": "MG-01", "from_ts": H + 700, "to_ts": H + 700}).json()["total_matching"] == 0

    # 5) 应用更正：整批生效 + 重建
    r = client.post(f"/api/correction-batches/{bid}/apply")
    assert r.status_code == 200, r.text
    applied = r.json()
    assert applied["status"] == "applied"
    assert applied["applied_at"] is not None
    assert applied["rebuilt_months"] == [
        {"station_id": "MG-01", "month": MONTH, "readings_rebuilt": 6}]

    new = client.get(DIST).json()
    assert new["counts"] == NEW_COUNTS
    assert new["total"] == 6

    # offsets 表确实持久化了新偏角
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT offset_deg FROM offsets WHERE station_id='MG-01' AND hour_ts=?", (H,)
        ).fetchone()
        assert row is not None and row["offset_deg"] == 11
    finally:
        conn.close()

    # 6) 重复应用 -> 409，状态不被破坏
    r = client.post(f"/api/correction-batches/{bid}/apply")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "batch_state_conflict"

    # 7) 另一个批次（H2 小时 -5）走 abort：旧偏角/数据保留
    r = client.post("/api/correction-batches", json={
        "items": [{"station_id": "MG-01", "hour": H2_ISO, "offset_deg": -5}]})
    assert r.status_code == 201
    bid2 = r.json()["id"]
    r = client.post(f"/api/correction-batches/{bid2}/abort", json={"reason": "校准记录复核未通过"})
    assert r.status_code == 200
    assert r.json()["status"] == "aborted"
    r = client.post(f"/api/correction-batches/{bid2}/apply")
    assert r.status_code == 409
    # H2 仍为未报偏角 0，90° 仍在 bin4；整体分布保持第一次应用后的新结果
    assert client.get(DIST).json()["counts"] == NEW_COUNTS

    # 批次列表过滤
    r = client.get("/api/correction-batches", params={"status": "applied"})
    assert all(b["status"] == "applied" for b in r.json()["batches"])
    assert any(b["id"] == bid for b in r.json()["batches"])
    r = client.get("/api/correction-batches", params={"status": "preparing"})
    assert r.json()["batches"] == []


def test_abort_without_body_is_allowed(client):
    _seed(client)
    bid = client.post("/api/correction-batches", json={
        "items": [{"station_id": "MG-01", "hour": H_ISO, "offset_deg": 3}]}).json()["id"]
    r = client.post(f"/api/correction-batches/{bid}/abort")
    assert r.status_code == 200
    assert r.json()["status"] == "aborted"
    assert client.get(DIST).json()["counts"] == OLD_COUNTS


def test_apply_nonexistent_batch_404(client):
    r = client.post("/api/correction-batches/CB-NOPE/apply")
    assert r.status_code == 404


def test_create_batch_for_unknown_station_404(client):
    r = client.post("/api/correction-batches", json={
        "items": [{"station_id": "GHOST", "hour": H_ISO, "offset_deg": 1}]})
    assert r.status_code == 404


def test_batch_duplicate_conflicting_items_rejected(client):
    client.post("/api/stations", json={"id": "MG-02"})
    r = client.post("/api/correction-batches", json={"items": [
        {"station_id": "MG-02", "hour": H_ISO, "offset_deg": 10},
        {"station_id": "MG-02", "hour": H_ISO, "offset_deg": 20},
    ]})
    assert r.status_code == 422


def test_direct_correction_endpoint_applies_immediately(client):
    client.post("/api/stations", json={"id": "MG-D"})
    client.post("/api/readings", json={"station_id": "MG-D", "ts_utc": H, "direction": 0})
    r = client.post("/api/corrections", json={
        "operator": "cal-zhou",
        "items": [{"station_id": "MG-D", "hour": H, "offset_deg": 22}],
    })
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "applied"
    # 0 + 22 = 22 -> bin1
    dist = client.get(
        "/api/distributions/monthly?station_id=MG-D&month=2026-11").json()
    assert dist["counts"][1] == 1
    assert dist["total"] == 1


def test_apply_failure_rolls_back_offset_and_aggregate(client, monkeypatch):
    """模拟重建阶段失败：整个 apply 事务回滚，旧偏角与聚合/读数原样保留。"""
    client.post("/api/stations", json={"id": "MG-F"})
    client.post("/api/readings", json={"station_id": "MG-F", "ts_utc": H, "direction": 0})
    bid = client.post("/api/correction-batches", json={
        "items": [{"station_id": "MG-F", "hour": H_ISO, "offset_deg": 30}]}).json()["id"]

    def _boom(_conn, _station_id, _month):
        raise RuntimeError("injected rebuild failure")

    monkeypatch.setattr(services, "rebuild_month_bins", _boom)

    # 关闭 TestClient 的服务端异常上抛，以便断言 500 响应
    with TestClient(app, raise_server_exceptions=False) as failing_client:
        r = failing_client.post(f"/api/correction-batches/{bid}/apply")
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "internal_error"

    # 批次仍是 preparing
    assert client.get(f"/api/correction-batches/{bid}").json()["status"] == "preparing"

    # offsets 无新偏角
    conn = db.connect()
    try:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM offsets WHERE station_id='MG-F'"
        ).fetchone()["c"]
        assert n == 0
    finally:
        conn.close()

    # 聚合仍是旧偏角（0° -> bin0 = 1）
    dist = client.get(
        "/api/distributions/monthly?station_id=MG-F&month=2026-11").json()
    assert dist["counts"][0] == 1
    assert dist["total"] == 1

    # 已受理读数保留
    raw = client.get("/api/readings", params={"station_id": "MG-F"}).json()
    assert raw["total_matching"] == 1

    # 故障排除后同一批次仍可成功应用
    monkeypatch.undo()
    r = client.post(f"/api/correction-batches/{bid}/apply")
    assert r.status_code == 200, r.text
    dist = client.get(
        "/api/distributions/monthly?station_id=MG-F&month=2026-11").json()
    # 0 + 30 = 30，落在 1 号箱 [11.25, 33.75)
    assert dist["counts"][1] == 1
