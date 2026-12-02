"""POST /api/corrections 跨月直更入口的修复回归测试。

覆盖需求：
- 跨月一次更正成功：批次、偏角、各受影响月计数同一事务生效；回执保持原格式
  （批次号 id + rebuilt_months 各月重算条数）；生效前已受理读数按新偏角各计一次；
- 生效前失败（后一个月重建注入故障）：整事务回滚，本次不留新批次，已生效偏角与
  旧聚合不变；用独立子进程只读打开 SQLite 文件验证“服务重启后也一样”；故障恢复后
  原样重试成功；
- 提交成功后回读批次出错：接口仍返回 201 原格式成功回执；数据确实已生效；
- 同一测点同一 UTC 小时以最后成功生效的偏角为准（失败的尝试不覆盖旧偏角）；
- 原有两步更正的 preparing 批次（含旧版 /api/corrections 故障留下的残留）仍可
  独立 apply / abort。
"""

import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app import db, services
from app.main import app

MONTH_NOV = "2026-11"
MONTH_DEC = "2026-12"
H_NOV = int(datetime(2026, 11, 15, 8, 0, tzinfo=timezone.utc).timestamp())
H_DEC = int(datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc).timestamp())
H_NOV_ISO = "2026-11-15T08:00:00Z"
H_DEC_ISO = "2026-12-15T08:00:00Z"


def _dist(client, station: str, month: str) -> dict:
    r = client.get(
        f"/api/distributions/monthly?station_id={station}&month={month}"
    )
    assert r.status_code == 200, r.text
    return r.json()


def _raw_db_snapshot() -> dict:
    """以独立进程只读打开当前 SQLite 文件，模拟服务重启后的外部观察。"""
    code = (
        "import json, sqlite3, sys;"
        "c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro', uri=True);"
        "c.row_factory=sqlite3.Row;"
        "out={"
        "'batches':c.execute('SELECT id,status FROM correction_batches ORDER BY id').fetchall(),"
        "'items':c.execute('SELECT COUNT(*) AS c FROM correction_items').fetchone()['c'],"
        "'offsets':[dict(r) for r in c.execute("
        "'SELECT station_id,hour_ts,offset_deg FROM offsets ORDER BY station_id,hour_ts')],"
        "'batch_count':c.execute('SELECT COUNT(*) AS c FROM correction_batches').fetchone()['c']"
        "};"
        "out['batches']=[dict(r) for r in out['batches']];"
        "print(json.dumps(out))"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code, db.db_path()],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _seed_cross_month(client, station: str = "MG-XM") -> None:
    r = client.post("/api/stations", json={"id": station, "name": "跨月校准点"})
    assert r.status_code == 201, r.text
    # 每月各一条 0° 读数，落在各自更正小时内（H+10 仍属同一 UTC 小时）。
    r = client.post("/api/reports", json={"readings": [
        {"station_id": station, "ts_utc": H_NOV + 10, "direction": 0},
        {"station_id": station, "ts_utc": H_DEC + 10, "direction": 0},
    ]})
    assert r.status_code == 200, r.text
    assert r.json()["inserted"] == 2


def _cross_month_payload(station: str = "MG-XM", nov_offset: int = 22,
                         dec_offset: int = 30) -> dict:
    return {
        "operator": "calibrator-cross",
        "note": "一次更正跨 11/12 两个月",
        "items": [
            {"station_id": station, "hour": H_NOV_ISO, "offset_deg": nov_offset},
            {"station_id": station, "hour": H_DEC_ISO, "offset_deg": dec_offset},
        ],
    }


# --------------------------------------------------------------------------- #
# 成功路径
# --------------------------------------------------------------------------- #

