#!/usr/bin/env bash
# 调用上线演练 API 的示例脚本。
# 用法: BASE_URL=http://localhost:8000 ./examples/call_api.sh [请求文件]
set -euo pipefail
BASE_URL="${BASE_URL:-http://localhost:8000}"
REQ="${1:-examples/feasible_waybill_cutover.json}"

curl -sS "${BASE_URL}/healthz" && echo
curl -sS -X POST "${BASE_URL}/api/v1/rehearse" \
  -H 'Content-Type: application/json' \
  --data-binary "@${REQ}" | python3 -m json.tool
