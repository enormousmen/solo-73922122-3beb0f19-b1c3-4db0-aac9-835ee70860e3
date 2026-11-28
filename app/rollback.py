# -*- coding: utf-8 -*-
"""
回退（rollback）引擎。

场景：新版运单服务在停写前把开单 / 改状态 / 撤单写成若干事务，其中一部分
已提交、一部分被回滚。新版出故障要切回旧版时，必须用**停写时已提交的存量**
生成一份旧版库，不能丢掉上线后产生的业务变更。

实现要点
--------
1. 旧库：执行请求里的 ``init_sql``（沿用样例 waybills 表，含可空 note 列），
   并校验 wb_no 在库内唯一。
2. 新版工作库：把旧库存量搬到整数状态码的 waybills 表（CREATED→10、
   SIGNED→90），然后按请求顺序在 SQLite 上逐笔执行新版事务。
   - 每笔事务单独 BEGIN；``commit=true`` 提交，``false`` 回滚，回滚的事务
     不进入最终存量；
   - 事务既可以是结构化的（create / update_status / cancel），也可以是
     新版直接给出的 SQL（``sql`` / ``statements``）。
3. 回退库：以停写时工作库中的已提交行为准，把状态码 10/90 还原成
   CREATED/SIGNED，写回旧版 waybills 表结构。存续旧单的 note 原样保留；
   撤单会删行，之后重开同一单号是一行新记录，note 为空。
4. 若存量里仍有 10/90 之外的状态码，**不生成回退文件**，返回全部
   (wb_no, status_code)。
"""
from __future__ import annotations

import base64
import os
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from . import sql_guard
from .schemas import (
    RollbackRequest,
    RollbackResponse,
    RollbackTx,
    TransactionResult,
    UnmappedStatus,
)

STATUS_TO_CODE = {"CREATED": 10, "SIGNED": 90}
CODE_TO_STATUS = {10: "CREATED", 90: "SIGNED"}
MAPPED_CODES = frozenset(CODE_TO_STATUS)

_CREATE_KINDS = {
    "create", "create_waybill", "create_order", "createwaybill",
    "createorder", "open", "open_waybill", "new", "insert", "add",
    "开单", "新建", "创建", "新开",
}
_UPDATE_KINDS = {
    "update_status", "update_status_code", "update_waybill_status",
    "update_waybill", "update", "change_status", "change_status_code",
    "set_status", "status", "status_change", "statuschange",
    "改状态", "更新状态", "状态变更", "修改状态",
}
_CANCEL_KINDS = {
    "cancel", "cancel_waybill", "cancel_order", "cancelwaybill",
    "cancelorder", "delete", "remove", "revoke", "withdraw", "void",
    "撤单", "取消", "删除", "作废",
}


