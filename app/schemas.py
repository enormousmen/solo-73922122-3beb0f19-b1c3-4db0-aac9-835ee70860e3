# -*- coding: utf-8 -*-
"""请求/响应数据模型。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

VersionName = Literal["old", "new"]


class ProbeSpec(BaseModel):
    """单条探针：name 归属版本；statements 先写后查，最后一条必须是 SELECT。"""

    name: str = Field(..., min_length=1, max_length=64)
    version: VersionName
    statements: list[str] = Field(..., min_length=1)
    expected_rows: list[dict[str, Any]] = Field(..., min_length=0)


class RehearseRequest(BaseModel):
    title: str = Field("waybill-db-rehearsal", max_length=128)
    # SQLite 建表 + 样本数据 SQL（允许多条，分号分隔）
    init_sql: str = Field(..., min_length=1)
    # 最多 5 条迁移语句，每个元素为一条 SQL（不允许内部再含分号多条）
    migrations: list[str] = Field(..., min_length=1, max_length=5)
    probes: list[ProbeSpec] = Field(..., min_length=1)


class ProbeResult(BaseModel):
    probe: str
    version: VersionName
    passed: bool
    expected_rows: list[dict[str, Any]]
    actual_rows: list[dict[str, Any]]
    detail: str = ""


class CheckpointReport(BaseModel):
    checkpoint: str
    online_versions: list[VersionName]
    passed: bool
    probe_results: list[ProbeResult]


class CandidateReport(BaseModel):
    feasible: bool
    order: list[str]
    checkpoints: list[CheckpointReport]
    blocked_at: str | None = None
    block_reason: str | None = None


class RehearseResponse(BaseModel):
    feasible: bool
    selected_order: list[str] | None
    candidates_evaluated: int
    accepted_candidates: int
    winner: CandidateReport | None
    blockers: list[CandidateReport]
    note: str


# ---------------------------------------------------------------- 回退（rollback）

class RollbackTx(BaseModel):
    """新版在停写前提交的一笔事务。

    - kind=create：新版开单，wb_no 必须不存在；
    - kind=update_status：按 wb_no 改状态码（单号不存在即失败）；
    - kind=cancel：撤单，即删除该行（单号不存在即失败）；
    - commit=False 表示这笔事务回滚，不留任何变更。
    """

    model_config = ConfigDict(populate_by_name=True)

    tx_id: str | None = Field(
        default=None, max_length=64,
        validation_alias=AliasChoices("tx_id", "txId", "id", "name"),
    )
    kind: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "kind", "action", "type", "operation", "op",
        ),
    )
    wb_no: str | None = Field(
        default=None, max_length=128,
        validation_alias=AliasChoices(
            "wb_no", "wbNo", "waybill_no", "waybillNo", "order_no", "orderNo",
            "waybill_id", "waybillId",
        ),
    )
    # 新版整数状态码；create/update_status 必填
    status_code: int | str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "status_code", "statusCode", "code", "new_status", "newStatus",
        ),
    )
    # 客服备注（可空）
    note: str | None = Field(
        default=None,
        validation_alias=AliasChoices("note", "remark", "comment"),
    )
    created_at: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "created_at", "createdAt", "timestamp", "created_time",
        ),
    )
    commit: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "commit", "committed", "should_commit", "shouldCommit",
        ),
    )
    # 也可用 rollback=true / mode="rollback" 表示该笔回滚
    rollback: bool | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "rollback", "should_rollback", "shouldRollback",
        ),
    )
    mode: Literal["commit", "rollback"] | None = Field(
        default=None,
        validation_alias=AliasChoices("mode", "outcome", "result"),
    )
    # 直接给出新版事务 SQL（一条或多条，同属这一笔）；与结构化字段二选一
    sql: str | list[str] | None = Field(
        default=None,
        validation_alias=AliasChoices("sql", "statements", "sqls"),
    )
    params: list[Any] | dict[str, Any] | None = Field(
        default=None,
        validation_alias=AliasChoices("params", "bind", "binds"),
    )

    def commits(self) -> bool:
        if self.rollback:
            return False
        if self.mode is not None:
            return self.mode == "commit"
        return self.commit

    @model_validator(mode="after")
    def _check_shape(self) -> "RollbackTx":
        if self.sql is not None:
            return self
        if not self.kind:
            raise ValueError("事务缺少 kind（create/update_status/cancel）或 sql")
        key = "".join(ch for ch in str(self.kind).lower() if ch.isalnum())
        if key.startswith("update") or key.startswith("change") or (
            "status" in key and not key.startswith("cancel")
        ):
            if not self.wb_no:
                raise ValueError(f"{self.kind} 事务缺少 wb_no")
        return self


class RollbackRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    title: str = Field("waybill-rollback", max_length=128)
    # 旧库初始化 SQL（沿用样例 waybills 表，含可空 note 列）
    init_sql: str = Field(
        ..., min_length=1,
        validation_alias=AliasChoices(
            "init_sql", "old_init_sql", "initial_sql", "base_sql",
        ),
    )
    transactions: list[RollbackTx] = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "transactions", "txs", "operations", "ops",
            "waybill_transactions",
        ),
    )


class TransactionResult(BaseModel):
    seq: int
    tx_id: str
    kind: str
    committed: bool
    applied: bool
    detail: str = ""


class UnmappedStatus(BaseModel):
    wb_no: str
    status_code: int | None = None
    # 仅当原值不是整数状态码时给出原始状态文本
    status: str | None = None


class RollbackResponse(BaseModel):
    ok: bool
    # 以停写时已提交存量生成的回退库（SQLite 文件内容，base64）
    db_base64: str | None = None
    db_filename: str | None = None
    db_bytes: int | None = None
    download_url: str | None = None
    # 回退库里的 waybills 内容，方便直接查看
    waybills: list[dict[str, Any]] = Field(default_factory=list)
    transaction_results: list[TransactionResult] = Field(default_factory=list)
    committed_transactions: int = 0
    rolled_back_transactions: int = 0
    unmapped_statuses: list[UnmappedStatus] = Field(default_factory=list)
    status_mapping: dict[str, str] = Field(default_factory=dict)
    note: str = ""
    error: str | None = None
