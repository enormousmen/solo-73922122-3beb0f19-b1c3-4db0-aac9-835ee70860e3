# -*- coding: utf-8 -*-
"""运单服务数据库上线演练 API（FastAPI 入口）。"""
from __future__ import annotations

import base64
import shutil
import tempfile

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response

from .engine import RehearsalValidationError, run_rehearsal
from .rollback import RollbackValidationError, run_rollback
from .schemas import (
    RehearseRequest,
    RehearseResponse,
    RollbackRequest,
    RollbackResponse,
)

app = FastAPI(
    title="Waybill DB Cutover Rehearsal API",
    version="1.1.0",
    description=(
        "接收 SQLite 建表/样本 SQL、至多 5 条迁移语句与新旧两版 SQL 探针，"
        "枚举全部上线顺序并在每个检查点实跑在线版本探针，"
        "给出可上线顺序或具体阻塞步骤与原因。"
        "另提供回退 API：按顺序实跑新版开单/改状态/撤单事务（每笔可提交或回滚），"
        "以停写时的已提交存量生成旧版可直接查询的 SQLite 回退库。"
    ),
)


@app.exception_handler(RehearsalValidationError)
async def _validation_handler(_request, exc: RehearsalValidationError):
    return JSONResponse(status_code=400, content={"error": str(exc)})


@app.exception_handler(RollbackValidationError)
async def _rollback_validation_handler(_request, exc: RollbackValidationError):
    return JSONResponse(status_code=400, content={"error": str(exc)})


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/v1/rehearse", response_model=RehearseResponse)
def rehearse(req: RehearseRequest) -> RehearseResponse:
    return run_rehearsal(req)


@app.post(
    "/api/v1/rollback",
    response_model=RollbackResponse,
    responses={200: {"content": {"application/vnd.sqlite3": {}}}},
)
def rollback(req: RollbackRequest, download: bool = False):
    """以停写时已提交的新版事务存量生成旧版回退库。

    - 默认返回 JSON，回退库内容在 ``db_base64`` 中（base64 编码的 SQLite 文件）；
    - ``?download=true`` 时成功直接返回 SQLite 附件；状态码无法映射等失败
      情况仍返回 JSON（``ok=false`` 且不含文件）。
    """
    tmp_root = tempfile.mkdtemp(prefix="rollback_")
    try:
        result = run_rollback(req, tmp_root)
        if download and result.ok and result.db_base64:
            data = base64.b64decode(result.db_base64)
            filename = result.db_filename or "waybills_rollback.sqlite"
            return Response(
                content=data,
                media_type="application/vnd.sqlite3",
                headers={
                    "Content-Disposition":
                        f'attachment; filename="{filename}"',
                    "X-Rollback-Status": "ok",
                },
            )
        return result
    finally:
        # 返回体里的字节已读出，临时工作目录可以立即清理
        shutil.rmtree(tmp_root, ignore_errors=True)
