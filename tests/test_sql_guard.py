# -*- coding: utf-8 -*-
"""sql_guard 单元测试。"""
import sqlite3
import tempfile
import unittest

from app import sql_guard


class SplitStatementsTest(unittest.TestCase):
    def test_splits_and_strips(self):
        sql = "CREATE TABLE t(a INT); INSERT INTO t VALUES (1);  -- tail\n"
        self.assertEqual(
            sql_guard.split_statements(sql),
            ["CREATE TABLE t(a INT)", "INSERT INTO t VALUES (1)"],
        )

    def test_semicolon_inside_string(self):
        self.assertEqual(
            sql_guard.split_statements("INSERT INTO t VALUES ('a;b');"),
            ["INSERT INTO t VALUES ('a;b')"],
        )

    def test_comments_are_ignored(self):
        sql = "INSERT INTO t VALUES (1); -- ;comment\n/* x;y */ INSERT INTO t VALUES (2);"
        self.assertEqual(
            sql_guard.split_statements(sql),
            ["INSERT INTO t VALUES (1)", "INSERT INTO t VALUES (2)"],
        )

    def test_doubled_quote_escape(self):
        self.assertEqual(
            sql_guard.split_statements("INSERT INTO t VALUES ('it''s ok');"),
            ["INSERT INTO t VALUES ('it''s ok')"],
        )


class StaticCheckTest(unittest.TestCase):
    def test_allowed(self):
        for s in (
            "CREATE TABLE t(a INTEGER PRIMARY KEY)",
            "CREATE UNIQUE INDEX ix ON t(a)",
            "ALTER TABLE t ADD COLUMN b TEXT",
            "DROP TABLE t",
            "INSERT INTO t(a) VALUES (1)",
            "UPDATE t SET a = 2",
            "DELETE FROM t",
        ):
            sql_guard.static_check(s, allow_query=False)

    def test_query_only_for_probes(self):
        sql_guard.static_check("SELECT 1", allow_query=True)
        with self.assertRaises(ValueError):
            sql_guard.static_check("SELECT 1", allow_query=False)
        sql_guard.static_check("WITH x AS (SELECT 1) SELECT * FROM x",
                               allow_query=True)

    def test_forbidden(self):
        for s in (
            "PRAGMA foreign_keys = ON",
            "ATTACH DATABASE 'x.db' AS x",
            "BEGIN TRANSACTION",
            "COMMIT",
            "CREATE TRIGGER tr AFTER INSERT ON t BEGIN SELECT 1; END",
            "CREATE VIEW v AS SELECT 1",
            "CREATE VIRTUAL TABLE f USING fts5(x)",
            "DROP TABLE IF EXISTS t",
        ):
            with self.assertRaises(ValueError, msg=s):
                sql_guard.static_check(s, allow_query=True)


class RollbackVerifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.conn = sqlite3.connect(self.tmp.name)
        self.conn.execute("CREATE TABLE t(a INTEGER PRIMARY KEY, b TEXT)")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_ddl_and_dml_rollback_clean(self):
        base = sql_guard.fingerprint(self.conn)
        for stmt in (
            "ALTER TABLE t ADD COLUMN c INT",
            "INSERT INTO t(b) VALUES ('x')",
            "UPDATE t SET b='y' WHERE 1=0",
            "DELETE FROM t",
            "CREATE TABLE u(id INT)",
            "CREATE UNIQUE INDEX ix_t_b ON t(b)",
        ):
            sql_guard.admit(stmt, allow_query=False, verify_conn=self.conn)
        self.assertEqual(base, sql_guard.fingerprint(self.conn))

    def test_execution_error_surfaces(self):
        with self.assertRaises(ValueError):
            sql_guard.admit("INSERT INTO missing VALUES (1)",
                            allow_query=False, verify_conn=self.conn)
        # 失败后仍可继续使用连接
        sql_guard.admit("INSERT INTO t(b) VALUES ('ok')",
                        allow_query=False, verify_conn=self.conn)


if __name__ == "__main__":
    unittest.main()