def test_direct_cross_month_success_is_atomic_and_receipt_has_month_counts(client):
    _seed_cross_month(client)

    r = client.post("/api/corrections", json=_cross_month_payload())
    assert r.status_code == 201, r.text
    receipt = r.json()

    # 原格式回执：批次号 + 状态 + 条目 + 各月重算条数
    assert receipt["id"].startswith("CB-")
    assert receipt["status"] == "applied"
    assert receipt["item_count"] == 2
    assert receipt["operator"] == "calibrator-cross"
    assert receipt["applied_at"] is not None
    assert receipt["aborted_at"] is None
    assert receipt["items"] == [
        {"station_id": "MG-XM", "hour_ts": H_NOV, "offset_deg": 22},
        {"station_id": "MG-XM", "hour_ts": H_DEC, "offset_deg": 30},
    ]
    assert receipt["rebuilt_months"] == [
        {"station_id": "MG-XM", "month": MONTH_NOV, "readings_rebuilt": 1},
        {"station_id": "MG-XM", "month": MONTH_DEC, "readings_rebuilt": 1},
    ]
    bid = receipt["id"]

    # 批次列表中只有这一个批次，且为 applied（直更不留 preparing）
    listed = client.get("/api/correction-batches").json()["batches"]
    assert [b["id"] for b in listed] == [bid]
    assert listed[0]["status"] == "applied"
    assert client.get("/api/correction-batches", params={"status": "preparing"}).json()["batches"] == []

    # 两个月份的计数都按新偏角重建：0+22=22 -> bin1；0+30=30 -> bin1
    nov = _dist(client, "MG-XM", MONTH_NOV)
    dec = _dist(client, "MG-XM", MONTH_DEC)
    assert nov["counts"][1] == 1 and nov["total"] == 1
    assert dec["counts"][1] == 1 and dec["total"] == 1

    # 原始读数仍各只有一条、且各计一次（聚合总数 == 原始读数数）
    raw = client.get("/api/readings", params={"station_id": "MG-XM", "limit": 50}).json()
    assert raw["total_matching"] == 2
    assert sum(nov["counts"]) + sum(dec["counts"]) == 2

    # 独立进程（模拟重启后）看到的持久化状态一致
    snap = _raw_db_snapshot()
    assert snap["batch_count"] == 1
    assert snap["items"] == 2
    assert {"station_id": "MG-XM", "hour_ts": H_NOV, "offset_deg": 22} in snap["offsets"]
    assert {"station_id": "MG-XM", "hour_ts": H_DEC, "offset_deg": 30} in snap["offsets"]
    assert snap["batches"] == [{"id": bid, "status": "applied"}]

    # 重启式再初始化（lifespan 启动动作）后接口与数据依旧可用
    db.init_db()
    assert _dist(client, "MG-XM", MONTH_NOV)["counts"][1] == 1
    assert client.get(f"/api/correction-batches/{bid}").json()["status"] == "applied"


def test_same_hour_last_successful_offset_wins(client, monkeypatch):
    client.post("/api/stations", json={"id": "MG-L"})
    client.post("/api/readings", json={"station_id": "MG-L", "ts_utc": H_NOV, "direction": 0})

    # 第一次成功：+10 -> 10° 落在 bin0
    r1 = client.post("/api/corrections", json={
        "items": [{"station_id": "MG-L", "hour": H_NOV_ISO, "offset_deg": 10}]})
    assert r1.status_code == 201, r1.text
    assert _dist(client, "MG-L", MONTH_NOV)["counts"][0] == 1

    # 第二次成功（同测点同 UTC 小时）：+30 -> 30° 落在 bin1，最后生效为准
    r2 = client.post("/api/corrections", json={
        "items": [{"station_id": "MG-L", "hour": H_NOV_ISO, "offset_deg": 30}]})
    assert r2.status_code == 201, r2.text
    dist = _dist(client, "MG-L", MONTH_NOV)
    assert dist["counts"][1] == 1 and dist["counts"][0] == 0

    conn = db.connect()
    try:
        off = conn.execute(
            "SELECT offset_deg FROM offsets WHERE station_id='MG-L' AND hour_ts=?",
            (H_NOV,),
        ).fetchone()
        assert off["offset_deg"] == 30
        n_batches = conn.execute("SELECT COUNT(*) c FROM correction_batches").fetchone()["c"]
        assert n_batches == 2
    finally:
        conn.close()

    # 一次失败的直更（重建注入故障，提议 +45）不得覆盖已生效的 +30
    def _boom(_conn, _station_id, month):
        raise RuntimeError(f"injected rebuild failure for {month}")

    monkeypatch.setattr(services, "rebuild_month_bins", _boom)
    with TestClient(app, raise_server_exceptions=False) as failing:
        r3 = failing.post("/api/corrections", json={
            "items": [{"station_id": "MG-L", "hour": H_NOV_ISO, "offset_deg": 45}]})
    assert r3.status_code == 500
    monkeypatch.undo()

    dist = _dist(client, "MG-L", MONTH_NOV)
    assert dist["counts"][1] == 1 and dist["counts"][0] == 0  # 仍是 +30 的结果
    conn = db.connect()
    try:
        off = conn.execute(
            "SELECT offset_deg FROM offsets WHERE station_id='MG-L' AND hour_ts=?",
            (H_NOV,),
        ).fetchone()
        assert off["offset_deg"] == 30  # 失败尝试未生效
        # 失败的直更不留批次
        assert conn.execute("SELECT COUNT(*) c FROM correction_batches").fetchone()["c"] == 2
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 故障一：跨月时后一个月重建失败 —— 生效前回滚，不留批次
# --------------------------------------------------------------------------- #

