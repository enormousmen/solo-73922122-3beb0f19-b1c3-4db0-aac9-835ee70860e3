# -*- coding: utf-8 -*-
"""请求/响应数据模型。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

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
