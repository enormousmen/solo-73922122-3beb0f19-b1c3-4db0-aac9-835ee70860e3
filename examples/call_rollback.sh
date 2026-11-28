#!/usr/bin/env bash
# 调用回退 API 的示例脚本：先演示 JSON 报告，再下载回退库并用 sqlite3/旧版 SQL 查询。
# 用法: BASE_URL=http://localhost:8000 ./examples/call_rollback.sh
set -euo pipefail
BASE_URL="${BASE_URL:-http://localhost:8000}"
HERE="$(cd "$(dirname "$0")" && pwd)"
REQ="${1:-${HERE}/rollback_waybill.json}"
OUT="${2:-waybills_rollback.sqlite}"

curl -sS "${BASE_URL}/healthz" && echo

echo "=== JSON 报告 ==="
curl -sS -X POST "${BASE_URL}/api/v1/rollback" \
  -H 'Content-Type: application/json' \
  --data-binary "@${REQ}" | python3 -m json.tool

echo "=== 下载回退库 -> ${OUT} ==="
curl -sS -X POST "${BASE_URL}/api/v1/rollback?download=true" \
  -H 'Content-Type: application/json' \
  --data-binary "@${REQ}" \
  -o "${OUT}"

echo "=== 用旧版 SQL 直接查询 ==="
if command -v sqlite3 >/dev/null 2>&1; then
  sqlite3 "${OUT}" 'SELECT wb_no, status, note FROM waybills ORDER BY wb_no;'
else
  python3 - "${OUT}" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
for row in conn.execute(
    "SELECT wb_no, status, note FROM waybills ORDER BY wb_no"
):
    print(row)
PY
fi
