# -*- coding: utf-8 -*-
"""
SQL 准入守卫。

规则（对应需求"只收 SQLite 事务内可回滚的表结构和数据语句"）：

1. 静态准入
   - 按引号/注释感知的方式拆分语句，一个条目只允许一条语句（末尾分号不算）；
   - 只接受白名单动词：CREATE/ALTER/DROP TABLE、CREATE UNIQUE INDEX、
     INSERT/UPDATE/DELETE，探针额外允许 SELECT/WITH；
   - 禁止 PRAGMA、ATTACH、DETACH、事务控制(BEGIN/COMMIT/...)、
     触发器/视图/虚拟表等。
2. 动态验证
   - 在沙箱库上 SAVEPOINT 内实跑该语句，ROLLBACK 后对比库指纹，
     确认它没有隐式提交、确实可在事务内回滚；
   - 语句本身执行报错也在这里暴露（如表已存在、列不存在）。
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

# 建表/数据允许的动词前缀（小写，与归一化后的语句比对）
_WRITE_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("create", "table"),
    ("create", "unique", "index"),
    ("alter", "table"),
    ("drop", "table"),
    ("insert",),
    ("update",),
    ("delete",),
)
# 探针额外允许只读查询
_PROBE_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("select",),
    ("with",),
)

# 任意位置出现即拒绝（整词匹配，小写化后判断）
_FORBIDDEN_WORDS = (
    "pragma", "attach", "detach", "begin", "commit", "rollback", "savepoint",
    "release", "trigger", "view", "virtual",
)


def split_statements(sql: str) -> list[str]:
    """引号/注释感知地拆分 SQL 语句，返回去除空白后的非空语句列表。"""
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql)
    quote: str | None = None  # ' " `
    while i < n:
        c = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if quote is not None:
            buf.append(c)
            if c == quote:
                # SQLite 引号内双写为转义
                if nxt == quote:
                    buf.append(nxt)
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if c in ("'", '"', "`"):
            quote = c
            buf.append(c)
            i += 1
            continue
        if c == "-" and nxt == "-":  # 行注释，跳到行尾
            while i < n and sql[i] != "\n":
                i += 1
            continue
        if c == "/" and nxt == "*":  # 块注释，跳到 */
            i += 2
            while i < n and not (sql[i] == "*" and i + 1 < n and sql[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if c == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def _leading_words(stmt: str) -> list[str]:
    return re.findall(r"[A-Za-z_]+", stmt.lower())[:3]


def static_check(stmt: str, *, allow_query: bool) -> None:
    """静态白名单校验，不通过抛 ValueError。"""
    words = re.findall(r"[A-Za-z_]+", stmt.lower())
    if not words:
        raise ValueError("空语句")
    for bad in _FORBIDDEN_WORDS:
        if bad in words:
            raise ValueError(f"语句包含被禁止的关键字: {bad.upper()}")
    head = tuple(words[:3])
    prefixes = _WRITE_PREFIXES + (_PROBE_PREFIXES if allow_query else ())
    if not any(head[: len(p)] == p and len(head) >= len(p) for p in prefixes):
        allowed = "、".join(" ".join(p).upper() for p in prefixes)
        raise ValueError(f"不在白名单内的语句（允许: {allowed}）")
    # CREATE TABLE 不允许 IF NOT EXISTS 之外的 IF；直接禁掉 IF 更稳妥
    if "if" in words:
        raise ValueError("不允许 IF 存在性判断（IF EXISTS / IF NOT EXISTS）")


@dataclass
class RollbackCheckResult:
    fingerprint_before: str
    fingerprint_after_rollback: str


def fingerprint(conn: sqlite3.Connection) -> str:
    """库结构+行数指纹，用于回滚前后比对。"""
    objs = conn.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    parts = [f"{t}|{n}|{s}" for t, n, s in objs]
    for _, name, _ in objs:
        try:
            cnt = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
        except sqlite3.Error:
            cnt = "ERR"
        parts.append(f"cnt:{name}={cnt}")
    return "\n".join(parts)


def verify_rollback(conn: sqlite3.Connection, stmt: str) -> RollbackCheckResult:
    """
    在传入连接的 SAVEPOINT 事务内执行语句并回滚，验证可回滚性。
    执行失败或回滚后指纹变化都会抛 ValueError。
    """
    before = fingerprint(conn)
    conn.execute("SAVEPOINT rb_guard")
    try:
        conn.execute(stmt)
    except sqlite3.Error as exc:
        conn.execute("ROLLBACK TO SAVEPOINT rb_guard")
        conn.execute("RELEASE SAVEPOINT rb_guard")
        raise ValueError(f"SQLite 执行失败: {exc}") from exc
    conn.execute("ROLLBACK TO SAVEPOINT rb_guard")
    conn.execute("RELEASE SAVEPOINT rb_guard")
    after = fingerprint(conn)
    if after != before:
        raise ValueError("语句在事务回滚后仍留下变更（隐式提交/不可回滚），拒绝准入")
    return RollbackCheckResult(before, after)


def admit(stmt: str, *, allow_query: bool, verify_conn: sqlite3.Connection) -> None:
    """完整准入：静态白名单 + 动态回滚验证。"""
    static_check(stmt, allow_query=allow_query)
    if not allow_query or _leading_words(stmt)[0] not in ("select", "with"):
        verify_rollback(verify_conn, stmt)
