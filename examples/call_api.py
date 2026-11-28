# -*- coding: utf-8 -*-
"""不依赖第三方库的调用示例：用 urllib 直接打 API。"""
import json
import pathlib
import sqlite3
import sys
import tempfile
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
HERE = pathlib.Path(__file__).resolve().parent


def post(path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


for fname in ("feasible_waybill_cutover.json", "infeasible_blocked.json"):
    payload = json.loads((HERE / fname).read_text(encoding="utf-8"))
    report = post("/api/v1/rehearse", payload)
    print(f"=== {fname} ===")
    print("feasible:", report["feasible"])
    if report["feasible"]:
        print("selected_order:", " -> ".join(report["selected_order"]))
    else:
        for b in report["blockers"][:3]:
            print(" blocked:", b["order"], "@", b["blocked_at"], "->", b["block_reason"])
    print()


def post_bytes(path: str, payload: dict) -> bytes:
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


# ---- 回退：JSON 报告 ----
payload = json.loads((HERE / "rollback_waybill.json").read_text(encoding="utf-8"))
report = post("/api/v1/rollback", payload)
print("=== rollback_waybill.json ===")
print("ok:", report["ok"], "| committed:",
      report["committed_transactions"], "| rolled back:",
      report["rolled_back_transactions"])
for row in report["waybills"]:
    print(" ", row["wb_no"], row["status"], "note=", row["note"])
print()

# ---- 回退：下载 SQLite 文件，模拟旧版直接用 SQL 查询 ----
data = post_bytes("/api/v1/rollback?download=true", payload)
with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as tmp:
    tmp.write(data)
    path = tmp.name
conn = sqlite3.connect(path)
try:
    print("=== 回退库（旧版 SQL 直接查询）===")
    for row in conn.execute(
        "SELECT wb_no, status, note FROM waybills ORDER BY wb_no"
    ):
        print(" ", row)
finally:
    conn.close()
    pathlib.Path(path).unlink(missing_ok=True)
print()

# ---- 回退：存在未知状态码时不产出文件 ----
payload = json.loads((HERE / "rollback_blocked.json").read_text(encoding="utf-8"))
report = post("/api/v1/rollback", payload)
print("=== rollback_blocked.json ===")
print("ok:", report["ok"], "| db_base64:", report["db_base64"])
for u in report["unmapped_statuses"]:
    print("  unmapped:", u["wb_no"], u["status_code"])
print("note:", report["note"])

