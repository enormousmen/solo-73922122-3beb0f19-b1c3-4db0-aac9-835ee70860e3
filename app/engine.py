# -*- coding: utf-8 -*-
"""
上线演练引擎。

候选动作
  migrate:<i>          执行第 i 条迁移（按输入顺序，下标 1 起）
  activate:new         新版开始在线（双跑开始）
  deactivate:old       旧版下线

约束
  - 迁移必须按 1..n 的相对顺序出现；
  - activate:new 必须在 deactivate:old 之前；
  - 起点 old 在线，因此所有合法顺序都会经历至少一个双跑检查点。

评估方式
  - 每个候选顺序都从同一份初始库（init_sql 产物）重新播放；
  - 只有迁移会写入工作库；探针在检查点对工作库做副本试跑，写入不落回工作库；
  - 初始检查点与每个动作后的检查点，都要实跑当时所有在线版本的全部探针；
  - 探针结果（无序多重集）与 expected_rows 完全一致才算通过；
  - 任一探针不过，该候选在该检查点阻塞。
"""
from __future__ import annotations

import itertools
import os
import shutil
import sqlite3
import tempfile
import uuid
from dataclasses import dataclass

from . import sql_guard
from .schemas import (
    CandidateReport,
    CheckpointReport,
    ProbeResult,
    ProbeSpec,
    RehearseRequest,
    RehearseResponse,
)

ACT_ACTIVATE = "activate:new"
ACT_DEACTIVATE = "deactivate:old"


class RehearsalValidationError(ValueError):
    """请求内容不合法（应映射为 HTTP 400）。"""


# ---------------------------------------------------------------- 基础工具