def test_fault_cross_month__second_month_rebuild_failure_leaves_no_batch(client, monkeypatch):
    _seed_cross_month(client)

    # 先让 11 月该小时存在一个“已生效”的旧偏角 +11（模拟线上已在按旧偏角统计）。
    r = client.post("/api/corrections", json={
        "operator": "calibrator-old",
        "items": [{"station_id": "MG-XM", "hour": H_NOV_ISO, "offset_deg": 11}],
    })
    assert r.status_code == 201, r.text
    # 0+11=11 -> bin0
    assert _dist(client, "MG-XM", MONTH_NOV)["counts"][0] == 1

    original_rebuild = services.rebuild_month_bins
    calls: list[str] = []

    def _fail_dec(conn, station_id, month):
        calls.append(month)
        if month == MONTH_DEC:
            raise RuntimeError("injected: 后一个月(2026-12)重算失败")
        return original_rebuild(conn, station_id, month)

    monkeypatch.setattr(services, "rebuild_month_bins", _fail_dec)

    with TestClient(app, raise_server_exceptions=False) as failing:
        r = failing.post("/api/corrections", json=_cross_month_payload())
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "internal_error"
    # 11 月先重建、12 月失败 —— 确实走到了“后一个月”
    assert calls == [MONTH_NOV, MONTH_DEC], calls

    # 列表里没有任何本次直更留下的待处理批次（旧的 +11 成功批次仍在，共 1 个 applied）
    batches = client.get("/api/correction-batches").json()["batches"]
    assert len(batches) == 1
    assert batches[0]["status"] == "applied"
    assert client.get("/api/correction-batches", params={"status": "preparing"}).json()["batches"] == []

    # 数据库直查：无新批次/条目；offsets 仍是旧偏角（11 月 +11，12 月无记录按 0）
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) c FROM correction_batches").fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) c FROM correction_items").fetchone()["c"] == 1
        off_rows = conn.execute(
            "SELECT station_id, hour_ts, offset_deg FROM offsets"
        ).fetchall()
        assert [dict(r) for r in off_rows] == [
            {"station_id": "MG-XM", "hour_ts": H_NOV, "offset_deg": 11}
        ]
    finally:
        conn.close()

    # 已受理读数继续按“已生效的偏角”统计：11 月仍是 +11 的 bin0；12 月按 0 的 bin0
    nov = _dist(client, "MG-XM", MONTH_NOV)
    dec = _dist(client, "MG-XM", MONTH_DEC)
    assert nov["counts"][0] == 1 and nov["total"] == 1
    assert dec["counts"][0] == 1 and dec["total"] == 1
    raw = client.get("/api/readings", params={"station_id": "MG-XM"}).json()
    assert raw["total_matching"] == 2

    # 独立进程只读核对：文件层面也没有残留批次（= 服务重启后同样干净）
    snap = _raw_db_snapshot()
    assert snap["batch_count"] == 1
    assert snap["items"] == 1
    assert snap["offsets"] == [
        {"station_id": "MG-XM", "hour_ts": H_NOV, "offset_deg": 11}
    ]

    # 故障排除后，校准员原样重试同一请求 -> 201 成功，两个月计数一起生效
    monkeypatch.undo()
    r = client.post("/api/corrections", json=_cross_month_payload())
    assert r.status_code == 201, r.text
    receipt = r.json()
    assert receipt["status"] == "applied"
    assert receipt["rebuilt_months"] == [
        {"station_id": "MG-XM", "month": MONTH_NOV, "readings_rebuilt": 1},
        {"station_id": "MG-XM", "month": MONTH_DEC, "readings_rebuilt": 1},
    ]
    assert _dist(client, "MG-XM", MONTH_NOV)["counts"][1] == 1   # +22 -> 22 bin1
    assert _dist(client, "MG-XM", MONTH_DEC)["counts"][1] == 1   # +30 -> 30 bin1

    # 重试后批次总数 = 旧成功批次 + 本次成功批次，无 preparing
    listed = client.get("/api/correction-batches").json()["batches"]
    assert len(listed) == 2
    assert all(b["status"] == "applied" for b in listed)