def _compact(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


_CREATE_KEYS = {_compact(k) for k in _CREATE_KINDS}
_UPDATE_KEYS = {_compact(k) for k in _UPDATE_KINDS}
_CANCEL_KEYS = {_compact(k) for k in _CANCEL_KINDS}


class RollbackValidationError(ValueError):
    """回退请求内容不合法（应映射为 HTTP 400）。"""


# ---------------------------------------------------------------- 工具

def _open(path: str, *, row_factory: bool = False) -> sqlite3.Connection:
    # isolation_level=None 让我们显式控制每笔事务的 BEGIN/COMMIT/ROLLBACK
    conn = sqlite3.connect(path, isolation_level=None)
    if row_factory:
        conn.row_factory = sqlite3.Row
    return conn


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _normalize_code(value: Any) -> int | None:
    """把新版状态码归一化为整数；无法识别返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.upper() in STATUS_TO_CODE:
            return STATUS_TO_CODE[text.upper()]
        try:
            return int(text)
        except ValueError:
            return None
    return None


def _old_status_code(value: Any) -> tuple[int | None, str | None]:
    """旧库状态 → (整数状态码, 无法识别的原始文本)。"""
    if value is None:
        return None, None
    if isinstance(value, bool):
        return None, str(value)
    if isinstance(value, int):
        return value, None
    text = str(value).strip()
    upper = text.upper()
    if upper in STATUS_TO_CODE:
        return STATUS_TO_CODE[upper], None
    try:
        return int(text), None
    except ValueError:
        return None, text


def _tx_sql_statements(tx: RollbackTx) -> list[str] | None:
    raw = tx.sql
    if raw is None:
        return None
    if isinstance(raw, str):
        chunks = [raw]
    else:
        chunks = list(raw)
    out: list[str] = []
    for chunk in chunks:
        if not isinstance(chunk, str):
            raise RollbackValidationError("事务 sql 必须是字符串或字符串数组")
        out.extend(sql_guard.split_statements(chunk))
    if not out:
        raise RollbackValidationError("事务 sql 为空")
    return out


def _tx_kind(tx: RollbackTx) -> str | None:
    if not tx.kind:
        return None
    key = _compact(str(tx.kind))
    if key in _CREATE_KEYS:
        return "create"
    if key in _UPDATE_KEYS:
        return "update_status"
    if key in _CANCEL_KEYS:
        return "cancel"
    return None


# ---------------------------------------------------------------- 旧库

@dataclass
class _OldTable:
    path: str
    columns: list[str]
    has_id: bool
    has_status: bool
    has_status_code: bool
    has_note: bool
    has_created_at: bool
    initial_codes: dict[str, int | None] = field(default_factory=dict)
    legacy_status: dict[str, str] = field(default_factory=dict)
    initial_wb_nos: set[str] = field(default_factory=set)


def _build_old_db(init_sql: str, workdir: str) -> _OldTable:
    path = os.path.join(workdir, "old_base.db")
    statements = sql_guard.split_statements(init_sql)
    if not statements:
        raise RollbackValidationError("init_sql 没有可执行语句")
    conn = _open(path)
    try:
        conn.execute("BEGIN")
        for stmt in statements:
            try:
                sql_guard.admit(stmt, allow_query=False, verify_conn=conn)
            except ValueError as exc:
                raise RollbackValidationError(
                    f"init_sql 语句被准入守卫拒绝: {exc}"
                ) from exc
            try:
                conn.execute(stmt)
            except sqlite3.Error as exc:
                raise RollbackValidationError(f"init_sql 执行失败: {exc}") from exc
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    conn = _open(path, row_factory=True)
    try:
        table = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND lower(name) = 'waybills'"
        ).fetchone()
        if table is None:
            raise RollbackValidationError("init_sql 必须创建 waybills 表")
        columns = [
            r["name"] for r in conn.execute("PRAGMA table_info(waybills)")
        ]
        if "wb_no" not in columns:
            raise RollbackValidationError("waybills 表缺少 wb_no 列")
        if "status" not in columns and "status_code" not in columns:
            raise RollbackValidationError(
                "waybills 表缺少 status（旧版）或 status_code（新版）列"
            )

        # 旧库要求带可空客服备注 note；缺失时补上，保证回退库可直接沿用旧版 SQL
        if "note" not in columns:
            try:
                conn.execute("ALTER TABLE waybills ADD COLUMN note TEXT")
            except sqlite3.Error as exc:
                raise RollbackValidationError(
                    f"无法为 waybills 添加 note 列: {exc}"
                ) from exc
            columns.append("note")

        # 库内单号唯一
        if not _has_unique_index_on(conn, "waybills", "wb_no"):
            try:
                conn.execute(
                    "CREATE UNIQUE INDEX ux_waybills_wb_no ON waybills(wb_no)"
                )
            except sqlite3.Error as exc:
                raise RollbackValidationError(
                    f"waybills.wb_no 必须唯一（建唯一索引失败: {exc}）"
                ) from exc

        has_status = "status" in columns
        has_status_code = "status_code" in columns
        if has_status:
            status_expr = "status"
        elif has_status_code:
            status_expr = "status_code"
        else:  # pragma: no cover - 上面已拒绝
            status_expr = "NULL"
        select_cols = ["wb_no", f"{status_expr} AS __status"]
        if "id" in columns:
            select_cols.insert(0, "id")
        if "created_at" in columns:
            select_cols.append("created_at")
        rows = conn.execute(
            "SELECT " + ", ".join(select_cols) + " FROM waybills"
        ).fetchall()
        initial_codes: dict[str, int | None] = {}
        legacy: dict[str, str] = {}
        for row in rows:
            wb_no = row["wb_no"]
            code, text = _old_status_code(row["__status"])
            initial_codes[wb_no] = code
            if code is None and text is not None:
                legacy[wb_no] = text
        initial_wb_nos = set(initial_codes)
        return _OldTable(
            path=path,
            columns=columns,
            has_id="id" in columns,
            has_status=has_status,
            has_status_code=has_status_code,
            has_note="note" in columns,
            has_created_at="created_at" in columns,
            initial_codes=initial_codes,
            legacy_status=legacy,
            initial_wb_nos=initial_wb_nos,
        )
    finally:
        conn.close()


def _has_unique_index_on(
    conn: sqlite3.Connection, table: str, column: str
) -> bool:
    for idx in conn.execute(f"PRAGMA index_list({_quote_ident(table)})"):
        # index_list: seq, name, unique, origin, partial
        if not idx[2]:
            continue
        cols = [
            r[2] for r in conn.execute(
                f"PRAGMA index_info({_quote_ident(idx[1])})"
            )
        ]
        if cols == [column]:
            return True
    return False


# ---------------------------------------------------------------- 工作库

def _build_work_db(old: _OldTable, workdir: str) -> str:
    """建立新版整数状态码工作库，并把旧库存量迁移进来。"""
    path = os.path.join(workdir, "new_work.db")
    conn = _open(path)
    try:
        conn.execute("BEGIN")
        conn.execute(
            "CREATE TABLE waybills ("
            "id INTEGER PRIMARY KEY, "
            "wb_no TEXT NOT NULL UNIQUE, "
            "status_code INTEGER, "
            "note TEXT, "
            "created_at TEXT)"
        )
        old_conn = _open(old.path, row_factory=True)
        try:
            select_cols = ["wb_no"]
            if old.has_id:
                select_cols.insert(0, "id")
            select_cols.append(
                "status" if old.has_status else "status_code AS status"
            )
            select_cols.append("note")
            if old.has_created_at:
                select_cols.append("created_at")
            rows = old_conn.execute(
                "SELECT " + ", ".join(select_cols) + " FROM waybills"
            ).fetchall()
        finally:
            old_conn.close()

        for row in rows:
            wb_no = row["wb_no"]
            code = old.initial_codes.get(wb_no)
            values: list[Any] = [wb_no, code, row["note"]]
            cols = ["wb_no", "status_code", "note"]
            if old.has_id:
                cols.insert(0, "id")
                values.insert(0, row["id"])
            if old.has_created_at:
                cols.append("created_at")
                values.append(row["created_at"])
            conn.execute(
                "INSERT INTO waybills (" + ", ".join(cols) + ") VALUES ("
                + ", ".join("?" for _ in values) + ")",
                values,
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    return path


# ---------------------------------------------------------------- 事务执行

def _require_wb_no(tx: RollbackTx, seq: int) -> str:
    if not tx.wb_no or not tx.wb_no.strip():
        raise RollbackValidationError(f"事务 #{seq}（{tx.tx_id}）缺少 wb_no")
    return tx.wb_no.strip()


def _require_code(tx: RollbackTx, seq: int, kind: str) -> int:
    if tx.status_code is None:
        raise RollbackValidationError(
            f"事务 #{seq}（{tx.tx_id}）的 {kind} 缺少 status_code"
        )
    code = _normalize_code(tx.status_code)
    if code is None:
        raise RollbackValidationError(
            f"事务 #{seq}（{tx.tx_id}）的 status_code 不是整数: "
            f"{tx.status_code!r}"
        )
    return code


def _apply_structured(
    conn: sqlite3.Connection,
    tx: RollbackTx,
    seq: int,
    old: _OldTable,
    canceled: set[str],
) -> str | None:
    """执行一笔结构化事务；返回本笔撤单的单号（若有）。"""
    kind = _tx_kind(tx)
    if kind is None:
        raise RollbackValidationError(
            f"事务 #{seq}（{tx.tx_id}）的 kind={tx.kind!r} 无法识别"
            "（支持 create / update_status / cancel）"
        )
    if kind == "create":
        wb_no = _require_wb_no(tx, seq)
        code = _require_code(tx, seq, kind)
        # 撤单即删行；之后重开同一单号是一行全新的运单，备注必须为空。
        # 同号能 INSERT 成功，说明旧行已被撤单（无论撤单来自结构化事务还是
        # 原始 SQL），因此存续旧单不会走到这里，其原 note 不会被清掉。
        reopened = wb_no in canceled or wb_no in old.initial_wb_nos
        note = None if reopened else tx.note
        created_at = tx.created_at or _now()
        cur = conn.execute(
            "INSERT INTO waybills (wb_no, status_code, note, created_at) "
            "VALUES (?, ?, ?, ?)",
            (wb_no, code, note, created_at),
        )
        if cur.rowcount != 1:  # pragma: no cover - SQLite 正常为 1
            raise sqlite3.IntegrityError("开单未写入任何行")
        return None
    if kind == "update_status":
        wb_no = _require_wb_no(tx, seq)
        code = _require_code(tx, seq, kind)
        cur = conn.execute(
            "UPDATE waybills SET status_code = ? WHERE wb_no = ?",
            (code, wb_no),
        )
        if cur.rowcount != 1:
            raise sqlite3.IntegrityError(f"改状态失败：单号 {wb_no} 不存在")
        return None
    # cancel
    wb_no = _require_wb_no(tx, seq)
    cur = conn.execute("DELETE FROM waybills WHERE wb_no = ?", (wb_no,))
    if cur.rowcount != 1:
        raise sqlite3.IntegrityError(f"撤单失败：单号 {wb_no} 不存在")
    return wb_no


def _apply_raw(conn: sqlite3.Connection, tx: RollbackTx, seq: int) -> None:
    stmts = _tx_sql_statements(tx)
    if not stmts:
        raise RollbackValidationError(f"事务 #{seq}（{tx.tx_id}）没有 SQL")
    for stmt in stmts:
        try:
            sql_guard.static_check(stmt, allow_query=True)
        except ValueError as exc:
            raise RollbackValidationError(
                f"事务 #{seq}（{tx.tx_id}）SQL 被准入守卫拒绝: {exc}"
            ) from exc
    params: Any = None
    if tx.params is not None:
        params = tx.params if isinstance(tx.params, dict) else tuple(tx.params)
    for stmt in stmts:
        if params is None:
            conn.execute(stmt)
        else:
            conn.execute(stmt, params)


def _run_transactions(
    work_path: str, transactions: Iterable[RollbackTx | str], old: _OldTable
) -> tuple[list[TransactionResult], int, int]:
    conn = _open(work_path)
    results: list[TransactionResult] = []
    committed = rolled_back = 0
    # 记录已提交"撤单"过的单号：撤单后重开同号，note 必须为空
    canceled: set[str] = set()
    try:
        for seq, raw_tx in enumerate(transactions, start=1):
            if isinstance(raw_tx, str):
                tx = RollbackTx(tx_id=f"tx-{seq}", sql=raw_tx)
            else:
                tx = raw_tx
            if not tx.tx_id:
                tx.tx_id = f"tx-{seq}"
            wants_commit = tx.commits()
            kind = _tx_kind(tx) or ("sql" if tx.sql is not None else "unknown")
            applied = False
            detail = ""
            cancel_of: str | None = None
            # 每笔事务一个独立事务：错误只影响该笔，已提交的前序事务保持不动
            conn.execute("BEGIN")
            try:
                if tx.sql is not None:
                    _apply_raw(conn, tx, seq)
                else:
                    cancel_of = _apply_structured(
                        conn, tx, seq, old, canceled
                    )
                applied = True
                if wants_commit:
                    conn.execute("COMMIT")
                    committed += 1
                    detail = "已提交"
                    if cancel_of is not None:
                        canceled.add(cancel_of)
                else:
                    conn.execute("ROLLBACK")
                    rolled_back += 1
                    detail = "已执行并回滚，不进入存量"
            except sqlite3.Error as exc:
                conn.execute("ROLLBACK")
                applied = False
                detail = f"执行失败: {exc}"
                if wants_commit:
                    raise RollbackValidationError(
                        f"事务 #{seq}（{tx.tx_id}）执行失败: {exc}"
                    ) from exc
                # 本该回滚的事务执行失败也没有副作用，记录后继续
            except RollbackValidationError:
                conn.execute("ROLLBACK")
                raise
            results.append(TransactionResult(
                seq=seq,
                tx_id=tx.tx_id,
                kind=kind,
                committed=applied and wants_commit,
                applied=applied,
                detail=detail,
            ))
    finally:
        conn.close()
    return results, committed, rolled_back


# ---------------------------------------------------------------- 生成回退库

def _read_work_rows(work_path: str) -> list[dict[str, Any]]:
    conn = _open(work_path, row_factory=True)
    try:
        rows = conn.execute(
            "SELECT id, wb_no, status_code, note, created_at "
            "FROM waybills ORDER BY wb_no"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _find_unmapped(
    rows: list[dict[str, Any]], old: _OldTable
) -> list[UnmappedStatus]:
    out: list[UnmappedStatus] = []
    for row in rows:
        code = row.get("status_code")
        if isinstance(code, int) and code in MAPPED_CODES:
            continue
        out.append(UnmappedStatus(
            wb_no=row["wb_no"],
            status_code=code if isinstance(code, int) else None,
            status=old.legacy_status.get(row["wb_no"]),
        ))
    return out


def _build_rollback_db(
    old: _OldTable, work_rows: list[dict[str, Any]], workdir: str
) -> str:
    path = os.path.join(workdir, "waybills_rollback.sqlite")
    shutil.copyfile(old.path, path)
    conn = _open(path)
    try:
        conn.execute("BEGIN")
        conn.execute("DELETE FROM waybills")
        cols = ["wb_no"]
        if old.has_status:
            cols.append("status")
        if old.has_status_code:
            cols.append("status_code")
        if old.has_note:
            cols.append("note")
        if old.has_created_at:
            cols.append("created_at")
        if old.has_id:
            cols.insert(0, "id")

        for row in work_rows:
            code = row["status_code"]
            values: list[Any] = [row["wb_no"]]
            if old.has_status:
                values.append(CODE_TO_STATUS[code])
            if old.has_status_code:
                values.append(code)
            if old.has_note:
                values.append(row.get("note"))
            if old.has_created_at:
                values.append(row.get("created_at"))
            if old.has_id:
                values.insert(0, row.get("id"))
            conn.execute(
                "INSERT INTO waybills (" + ", ".join(cols) + ") VALUES ("
                + ", ".join("?" for _ in values) + ")",
                values,
            )
        conn.execute("COMMIT")
    except sqlite3.Error as exc:
        conn.execute("ROLLBACK")
        raise RollbackValidationError(
            f"生成回退库失败（旧表结构约束不兼容）: {exc}"
        ) from exc
    finally:
        conn.close()

    # 自检：确认回退库能用旧版 SQL 直接查询
    check = _open(path, row_factory=True)
    try:
        check.execute("SELECT * FROM waybills LIMIT 1").fetchall()
    finally:
        check.close()
    return path


def _preview(path: str) -> list[dict[str, Any]]:
    conn = _open(path, row_factory=True)
    try:
        rows = conn.execute(
            "SELECT * FROM waybills ORDER BY wb_no"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------- 入口

def run_rollback(req: RollbackRequest, workdir: str) -> RollbackResponse:
    old = _build_old_db(req.init_sql, workdir)
    work_path = _build_work_db(old, workdir)
    results, committed, rolled_back = _run_transactions(
        work_path, req.transactions, old
    )
    work_rows = _read_work_rows(work_path)
    unmapped = _find_unmapped(work_rows, old)

    if unmapped:
        listing = ", ".join(
            f"{u.wb_no}:{u.status_code if u.status_code is not None else u.status}"
            for u in unmapped
        )
        return RollbackResponse(
            ok=False,
            waybills=[_work_preview(row) for row in work_rows],
            transaction_results=results,
            committed_transactions=committed,
            rolled_back_transactions=rolled_back,
            unmapped_statuses=unmapped,
            status_mapping={str(k): v for k, v in CODE_TO_STATUS.items()},
            note=(
                "存量中仍有 10/90 之外的状态码，本次不提供回退文件。"
                f"对应单号与状态码: {listing}"
            ),
            error="存在无法还原为旧版状态的状态码",
        )

    rollback_path = _build_rollback_db(old, work_rows, workdir)
    data = open(rollback_path, "rb").read()
    return RollbackResponse(
        ok=True,
        db_base64=base64.b64encode(data).decode("ascii"),
        db_filename="waybills_rollback.sqlite",
        db_bytes=len(data),
        waybills=_preview(rollback_path),
        transaction_results=results,
        committed_transactions=committed,
        rolled_back_transactions=rolled_back,
        status_mapping={str(k): v for k, v in CODE_TO_STATUS.items()},
        note=(
            "已用停写时的已提交存量生成回退库；状态码 10/90 已还原为 "
            "CREATED/SIGNED，存续旧单保留原 note，撤单后重开同号的 note 为空。"
        ),
    )


def _work_preview(row: dict[str, Any]) -> dict[str, Any]:
    code = row.get("status_code")
    return {
        "id": row.get("id"),
        "wb_no": row["wb_no"],
        "status_code": code,
        "status": CODE_TO_STATUS.get(code) if isinstance(code, int) else None,
        "note": row.get("note"),
        "created_at": row.get("created_at"),
    }
