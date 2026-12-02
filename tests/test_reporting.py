"""报送接口测试：幂等去重、异值整批退回、校验与两种批次形状。"""

from datetime import datetime, timezone

from app.domain import wind_bin_index

MONTH = "2026-11"
H = int(datetime(2026, 11, 15, 8, 0, tzinfo=timezone.utc).timestamp())

DIST = "/api/distributions/monthly?station_id=S1&month=" + MONTH


def test_health_and_binning_meta(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    r = client.get("/api/meta/binning")
    assert r.status_code == 200
    body = r.json()
    assert body["bin_count"] == 16
    assert body["bins"][0]["center_deg"] == 0.0
    assert body["boundary_rule"] == "边界归顺时针一侧"


def test_station_register_and_single_report_idempotent(client):
    r = client.post("/api/stations", json={"id": "S1", "name": "港区一号点", "location": "芝浦"})
    assert r.status_code == 201
    assert r.json()["id"] == "S1"

    r = client.post("/api/readings", json={"station_id": "S1", "ts_utc": H + 10, "direction": 0})
    assert r.status_code == 200, r.text
    assert r.json()["inserted"] == 1
    assert r.json()["duplicates"] == 0

    # 同点同秒同值重报：只计一次
    r = client.post("/api/reports", json={
        "readings": [{"station_id": "S1", "ts_utc": H + 10, "direction": 0}]
    })
    assert r.status_code == 200
    assert r.json()["inserted"] == 0
    assert r.json()["duplicates"] == 1

    dist = client.get(DIST).json()
    assert dist["total"] == 1
    assert dist["counts"][0] == 1
    assert "readings" not in dist  # 供数响应不含原始记录


def test_conflict_with_history_rejects_whole_batch_and_rolls_back(client):
    client.post("/api/stations", json={"id": "S2"})
    r = client.post("/api/reports", json={
        "readings": [{"station_id": "S2", "ts_utc": H, "direction": 100}]
    })
    assert r.json()["inserted"] == 1

    bad_batch = {
        "readings": [
            # 与历史 (S2, H) 同秒但风向 200 != 100
            {"station_id": "S2", "ts_utc": H, "direction": 200},
            # 同一批里本应新受理的读数
            {"station_id": "S2", "ts_utc": H + 999, "direction": 50},
        ]
    }
    r = client.post("/api/reports", json=bad_batch)
    assert r.status_code == 409
    body = r.json()["error"]
    assert body["code"] == "reading_conflict"
    assert body["details"]["existing_direction"] == 100
    assert body["details"]["incoming_direction"] == 200

    # 整批回滚：批内的新读数也不能落库
    raw = client.get("/api/readings", params={"station_id": "S2", "from_ts": H + 999, "to_ts": H + 999})
    assert raw.json()["total_matching"] == 0

    dist = client.get("/api/distributions/monthly?station_id=S2&month=" + MONTH).json()
    assert dist["total"] == 1
    assert dist["counts"][wind_bin_index(100)] == 1


def test_conflict_within_batch_rolls_back_earlier_new_items(client):
    client.post("/api/stations", json={"id": "S4"})
    bad = {"readings": [
        {"station_id": "S4", "ts_utc": H + 1, "direction": 10},   # 先插入（应随回滚消失）
        {"station_id": "S4", "ts_utc": H + 2, "direction": 20},
        {"station_id": "S4", "ts_utc": H + 2, "direction": 21},   # 同批同秒异值
    ]}
    r = client.post("/api/reports", json=bad)
    assert r.status_code == 409
    assert r.json()["error"]["details"]["source"] == "within_batch"

    raw = client.get("/api/readings", params={"station_id": "S4"})
    assert raw.json()["total_matching"] == 0
    dist = client.get("/api/distributions/monthly?station_id=S4&month=" + MONTH).json()
    assert dist["total"] == 0


def test_duplicate_within_batch_same_value_counts_once(client):
    client.post("/api/stations", json={"id": "S5"})
    r = client.post("/api/reports", json={"readings": [
        {"station_id": "S5", "ts_utc": H + 5, "direction": 300},
        {"station_id": "S5", "ts_utc": H + 5, "direction": 300},
    ]})
    assert r.status_code == 200
    assert r.json()["inserted"] == 1
    assert r.json()["duplicates"] == 1
    dist = client.get("/api/distributions/monthly?station_id=S5&month=" + MONTH).json()
    assert dist["total"] == 1
    assert dist["counts"][wind_bin_index(300)] == 1


def test_strict_integer_validation(client):
    assert client.post("/api/readings", json={
        "station_id": "Sx", "ts_utc": H, "direction": 360}).status_code == 422
    assert client.post("/api/readings", json={
        "station_id": "Sx", "ts_utc": H, "direction": -1}).status_code == 422
    assert client.post("/api/readings", json={
        "station_id": "Sx", "ts_utc": H, "direction": 12.5}).status_code == 422
    assert client.post("/api/readings", json={
        "station_id": "", "ts_utc": H, "direction": 1}).status_code == 422
    assert client.post("/api/reports", json={"readings": []}).status_code == 422
    # 两种 station 写法都缺 station_id -> 422
    assert client.post("/api/reports", json={
        "readings": [{"ts_utc": H, "direction": 1}]}).status_code == 422


def test_top_level_station_id_batch_shape(client):
    r = client.post("/api/reports", json={
        "station_id": "S3",
        "readings": [{"ts_utc": H, "direction": 90}],
    })
    assert r.status_code == 200, r.text
    assert r.json()["inserted"] == 1
    dist = client.get("/api/distributions/monthly?station_id=S3&month=" + MONTH).json()
    assert dist["counts"][4] == 1  # 90° 是 4 号箱中心


def test_unknown_station_distribution_is_404(client):
    r = client.get("/api/distributions/monthly?station_id=NOPE&month=" + MONTH)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"


def test_concurrent_reports_do_not_lose_counts(client):
    """多线程并发报送不同秒读数，聚合总数与原始记录数一致。"""
    from concurrent.futures import ThreadPoolExecutor

    from app.schemas import ReadingItemIn, ReportBatchIn
    from app import services

    client.post("/api/stations", json={"id": "SC"})

    def one(i: int):
        batch = ReportBatchIn(readings=[ReadingItemIn(
            station_id="SC", ts_utc=H + 1000 + i, direction=i % 360)])
        return services.submit_report(batch)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(one, range(100)))
    assert sum(r["inserted"] for r in results) == 100

    dist = client.get("/api/distributions/monthly?station_id=SC&month=" + MONTH).json()
    assert dist["total"] == 100
    raw = client.get("/api/readings", params={"station_id": "SC", "limit": 1}).json()
    assert raw["total_matching"] == 100