def _open(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _backup(src_path: str, dst_path: str) -> None:
    """SQLite 在线备份，保证得到一致性快照副本。"""
    src = _open(src_path)
    try:
        dst = _open(dst_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _canon(value):
    if isinstance(value, (bytes, bytearray)):
        return ("bytes", bytes(value).hex())
    if isinstance(value, float):
        return ("float", value)
    return ("v", value)


def _rows_equal(expected: list[dict], actual: list[dict]) -> bool:
    if len(expected) != len(actual):
        return False
    def bag(rows):
        return sorted(
            tuple(sorted((k, _canon(v)) for k, v in row.items())) for row in rows
        )
    return bag(expected) == bag(actual)


# ---------------------------------------------------------------- 初始库

def build_initial_db(init_sql: str, workdir: str) -> str:
    """执行 init_sql 建初始库；每条语句先过静态白名单与回滚验证。"""
    base_path = os.path.join(workdir, "base.db")
    statements = sql_guard.split_statements(init_sql)
    if not statements:
        raise RehearsalValidationError("init_sql 没有可执行语句")
    conn = _open(base_path)
    try:
        for stmt in statements:
            # 初始库上的建表/样本语句同样必须可回滚
            try:
                sql_guard.admit(stmt, allow_query=False, verify_conn=conn)
            except ValueError as exc:
                raise RehearsalValidationError(
                    f"init_sql 语句被准入守卫拒绝: {exc}"
                ) from exc
            conn.execute(stmt)
        conn.commit()
    except sqlite3.Error as exc:
        raise RehearsalValidationError(f"init_sql 执行失败: {exc}") from exc
    finally:
        conn.close()
    return base_path


def validate_migrations(migrations: list[str], base_path: str) -> None:
    """
    逐条静态校验 + 回滚验证。scratch 库按顺序累积提交前序迁移，
    这样既能验证每条语句可回滚，也能验证它在迁移链路上真实可执行；
    scratch 库最终丢弃，不影响初始库。
    """
    if len(migrations) > 5:
        raise RehearsalValidationError("迁移语句最多 5 条")
    scratch = base_path + ".scratch"
    shutil.copyfile(base_path, scratch)
    conn = _open(scratch)
    try:
        for idx, raw in enumerate(migrations, start=1):
            stmts = sql_guard.split_statements(raw)
            if len(stmts) != 1:
                raise RehearsalValidationError(
                    f"迁移 #{idx} 必须恰好是一条语句（检测到 {len(stmts)} 条）"
                )
            stmt = stmts[0]
            try:
                # SAVEPOINT 内实跑并回滚，确认可回滚且当前状态下可执行
                sql_guard.admit(stmt, allow_query=False, verify_conn=conn)
            except ValueError as exc:
                raise RehearsalValidationError(
                    f"迁移 #{idx} 被准入守卫拒绝: {exc}"
                ) from exc
            # 验证通过后在 scratch 上真正应用，供后续迁移验证使用
            try:
                conn.execute(stmt)
                conn.commit()
            except sqlite3.Error as exc:
                raise RehearsalValidationError(
                    f"迁移 #{idx} 应用失败: {exc}"
                ) from exc
    finally:
        conn.close()
        os.unlink(scratch)


def validate_probes(probes: list[ProbeSpec]) -> None:
    for probe in probes:
        stmts = sql_guard.split_statements(";".join(probe.statements))
        if len(stmts) != len(probe.statements):
            raise RehearsalValidationError(
                f"探针 {probe.name} 的 statements 中存在空条目或一条里含多条语句"
            )
        for s in stmts[:-1]:
            try:
                sql_guard.static_check(s, allow_query=True)
            except ValueError as exc:
                raise RehearsalValidationError(
                    f"探针 {probe.name} 写入语句被拒绝: {exc}"
                ) from exc
        last = stmts[-1]
        head = sql_guard._leading_words(last)
        if head[0] not in ("select", "with"):
            raise RehearsalValidationError(
                f"探针 {probe.name} 的最后一条语句必须是 SELECT/WITH 查询"
            )
        try:
            sql_guard.static_check(last, allow_query=True)
        except ValueError as exc:
            raise RehearsalValidationError(
                f"探针 {probe.name} 查询语句被拒绝: {exc}"
            ) from exc


# ---------------------------------------------------------------- 探针执行

@dataclass
class _ProbeOutcome:
    result: ProbeResult
    passed: bool


def _run_probe(probe: ProbeSpec, snapshot_path: str, tmpdir: str) -> _ProbeOutcome:
    probe_db = os.path.join(tmpdir, f"probe_{uuid.uuid4().hex}.db")
    _backup(snapshot_path, probe_db)
    conn = _open(probe_db)
    try:
        stmts = sql_guard.split_statements(";".join(probe.statements))
        for s in stmts[:-1]:
            conn.execute(s)
        cur = conn.execute(stmts[-1])
        cols = [d[0] for d in cur.description] if cur.description else []
        actual = [dict(zip(cols, row)) for row in cur.fetchall()]
    except sqlite3.Error as exc:
        return _ProbeOutcome(
            ProbeResult(
                probe=probe.name,
                version=probe.version,
                passed=False,
                expected_rows=probe.expected_rows,
                actual_rows=[],
                detail=f"SQLite 执行出错: {exc}",
            ),
            False,
        )
    finally:
        conn.close()
        os.unlink(probe_db)
    ok = _rows_equal(probe.expected_rows, actual)
    if ok:
        detail = "匹配"
    else:
        detail = (f"实际结果与 expected_rows 不一致"
                  f"（期望 {len(probe.expected_rows)} 行，实际 {len(actual)} 行）")
    return _ProbeOutcome(
        ProbeResult(
            probe=probe.name,
            version=probe.version,
            passed=ok,
            expected_rows=probe.expected_rows,
            actual_rows=actual,
            detail=detail,
        ),
        ok,
    )


def _checkpoint(
    label: str,
    online: set[str],
    work_db: str,
    probes: list[ProbeSpec],
    tmpdir: str,
) -> CheckpointReport:
    active = [p for p in probes if p.version in online]
    results: list[ProbeResult] = []
    passed = True
    for probe in active:  # 每条探针各自从同一份快照试跑，互不污染
        outcome = _run_probe(probe, work_db, tmpdir)
        results.append(outcome.result)
        passed = passed and outcome.passed
    return CheckpointReport(
        checkpoint=label,
        online_versions=sorted(online),  # type: ignore[arg-type]
        passed=passed,
        probe_results=results,
    )


# ---------------------------------------------------------------- 候选顺序

def _all_orders(n_mig: int) -> list[list[str]]:
    mig = [f"migrate:{i}" for i in range(1, n_mig + 1)]
    switches = [ACT_ACTIVATE, ACT_DEACTIVATE]
    orders: list[list[str]] = []
    for perm in itertools.permutations(mig + switches):
        # 迁移相对顺序
        pos = {a: i for i, a in enumerate(perm)}
        if any(pos[f"migrate:{i}"] > pos[f"migrate:{i + 1}"]
               for i in range(1, n_mig)):
            continue
        # activate 必须在 deactivate 之前
        if pos[ACT_ACTIVATE] > pos[ACT_DEACTIVATE]:
            continue
        orders.append(list(perm))
    return orders


@dataclass
class _Eval:
    report: CandidateReport
    feasible: bool


def _evaluate(order: list[str], req: RehearseRequest, base_path: str,
              workdir: str) -> _Eval:
    work_db = os.path.join(workdir, "work.db")
    shutil.copyfile(base_path, work_db)
    online: set[str] = {"old"}
    applied = 0
    checkpoints: list[CheckpointReport] = []

    initial = _checkpoint("initial", online, work_db, req.probes, workdir)
    checkpoints.append(initial)
    if not initial.passed:
        detail = "; ".join(
            f"{r.probe}({r.version}) {r.detail}"
            for r in initial.probe_results if not r.passed
        )
        return _Eval(_blocked(order, checkpoints, "initial",
                              f"初始检查点探针未通过（仅旧版在线）: {detail}"), False)

    conn = _open(work_db)
    try:
        for step_no, action in enumerate(order, start=1):
            if action.startswith("migrate:"):
                idx = int(action.split(":", 1)[1])
                stmt = sql_guard.split_statements(req.migrations[idx - 1])[0]
                try:
                    conn.execute(stmt)
                    conn.commit()  # 迁移写入沿途保留
                except sqlite3.Error as exc:
                    conn.rollback()
                    return _Eval(_blocked(
                        order, checkpoints, f"step{step_no}:{action}",
                        f"迁移 #{idx} 在当前库状态执行失败: {exc}"), False)
                applied = idx
                label = f"step{step_no}:{action}"
            else:
                if action == ACT_ACTIVATE:
                    online = {"old", "new"}
                    label = f"step{step_no}:{action}（开始双跑）"
                else:
                    online = {"new"}
                    label = f"step{step_no}:{action}（旧版下线）"
                conn.commit()
            cp = _checkpoint(label, online, work_db, req.probes, workdir)
            checkpoints.append(cp)
            if not cp.passed:
                return _Eval(_blocked(
                    order, checkpoints, label,
                    "在线版本探针未通过: "
                    + "; ".join(
                        f"{r.probe}({r.version}) {r.detail}"
                        for r in cp.probe_results if not r.passed
                    )), False)
    finally:
        conn.close()
        os.unlink(work_db)

    if applied != len(req.migrations):
        return _Eval(_blocked(order, checkpoints, "end",
                              "并非全部迁移都被执行"), False)
    return _Eval(CandidateReport(
        feasible=True, order=order, checkpoints=checkpoints), True)


def _blocked(order, checkpoints, blocked_at, reason) -> CandidateReport:
    return CandidateReport(
        feasible=False,
        order=order,
        checkpoints=checkpoints,
        blocked_at=blocked_at,
        block_reason=reason,
    )


# ---------------------------------------------------------------- 入口

def run_rehearsal(req: RehearseRequest) -> RehearseResponse:
    tmp_root = tempfile.mkdtemp(prefix="rehearse_")
    try:
        base_path = build_initial_db(req.init_sql, tmp_root)
        validate_migrations(req.migrations, base_path)
        validate_probes(req.probes)

        orders = _all_orders(len(req.migrations))
        winners: list[CandidateReport] = []
        blockers: list[CandidateReport] = []
        for idx, order in enumerate(orders):
            cdir = os.path.join(tmp_root, f"cand_{idx}")
            os.makedirs(cdir, exist_ok=True)
            ev = _evaluate(order, req, base_path, cdir)
            (winners if ev.feasible else blockers).append(ev.report)

        winner = winners[0] if winners else None
        note = (
            "全部候选顺序都从同一初始库重播；探针在检查点快照副本上试跑，"
            "只有迁移写入会保留。"
        )
        if not winners:
            note = "不存在可上线顺序：所有候选均在首个失败检查点阻塞，详见 blockers。"
        return RehearseResponse(
            feasible=winner is not None,
            selected_order=winner.order if winner else None,
            candidates_evaluated=len(orders),
            accepted_candidates=len(winners),
            winner=winner,
            blockers=blockers,
            note=note,
        )
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
