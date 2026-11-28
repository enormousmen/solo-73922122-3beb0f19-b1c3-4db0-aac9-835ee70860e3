# -*- coding: utf-8 -*-
"""运单服务数据库上线演练 API（FastAPI 入口）。"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .engine import RehearsalValidationError, run_rehearsal
from .schemas import RehearseRequest, RehearseResponse

app = FastAPI(
    title="Waybill DB Cutover Rehearsal API",
    version="1.0.0",
    description=(
        "接收 SQLite 建表/样本 SQL、至多 5 条迁移语句与新旧两版 SQL 探针，"
        "枚举全部上线顺序并在每个检查点实跑在线版本探针，"
        "给出可上线顺序或具体阻塞步骤与原因。"
    ),
)


@app.exception_handler(RehearsalValidationError)
async def _validation_handler(_request, exc: RehearsalValidationError):
    return JSONResponse(status_code=400, content={"error": str(exc)})


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/v1/rehearse", response_model=RehearseResponse)
def rehearse(req: RehearseRequest) -> RehearseResponse:
    return run_rehearsal(req)