def test_direct_unknown_station_404_leaves_no_batch(client):
    r = client.post("/api/corrections", json={
        "items": [{"station_id": "GHOST", "hour": H_NOV_ISO, "offset_deg": 1}]})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"
    assert client.get("/api/correction-batches").json()["batches"] == []


# --------------------------------------------------------------------------- #
# 故障二：提交已成功但批次回读出错 —— 仍按原格式返回成功回执
# --------------------------------------------------------------------------- #

def test_fault_readback_failure_still_returns_success_receipt(client, monkeypatch):
    _seed_cross_month(client)

    def _boom_readback(_batch_id):
        raise RuntimeError("injected: 回读批次暂时失败")

    monkeypatch.setattr(services, "get_batch", _boom_readback)

    with TestClient(app, raise_server_exceptions=False) as failing:
        r = failing.post("/api/corrections", json=_cross_month_payload())

    # 关键：客户端不能收到 500 而误判失败重试
    assert r.status_code == 201, r.text
    receipt = r.json()
    assert receipt["id"].startswith("CB-")
    assert receipt["status"] == "applied"
    # 原格式必备：批次号 + 各月重算条数
    assert receipt["rebuilt_months"] == [
        {"station_id": "MG-XM", "month": MONTH_NOV, "readings_rebuilt": 1},
        {"station_id": "MG-XM", "month": MONTH_DEC, "readings_rebuilt": 1},
    ]
    assert receipt["items"][0]["hour_ts"] == H_NOV

    bid = receipt["id"]

    # 更正事实上已经生效（事务已提交）
    assert _dist(client, "MG-XM", MONTH_NOV)["counts"][1] == 1
    assert _dist(client, "MG-XM", MONTH_DEC)["counts"][1] == 1
    conn = db.connect()
    try:
        status = conn.execute(
            "SELECT status FROM correction_batches WHERE id=?", (bid,)
        ).fetchone()["status"]
        assert status == "applied"
    finally:
        conn.close()

    # 回读恢复后，GET 批次详情与列表均正常，且无需校准员重试
    monkeypatch.undo()
    got = client.get(f"/api/correction-batches/{bid}")
    assert got.status_code == 200, got.text
    assert got.json()["status"] == "applied"
    assert any(b["id"] == bid for b in client.get("/api/correction-batches").json()["batches"])


# --------------------------------------------------------------------------- #
# 原有两步更正（含历史残留 preparing 批次）仍可独立处理
# --------------------------------------------------------------------------- #

