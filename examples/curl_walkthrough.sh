#!/usr/bin/env bash
# 港区风向报送/供数/更正 —— 可直接试跑的 curl 请求走查。
#
# 用法：
#   1) 启动服务：  docker compose up --build -d   （或本地 uvicorn）
#   2) 运行本脚本：bash examples/curl_walkthrough.sh
#      可选：BASE_URL=http://127.0.0.1:8000 bash examples/curl_walkthrough.sh
#
# 脚本只依赖 curl；若本机有 python3，响应会被 json.tool 美化。
# 带 ✅/❌ 断言的完整自测见 scripts/demo_flow.py（python3 scripts/demo_flow.py）。
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
STATION="MG-01"
MONTH="2026-11"
# 2026-11-15T08:00:00Z 的 UTC 秒（GNU date；也可直接写死 1794729600 附近值）
H="$(date -u -d '2026-11-15 08:00:00' +%s 2>/dev/null || echo 1794729600)"

pp() {
  if command -v python3 >/dev/null 2>&1; then python3 -m json.tool; else cat; fi
}

step() { printf '\n========================================\n▶ %s\n========================================\n' "$1"; }
req() { echo "+ curl $*" >&2; curl -sS "$@"; echo; }

step "0. 健康检查"
req "${BASE_URL}/healthz" | pp

step "1. 注册测点（幂等）"
curl -sS -X POST "${BASE_URL}/api/stations" -H 'Content-Type: application/json' \
  -d "{\"id\":\"${STATION}\",\"name\":\"港区风向标-01\",\"location\":\"港区\"}" | pp

step "2. 成批报送历史读数（正北0顺时针；H=2026-11-15T08:00Z 整点秒=${H}）"
curl -sS -X POST "${BASE_URL}/api/reports" -H 'Content-Type: application/json' \
  -d "{\"readings\":[
        {\"station_id\":\"${STATION}\",\"ts_utc\":$((H+10)),\"direction\":0},
        {\"station_id\":\"${STATION}\",\"ts_utc\":$((H+20)),\"direction\":11},
        {\"station_id\":\"${STATION}\",\"ts_utc\":$((H+30)),\"direction\":12},
        {\"station_id\":\"${STATION}\",\"ts_utc\":$((H+50)),\"direction\":200},
        {\"station_id\":\"${STATION}\",\"ts_utc\":$((H+3600)),\"direction\":90}
      ]}" | pp

step "3. 同点同秒同值重报（duplicates=1，不重复计数）"
curl -sS -X POST "${BASE_URL}/api/reports" -H 'Content-Type: application/json' \
  -d "{\"readings\":[{\"station_id\":\"${STATION}\",\"ts_utc\":$((H+10)),\"direction\":0}]}" | pp

step "4. 查旧偏角下的 2026-11 月 16 方位分布（查询只读聚合表）"
curl -sS "${BASE_URL}/api/distributions/monthly?station_id=${STATION}&month=${MONTH}" | pp

step "5. 创建校准更正批次（preparing；08UTC 小时偏角 +11°）—— 此步不影响查询"
BATCH="$(curl -sS -X POST "${BASE_URL}/api/correction-batches" -H 'Content-Type: application/json' \
  -d "{\"operator\":\"calibrator-wang\",\"note\":\"风向标装偏+11°\",
       \"items\":[{\"station_id\":\"${STATION}\",\"hour\":\"2026-11-15T08:00:00Z\",\"offset_deg\":11}]}")"
echo "$BATCH" | pp
BID="$(printf '%s' "$BATCH" | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])' 2>/dev/null || true)"
echo "批次 ID = ${BID:-<从上面响应中复制>}"

step "6. 准备期间照常补报 340°（此时仍按旧偏角分箱）"
curl -sS -X POST "${BASE_URL}/api/readings" -H 'Content-Type: application/json' \
  -d "{\"station_id\":\"${STATION}\",\"ts_utc\":$((H+40)),\"direction\":340}" | pp

step "7. 准备期间查数：沿用旧偏角（340° 在 bin15）"
curl -sS "${BASE_URL}/api/distributions/monthly?station_id=${STATION}&month=${MONTH}" | pp

step "8. 同点同秒异值 -> 整批 409 退回（批内夹带的新读数也回滚）"
curl -sS -w '\nHTTP_STATUS=%{http_code}\n' -X POST "${BASE_URL}/api/reports" -H 'Content-Type: application/json' \
  -d "{\"readings\":[
        {\"station_id\":\"${STATION}\",\"ts_utc\":$((H+10)),\"direction\":250},
        {\"station_id\":\"${STATION}\",\"ts_utc\":$((H+700)),\"direction\":7}
      ]}"

step "9. 应用更正批次：整批偏角一同生效，重建月分布（含准备期间补报）"
if [ -n "$BID" ]; then
  curl -sS -X POST "${BASE_URL}/api/correction-batches/${BID}/apply" | pp
else
  echo "未解析到 BID，请把第 5 步返回的 id 填入："
  echo "  curl -X POST ${BASE_URL}/api/correction-batches/<BATCH_ID>/apply"
fi

step "10. 更正后查数：340+11=351 跨正北入 bin0；11+11=22、12+11=23 入 bin1"
curl -sS "${BASE_URL}/api/distributions/monthly?station_id=${STATION}&month=${MONTH}" | pp

step "11. 更正失败/撤销路径：建批次后 abort（旧偏角与读数保留）"
B2="$(curl -sS -X POST "${BASE_URL}/api/correction-batches" -H 'Content-Type: application/json' \
  -d "{\"items\":[{\"station_id\":\"${STATION}\",\"hour\":\"2026-11-15T09:00:00Z\",\"offset_deg\":-5}]}")"
echo "$B2" | pp
B2ID="$(printf '%s' "$B2" | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])' 2>/dev/null || true)"
if [ -n "$B2ID" ]; then
  curl -sS -X POST "${BASE_URL}/api/correction-batches/${B2ID}/abort" \
    -H 'Content-Type: application/json' -d '{"reason":"校准凭证不足，更正失败"}' | pp
  echo "-- 对已 abort 批次再 apply -> 409 --"
  curl -sS -w '\nHTTP_STATUS=%{http_code}\n' -X POST "${BASE_URL}/api/correction-batches/${B2ID}/apply"
fi

step "12. 批次列表 / 原始读数核对 / 箱几何说明"
curl -sS "${BASE_URL}/api/correction-batches" | pp
curl -sS "${BASE_URL}/api/readings?station_id=${STATION}&limit=20" | pp
curl -sS "${BASE_URL}/api/meta/binning" | pp

echo
echo "走查完成。完整带断言的自测请运行：python3 scripts/demo_flow.py"
