#!/usr/bin/env python3
"""港区风向分布更正 —— 端到端可试跑/自测脚本（仅用 Python 标准库）。

对一个正在运行的服务完整走一遍需求场景并做断言：
  1. 注册测点、报送一批历史读数（含重复重报）；
  2. 查旧偏角下的 16 方位分布；
  3. 创建校准更正批次（preparing），准备期间照常补报 + 查数（沿用旧偏角）；
  4. 验证同点同秒异值整批退回；
  5. 应用更正批次，整批偏角生效，准备期间补报的读数按新偏角计入；
  6. 演示失败/撤销路径与重复应用冲突；
  7. 校验非法输入返回 422。

用法：
    python3 scripts/demo_flow.py [BASE_URL]
默认 BASE_URL 取环境变量 BASE_URL，否则 http://127.0.0.1:8000
退出码 0 = 全部断言通过。

建议先启动服务：
    docker compose up --build -d
或本地：
    WIND_DB_PATH=/tmp/wind-demo.db python3 -m uvicorn app.main:app --port 8000
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASE_URL", "http://127.0.0.1:8000")
STATION = "MG-01"
MONTH = "2026-11"
H = int(datetime(2026, 11, 15, 8, 0, tzinfo=timezone.utc).timestamp())
H_ISO = "2026-11-15T08:00:00Z"
H2_ISO = "2026-11-15T09:00:00Z"

PASS_COUNT = 0


class DemoFailure(RuntimeError):
    pass


def call(method: str, path: str, body=None, expect_status: int | None = None):
    url = BASE_URL.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(url, data=data, method=method,
                  headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=10) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8")
    except URLError as exc:
        raise DemoFailure(f"无法连接 {url}: {exc.reason}。请先启动服务（docker compose up 或 uvicorn）。") from exc
    try:
        payload = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        payload = raw
    if expect_status is not None and status != expect_status:
        raise DemoFailure(
            f"{method} {path} 期望 HTTP {expect_status}，实际 {status}:\n{raw[:800]}"
        )
    return status, payload


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS_COUNT
    if condition:
        PASS_COUNT += 1
        print(f"  ✅ PASS  {name}")
    else:
        print(f"  ❌ FAIL  {name}  {detail}")
        raise DemoFailure(name)


def counts_of(payload: dict) -> list[int]:
    return payload["counts"]


def print_distribution(title: str, dist: dict) -> None:
    print(f"\n  —— {title}（{dist['station_id']} {dist['month']}，total={dist['total']}）——")
    for b in dist["bins"]:
        if b["count"]:
            print(f"     bin {b['index']:2d} 中心 {b['center_deg']:6.2f}° "
                  f"区间 [{b['lower_bound_deg']:7.2f}, {b['upper_bound_deg']:7.2f}) "
                  f"计数 {b['count']}")
    print(f"     counts[0..15] = {counts_of(dist)}")


def main() -> int:
    print(f"=== 港区风向更正端到端演示  BASE_URL={BASE_URL} ===")

    # 0) 健康检查
    status, health = call("GET", "/healthz", expect_status=200)
    check("健康检查 /healthz", health.get("status") == "ok", str(health))

    # 1) 注册测点（重复执行也安全：upsert）
    call("POST", "/api/stations",
         {"id": STATION, "name": "港区风向标-01（演示）", "location": "港区"},
         expect_status=201)
    check("注册/更新测点", True)

    # 2) 报送首批历史读数
    seed = {"readings": [
        {"station_id": STATION, "ts_utc": H + 10, "direction": 0},
        {"station_id": STATION, "ts_utc": H + 20, "direction": 11},
        {"station_id": STATION, "ts_utc": H + 30, "direction": 12},
        {"station_id": STATION, "ts_utc": H + 50, "direction": 200},
        {"station_id": STATION, "ts_utc": H + 3600, "direction": 90},
    ]}
    _, rep = call("POST", "/api/reports", seed, expect_status=200)
    # 首次运行 inserted=5；重复运行全部为 duplicates
    check("首批读数受理（新读 5 或重跑去重）",
          rep["inserted"] + rep["duplicates"] == 5 and rep["rejected"] == 0,
          str(rep))

    dist_path = f"/api/distributions/monthly?station_id={STATION}&month={MONTH}"
    _, old = call("GET", dist_path, expect_status=200)
    old_expected = [2, 1, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0]
    print_distribution("更正前 · 旧偏角 0", old)
    check("更正前 16 箱计数符合手算", counts_of(old) == old_expected,
          f"got {counts_of(old)} want {old_expected}")

    # 3) 创建更正批次（preparing）：H 小时偏角 +11°
    _, batch = call("POST", "/api/correction-batches", {
        "operator": "calibrator-demo",
        "note": "风向标装偏演示：08UTC 小时 +11°",
        "items": [{"station_id": STATION, "hour": H_ISO, "offset_deg": 11}],
    }, expect_status=201)
    bid = batch["id"]
    check("更正批次创建为 preparing", batch["status"] == "preparing" and bid.startswith("CB-"),
          str(batch))

    # 4) 准备期间查数：沿用旧偏角
    _, during_query = call("GET", dist_path, expect_status=200)
    check("准备期间查询沿用旧偏角", counts_of(during_query) == old_expected,
          f"got {counts_of(during_query)}")

    # 5) 准备期间照常补报 r4=340°
    _, r4 = call("POST", "/api/readings",
                 {"station_id": STATION, "ts_utc": H + 40, "direction": 340},
                 expect_status=200)
    check("准备期间补报受理（新读或同值去重）",
          r4["inserted"] == 1 or r4["duplicates"] == 1, str(r4))

    _, during = call("GET", dist_path, expect_status=200)
    during_expected = [2, 1, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 1]
    print_distribution("准备期间 · 补报后仍按旧偏角", during)
    check("准备期间补报按旧偏角入 bin15(340°)", counts_of(during) == during_expected,
          f"got {counts_of(during)} want {during_expected}")
    check("准备期间总计数为 6", during["total"] == 6, str(during["total"]))

    # 6) 同值重报只计一次
    _, dup = call("POST", "/api/reports", {"readings": [
        {"station_id": STATION, "ts_utc": H + 10, "direction": 0}]},
        expect_status=200)
    check("同点同秒同值重报去重", dup["inserted"] == 0 and dup["duplicates"] == 1, str(dup))

    # 7) 异值冲突整批退回（批内夹带的新读数也回滚）
    status, conflict = call("POST", "/api/reports", {"readings": [
        {"station_id": STATION, "ts_utc": H + 10, "direction": 250},
        {"station_id": STATION, "ts_utc": H + 700, "direction": 7},
    ]}, expect_status=409)
    check("同点同秒异值返回 409 reading_conflict",
          conflict["error"]["code"] == "reading_conflict", str(conflict))
    _, raw = call("GET", f"/api/readings?station_id={STATION}&from_ts={H + 700}&to_ts={H + 700}",
                  expect_status=200)
    check("冲突批次整批回滚（夹带读数未入库）", raw["total_matching"] == 0, str(raw))
    _, after_conflict = call("GET", dist_path, expect_status=200)
    check("冲突后分布不变（total=6）", after_conflict["total"] == 6, str(after_conflict["total"]))

    # 8) 应用更正：整批生效 + 重建
    _, applied = call("POST", f"/api/correction-batches/{bid}/apply", expect_status=200)
    check("更正应用成功且状态 applied", applied["status"] == "applied", str(applied))
    check("重建覆盖 2026-11 全部 6 条读数",
          any(m["month"] == MONTH and m["readings_rebuilt"] == 6
              for m in applied.get("rebuilt_months", [])),
          str(applied.get("rebuilt_months")))

    _, new = call("GET", dist_path, expect_status=200)
    new_expected = [2, 2, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0]
    print_distribution("更正成功后 · 新偏角 +11°（含准备期间补报）", new)
    check("应用后 16 箱计数 = 手算新分布", counts_of(new) == new_expected,
          f"got {counts_of(new)} want {new_expected}")
    check("准备期间受理的 340° 按 +11° 后 351° 计入 bin0",
          new["counts"][0] == 2 and new["counts"][15] == 0, str(new["counts"]))

    # 9) 重复应用 -> 409
    status, again = call("POST", f"/api/correction-batches/{bid}/apply", expect_status=409)
    check("重复应用被拒绝 409", again["error"]["code"] == "batch_state_conflict", str(again))

    # 10) 失败/撤销路径：第二个批次 abort，偏角不生效
    _, b2 = call("POST", "/api/correction-batches", {
        "operator": "calibrator-demo",
        "note": "应被撤销的 H2 小时 -5°",
        "items": [{"station_id": STATION, "hour": H2_ISO, "offset_deg": -5}],
    }, expect_status=201)
    _, aborted = call("POST", f"/api/correction-batches/{b2['id']}/abort",
                     {"reason": "演示更正失败：校准凭证不足"}, expect_status=200)
    check("失败批次可 abort 且保留旧偏角", aborted["status"] == "aborted", str(aborted))
    status, apply_aborted = call("POST", f"/api/correction-batches/{b2['id']}/apply",
                                 expect_status=409)
    check("已 abort 批次不可应用", apply_aborted["error"]["code"] == "batch_state_conflict",
          str(apply_aborted))
    _, final_dist = call("GET", dist_path, expect_status=200)
    check("撤销不改变已生效分布（H2 仍按 0，90° 在 bin4）",
          counts_of(final_dist) == new_expected, f"got {counts_of(final_dist)}")

    # 11) 非法输入 422
    call("POST", "/api/readings",
         {"station_id": STATION, "ts_utc": H, "direction": 360}, expect_status=422)
    check("风向 360 被严格校验拒绝（422）", True)
    call("POST", "/api/correction-batches",
         {"items": [{"station_id": STATION, "hour": H_ISO, "offset_deg": "十"}]},
         expect_status=422)
    check("非整数偏角被拒绝（422）", True)

    print(f"\n=== 全部 {PASS_COUNT} 项断言通过 ✅  服务: {BASE_URL} ===")
    print("交互式文档: " + BASE_URL + "/docs")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DemoFailure as exc:
        print(f"\n❌ 演示失败: {exc}", file=sys.stderr)
        sys.exit(1)