def test_legacy_two_step_preparing_batch_cross_month_still_applies(client, monkeypatch):
    _seed_cross_month(client, station="MG-LEG")

    # 模拟旧版 /api/corrections “先提交 preparing 再 apply”留下的跨月待处理批次：
    # 直接走两步创建接口，状态 preparing。
    r = client.post("/api/correction-batches", json={
        "operator": "calibrator-old",
        "note": "旧入口跨月更正的残留批次",
        "items": [
            {"station_id": "MG-LEG", "hour": H_NOV_ISO, "offset_deg": 11},
            {"station_id": "MG-LEG", "hour": H_DEC_ISO, "offset_deg": -15},
        ],
    })
    assert r.status_code == 201, r.text
    bid = r.json()["id"]
    assert r.json()["status"] == "preparing"

    # 列表里能看到待处理批次，可独立 apply
    pending = client.get("/api/correction-batches", params={"status": "preparing"}).json()["batches"]
    assert any(b["id"] == bid for b in pending)

    r = client.post(f"/api/correction-batches/{bid}/apply")
    assert r.status_code == 200, r.text
    applied = r.json()
    assert applied["status"] == "applied"
    assert applied["rebuilt_months"] == [
        {"station_id": "MG-LEG", "month": MONTH_NOV, "readings_rebuilt": 1},
        {"station_id": "MG-LEG", "month": MONTH_DEC, "readings_rebuilt": 1},
    ]
    # 11 月：0+11=11 -> bin0；12 月：0-15=-15 mod360=345 -> bin15
    assert _dist(client, "MG-LEG", MONTH_NOV)["counts"][0] == 1
    dec = _dist(client, "MG-LEG", MONTH_DEC)
    assert dec["counts"][15] == 1

    # 已应用批次不能再 abort / 重复 apply
    assert client.post(f"/api/correction-batches/{bid}/abort", json={"reason": "x"}).status_code == 409
    assert client.post(f"/api/correction-batches/{bid}/apply").status_code == 409


def test_legacy_preparing_batch_apply_failure_remains_processable_after_recovery(client, monkeypatch):
    """旧残留批次在 apply 时遇第二个月重建失败：仍保持 preparing，故障恢复后可成功。"""
    _seed_cross_month(client, station="MG-LEG2")
    bid = client.post("/api/correction-batches", json={
        "items": [
            {"station_id": "MG-LEG2", "hour": H_NOV_ISO, "offset_deg": 11},
            {"station_id": "MG-LEG2", "hour": H_DEC_ISO, "offset_deg": 12},
        ],
    }).json()["id"]

    original = services.rebuild_month_bins

    def _fail_dec(conn, station_id, month):
        if month == MONTH_DEC:
            raise RuntimeError("injected legacy apply failure")
        return original(conn, station_id, month)

    monkeypatch.setattr(services, "rebuild_month_bins", _fail_dec)
    with TestClient(app, raise_server_exceptions=False) as failing:
        r = failing.post(f"/api/correction-batches/{bid}/apply")
    assert r.status_code == 500
    monkeypatch.undo()

    # 两步语义：批次保留为 preparing（与直更入口“不留批次”不同）
    assert client.get(f"/api/correction-batches/{bid}").json()["status"] == "preparing"
    assert client.get(
        "/api/correction-batches", params={"status": "preparing"}
    ).json()["batches"][0]["id"] == bid

    # 独立处理：重试 apply 成功
    r = client.post(f"/api/correction-batches/{bid}/apply")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "applied"
    assert _dist(client, "MG-LEG2", MONTH_DEC)["counts"][1] == 1  # 0+12=12 -> bin1

    # 另一个残留批次也可以走 abort 独立清理
    bid2 = client.post("/api/correction-batches", json={
        "items": [{"station_id": "MG-LEG2", "hour": H_DEC_ISO, "offset_deg": 9}]
    }).json()["id"]
    r = client.post(f"/api/correction-batches/{bid2}/abort", json={"reason": "凭证不足"})
    assert r.status_code == 200
    assert r.json()["status"] == "aborted"
    assert client.post(f"/api/correction-batches/{bid2}/apply").status_code == 409
