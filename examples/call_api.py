# -*- coding: utf-8 -*-
"""不依赖第三方库的调用示例：用 urllib 直接打 API。"""
import json
import pathlib
import sys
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
