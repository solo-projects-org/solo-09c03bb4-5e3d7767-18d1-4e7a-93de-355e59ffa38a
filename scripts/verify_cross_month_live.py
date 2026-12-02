#!/usr/bin/env python3
"""跨月直更修复（POST /api/corrections）的真实 HTTP 核验脚本（仅 Python 标准库）。

与 pytest 故障注入互补：本脚本对一个“正在运行的服务”发真实 HTTP 请求，核验
跨月成功回执、两阶段批次独立处理、以及服务重启后数据/批次的持久化。

用法：
    # 1) 启动服务（Docker Compose 或 uvicorn，数据库指向持久卷/目录）
    # 2) 首次核验（会在 STATE_FILE 写入批次号与期望计数）：
    python3 scripts/verify_cross_month_live.py phase1 http://127.0.0.1:8000 \
        /tmp/wind-live/state.json
    # 3) 重启服务（docker compose restart wind-api 或 kill 后重新 uvicorn）
    # 4) 重启后核验：
    python3 scripts/verify_cross_month_live.py phase2 http://127.0.0.1:8000 \
        /tmp/wind-live/state.json

退出码 0 = 全部断言通过。phase1 还会自动处理数据库中预置的“旧入口残留
preparing 跨月批次”（operator=legacy-residue-seed），验证其仍可独立 apply。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

PASS_COUNT = 0


class VerifyFailure(RuntimeError):
    pass


def call(method: str, base: str, path: str, body=None, expect_status: int | None = None):
    url = base.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(url, data=data, method=method,
                  headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=15) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8")
    except URLError as exc:
        raise VerifyFailure(f"无法连接 {url}: {exc.reason}") from exc
    try:
        payload = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        payload = raw
    if expect_status is not None and status != expect_status:
        raise VerifyFailure(f"{method} {path} 期望 {expect_status} 实际 {status}:\n{raw[:800]}")
    return status, payload


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS_COUNT
    if condition:
        PASS_COUNT += 1
        print(f"  ✅ PASS  {name}")
    else:
        print(f"  ❌ FAIL  {name}  {detail}")
        raise VerifyFailure(name)


def ts(y, m, d, h) -> int:
    return int(datetime(y, m, d, h, 0, tzinfo=timezone.utc).timestamp())


H_NOV = ts(2026, 11, 15, 8)   # 1794729600
H2_NOV = H_NOV + 3600         # 2026-11-15T09:00Z
H_DEC = ts(2026, 12, 15, 8)
NOV, DEC = "2026-11", "2026-12"
STATION = "MG-LIVE"
LEGACY = "MG-LEG"


def dist(base: str, station: str, month: str) -> dict:
    _, payload = call("GET", base,
                      f"/api/distributions/monthly?station_id={station}&month={month}",
                      expect_status=200)
    return payload


def phase1(base: str, state_file: str) -> int:
    print(f"=== phase1：跨月直更真实 HTTP 核验  BASE={base} ===")
    _, health = call("GET", base, "/healthz", expect_status=200)
    check("健康检查 ok", health.get("status") == "ok", str(health))

    call("POST", base, "/api/stations",
         {"id": STATION, "name": "跨月直更核验点", "location": "核验"}, expect_status=201)

    # 4 条读数：11 月 H 小时两条（0°、12°）、11 月 H2 小时一条（0°）、12 月 H 小时一条（0°）
    _, rep = call("POST", base, "/api/reports", {"readings": [
        {"station_id": STATION, "ts_utc": H_NOV + 10, "direction": 0},
        {"station_id": STATION, "ts_utc": H_NOV + 20, "direction": 12},
        {"station_id": STATION, "ts_utc": H2_NOV + 10, "direction": 0},
        {"station_id": STATION, "ts_utc": H_DEC + 10, "direction": 0},
    ]}, expect_status=200)
    check("4 条读数受理（首跑 inserted=4；重跑允许全重复）",
          rep["inserted"] + rep["duplicates"] == 4 and rep["rejected"] == 0, str(rep))

    # 1) 跨月直更：11 月 H 小时 +22；12 月 H 小时 +30
    _, receipt = call("POST", base, "/api/corrections", {
        "operator": "verify-cross",
        "note": "phase1 跨月直更",
        "items": [
            {"station_id": STATION, "hour": "2026-11-15T08:00:00Z", "offset_deg": 22},
            {"station_id": STATION, "hour": "2026-12-15T08:00:00Z", "offset_deg": 30},
        ],
    }, expect_status=201)
    check("回执批次号为 CB- 前缀", str(receipt.get("id", "")).startswith("CB-"), str(receipt)[:300])
    check("回执状态 applied", receipt.get("status") == "applied", str(receipt)[:300])
    check("回执含两条 items 且 hour_ts 规范化",
          receipt.get("item_count") == 2
          and receipt["items"] == [
              {"station_id": STATION, "hour_ts": H_NOV, "offset_deg": 22},
              {"station_id": STATION, "hour_ts": H_DEC, "offset_deg": 30},
          ], str(receipt.get("items")))
    check("回执 rebuilt_months 含各月重算条数（11月3条、12月1条）",
          receipt.get("rebuilt_months") == [
              {"station_id": STATION, "month": NOV, "readings_rebuilt": 3},
              {"station_id": STATION, "month": DEC, "readings_rebuilt": 1},
          ], str(receipt.get("rebuilt_months")))
    direct_bid = receipt["id"]

    nov = dist(base, STATION, NOV)
    dec = dist(base, STATION, DEC)
    # 11 月：0+22=22->bin1；12+22=34->bin2；H2 读数无偏角 0->bin0
    check("11 月计数 = bin0:1 bin1:1 bin2:1（新偏角）",
          nov["counts"] == [1, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
          str(nov["counts"]))
    check("11 月 total=3（各计一次）", nov["total"] == 3, str(nov["total"]))
    # 12 月：0+30=30 -> bin1
    check("12 月计数 bin1=1（0+30=30）",
          dec["counts"][1] == 1 and dec["total"] == 1, str(dec["counts"]))

    # 2) 列表中直更批次 applied，且 MG-LIVE 无 preparing 残留
    _, listed = call("GET", base, "/api/correction-batches")
    batches = listed["batches"]
    mine = [b for b in batches if b["id"] == direct_bid]
    check("列表包含本次直更批次且 applied",
          len(mine) == 1 and mine[0]["status"] == "applied", str(mine))
    _, pending = call("GET", base, "/api/correction-batches?status=preparing")
    check("preparing 列表中没有 MG-LIVE 的直更残留",
          all(not any(i["station_id"] == STATION for i in b["items"])
              for b in pending["batches"]),
          str([(b["id"], b["status"]) for b in pending["batches"]]))

    # 3) 原有两步流程：对 11 月 H2 小时 -15 建 preparing 并独立 apply
    _, b2 = call("POST", base, "/api/correction-batches", {
        "operator": "verify-two-step",
        "items": [{"station_id": STATION, "hour": "2026-11-15T09:00:00Z", "offset_deg": -15}],
    }, expect_status=201)
    twostep_bid = b2["id"]
    check("两步批次创建为 preparing", b2["status"] == "preparing", str(b2.get("status")))
    _, applied2 = call("POST", base, f"/api/correction-batches/{twostep_bid}/apply",
                       expect_status=200)
    check("两步批次 apply 成功且重建 11 月 3 条",
          applied2["status"] == "applied"
          and any(m["month"] == NOV and m["readings_rebuilt"] == 3
                  for m in applied2.get("rebuilt_months", [])),
          str(applied2.get("rebuilt_months")))
    nov2 = dist(base, STATION, NOV)
    # H2 读数 0-15=345 -> bin15；H 小时两条仍为 bin1/bin2
    check("两步 apply 后 11 月 = bin1:1 bin2:1 bin15:1（同点不同小时互不影响）",
          nov2["counts"] == [0, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1],
          str(nov2["counts"]))

    # 4) 另一个两步批次 abort 独立清理；aborted 后 apply -> 409
    _, b3 = call("POST", base, "/api/correction-batches", {
        "items": [{"station_id": STATION, "hour": "2026-11-15T09:00:00Z", "offset_deg": 9}]
    }, expect_status=201)
    aborted_bid = b3["id"]
    _, ab = call("POST", base, f"/api/correction-batches/{aborted_bid}/abort",
                 {"reason": "核验 abort 路径"}, expect_status=200)
    check("abort 成功", ab["status"] == "aborted", str(ab.get("status")))
    call("POST", base, f"/api/correction-batches/{aborted_bid}/apply", expect_status=409)
    check("已 abort 批次 apply 返回 409", True)
    nov3 = dist(base, STATION, NOV)
    check("abort 不改变已生效分布（H2 仍为 -15 的 bin15）",
          nov3["counts"] == nov2["counts"], f"{nov3['counts']} vs {nov2['counts']}")

    # 5) 预置的“旧入口跨月失败残留” preparing 批次（MG-LEG）仍可独立 apply
    legacy_bid = None
    _, pending_all = call("GET", base, "/api/correction-batches?status=preparing")
    for b in pending_all["batches"]:
        if b.get("operator") == "legacy-residue-seed" and \
                any(i["station_id"] == LEGACY for i in b.get("items", [])):
            legacy_bid = b["id"]
            break
    if legacy_bid:
        _, la = call("POST", base, f"/api/correction-batches/{legacy_bid}/apply",
                     expect_status=200)
        check("旧卷残留 preparing 跨月批次可独立 apply",
              la["status"] == "applied"
              and la["rebuilt_months"] == [
                  {"station_id": LEGACY, "month": NOV, "readings_rebuilt": 1},
                  {"station_id": LEGACY, "month": DEC, "readings_rebuilt": 1},
              ], str(la.get("rebuilt_months")))
        check("残留批次生效后 11 月 0+11=11 -> bin0",
              dist(base, LEGACY, NOV)["counts"][0] == 1)
        check("残留批次生效后 12 月 0+30=30 -> bin1",
              dist(base, LEGACY, DEC)["counts"][1] == 1)
    else:
        print("  ⏭️  SKIP  未发现 operator=legacy-residue-seed 的预置残留批次"
              "（可用 scripts/verify_cross_month_live.py 配套的种子方式制造）")

    state = {
        "direct_bid": direct_bid,
        "twostep_bid": twostep_bid,
        "aborted_bid": aborted_bid,
        "legacy_bid": legacy_bid,
        "nov_counts": nov3["counts"],
        "dec_counts": dec["counts"],
        "legacy_nov_counts": dist(base, LEGACY, NOV)["counts"] if legacy_bid else None,
        "legacy_dec_counts": dist(base, LEGACY, DEC)["counts"] if legacy_bid else None,
    }
    state_path = Path(state_file)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with state_path.open("w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    print(f"\n=== phase1 完成：{PASS_COUNT} 项断言通过；状态写入 {state_file} ===")
    return PASS_COUNT


def phase2(base: str, state_file: str) -> int:
    print(f"=== phase2：服务重启后持久化核验  BASE={base} ===")
    with open(state_file, encoding="utf-8") as fh:
        state = json.load(fh)

    _, health = call("GET", base, "/healthz", expect_status=200)
    check("重启后健康检查 ok", health.get("status") == "ok", str(health))

    _, d = call("GET", base, f"/api/correction-batches/{state['direct_bid']}",
                expect_status=200)
    check("重启后直更批次仍为 applied", d["status"] == "applied"
          and d["id"] == state["direct_bid"], str(d.get("status")))
    _, t = call("GET", base, f"/api/correction-batches/{state['twostep_bid']}",
                expect_status=200)
    check("重启后两步批次仍为 applied", t["status"] == "applied", str(t.get("status")))
    _, a = call("GET", base, f"/api/correction-batches/{state['aborted_bid']}",
                expect_status=200)
    check("重启后 abort 批次仍为 aborted", a["status"] == "aborted", str(a.get("status")))

    check("重启后 11 月聚合计数与重启前一致",
          dist(base, STATION, NOV)["counts"] == state["nov_counts"],
          f"{dist(base, STATION, NOV)['counts']} vs {state['nov_counts']}")
    check("重启后 12 月聚合计数与重启前一致",
          dist(base, STATION, DEC)["counts"] == state["dec_counts"],
          f"{dist(base, STATION, DEC)['counts']} vs {state['dec_counts']}")

    _, pending = call("GET", base, "/api/correction-batches?status=preparing")
    check("重启后没有任何 MG-LIVE/MG-LEG 的待处理批次",
          all(not any(i["station_id"] in (STATION, LEGACY) for i in b.get("items", []))
              for b in pending["batches"]),
          str([b["id"] for b in pending["batches"]]))

    if state.get("legacy_bid"):
        _, lb = call("GET", base, f"/api/correction-batches/{state['legacy_bid']}",
                     expect_status=200)
        check("重启后旧残留批次为 applied", lb["status"] == "applied", str(lb.get("status")))
        check("重启后旧残留 11 月计数一致",
              dist(base, LEGACY, NOV)["counts"] == state["legacy_nov_counts"])
        check("重启后旧残留 12 月计数一致",
              dist(base, LEGACY, DEC)["counts"] == state["legacy_dec_counts"])

    print(f"\n=== phase2 完成：累计 {PASS_COUNT} 项断言通过（含重启持久化） ===")
    return PASS_COUNT


def main() -> int:
    phase = sys.argv[1] if len(sys.argv) > 1 else "phase1"
    base = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8000"
    state_file = sys.argv[3] if len(sys.argv) > 3 else "/tmp/wind-live/state.json"
    if phase == "phase1":
        phase1(base, state_file)
    elif phase == "phase2":
        phase2(base, state_file)
    else:
        print(f"未知 phase: {phase}（应为 phase1 或 phase2）", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except VerifyFailure as exc:
        print(f"\n❌ 核验失败: {exc}", file=sys.stderr)
        sys.exit(1)
