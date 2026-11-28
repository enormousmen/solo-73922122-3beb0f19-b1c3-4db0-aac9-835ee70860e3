# -*- coding: utf-8 -*-
"""回退 API 关键场景测试。"""
import base64
import json
import pathlib
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient

from app.main import app
from app.rollback import RollbackValidationError, run_rollback
from app.schemas import RollbackRequest

EX_DIR = pathlib.Path(__file__).resolve().parent.parent / "examples"


def _load(name: str) -> dict:
    return json.loads((EX_DIR / name).read_text(encoding="utf-8"))


def _run(payload: dict):
    with tempfile.TemporaryDirectory() as d:
        return run_rollback(RollbackRequest(**payload), d)


def _write_db(resp) -> sqlite3.Connection:
    """把响应里的回退库落盘并打开，验证旧版 SQL 可直接查询。"""
    tmp = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
    tmp.write(base64.b64decode(resp.db_base64))
    tmp.close()
    return sqlite3.connect(tmp.name)


class RollbackExampleTest(unittest.TestCase):
    def setUp(self):
        self.resp = _run(_load("rollback_waybill.json"))

    def test_ok_and_file_present(self):
        self.assertTrue(self.resp.ok, self.resp.error)
        self.assertIsNotNone(self.resp.db_base64)
        self.assertGreater(self.resp.db_bytes, 0)
        self.assertEqual(self.resp.db_filename, "waybills_rollback.sqlite")
        self.assertEqual(self.resp.unmapped_statuses, [])

    def test_committed_vs_rolled_back(self):
        self.assertEqual(self.resp.committed_transactions, 4)
        self.assertEqual(self.resp.rolled_back_transactions, 1)
        by_id = {r.tx_id: r for r in self.resp.transaction_results}
        self.assertFalse(by_id["tx-002-create-rolled-back"].committed)
        self.assertTrue(by_id["tx-001-create"].committed)

    def test_rollback_db_is_old_version_queryable(self):
        conn = _write_db(self.resp)
        try:
            rows = conn.execute(
                "SELECT wb_no, status, note FROM waybills ORDER BY wb_no"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(rows, [
            # 存续旧单保留原备注；改状态后还原为 SIGNED
            ("WB20261128001", "SIGNED", "客户要求自提"),
            ("WB20261128002", "SIGNED", "已签收"),
            # 撤单后重开同号：备注为空，不是旧备注也不是重开时传的备注
            ("WB20261128003", "CREATED", None),
            ("WB20261128004", "CREATED", "电话确认周六送达"),
        ])

    def test_rolled_back_create_absent(self):
        wb_nos = {row["wb_no"] for row in self.resp.waybills}
        self.assertNotIn("WB20261128005", wb_nos)

    def test_status_mapping_covers_10_90(self):
        self.assertEqual(self.resp.status_mapping, {"10": "CREATED", "90": "SIGNED"})
        self.assertEqual(
            {row["wb_no"]: row["status"] for row in self.resp.waybills},
            {
                "WB20261128001": "SIGNED",
                "WB20261128002": "SIGNED",
                "WB20261128003": "CREATED",
                "WB20261128004": "CREATED",
            },
        )
        self.assertNotIn("status_code", self.resp.waybills[0])

    def test_rollback_db_has_unique_wb_no(self):
        conn = _write_db(self.resp)
        try:
            conn.execute(
                "INSERT INTO waybills (wb_no, status, note, created_at) "
                "VALUES ('WB20261128001', 'CREATED', NULL, 'x')"
            )
        except sqlite3.IntegrityError:
            ok = True
        else:
            ok = False
        finally:
            conn.close()
        self.assertTrue(ok, "回退库必须保持单号唯一")


class UnmappedStatusTest(unittest.TestCase):
    def test_no_file_and_all_pairs_listed(self):
        resp = _run(_load("rollback_blocked.json"))
        self.assertFalse(resp.ok)
        self.assertIsNone(resp.db_base64)
        pairs = [(u.wb_no, u.status_code) for u in resp.unmapped_statuses]
        self.assertEqual(pairs, [("WB20261128002", 20)])
        self.assertIn("WB20261128002", resp.note)
        self.assertIn("20", resp.note)

    def test_multiple_unmapped_pairs(self):
        init = (
            "CREATE TABLE waybills (id INTEGER PRIMARY KEY, wb_no TEXT NOT NULL,"
            " status TEXT NOT NULL, note TEXT, created_at TEXT NOT NULL);"
        )
        resp = _run({
            "init_sql": init,
            "transactions": [
                {"tx_id": "a", "kind": "create", "wb_no": "X1",
                 "status_code": 20, "commit": True},
                {"tx_id": "b", "kind": "create", "wb_no": "X2",
                 "status_code": 77, "commit": True},
                {"tx_id": "c", "kind": "create", "wb_no": "X3",
                 "status_code": 99, "commit": False},
            ],
        })
        self.assertFalse(resp.ok)
        self.assertEqual(
            sorted((u.wb_no, u.status_code) for u in resp.unmapped_statuses),
            [("X1", 20), ("X2", 77)],
        )


class TransactionSemanticsTest(unittest.TestCase):
    INIT = (
        "CREATE TABLE waybills (id INTEGER PRIMARY KEY, wb_no TEXT NOT NULL"
        " UNIQUE, status TEXT NOT NULL, note TEXT, created_at TEXT NOT NULL);"
        " INSERT INTO waybills (wb_no, status, note, created_at) VALUES"
        " ('A', 'CREATED', 'oldA', 't1'), ('B', 'SIGNED', 'oldB', 't2');"
    )

    def test_rolled_back_update_leaves_no_change(self):
        resp = _run({"init_sql": self.INIT, "transactions": [
            {"tx_id": "u1", "kind": "update_status", "wb_no": "A",
             "status_code": 20, "commit": False},
        ]})
        self.assertTrue(resp.ok)
        self.assertEqual(
            {r["wb_no"]: r["status"] for r in resp.waybills},
            {"A": "CREATED", "B": "SIGNED"},
        )

    def test_committed_unknown_update_blocks_file(self):
        resp = _run({"init_sql": self.INIT, "transactions": [
            {"tx_id": "u1", "kind": "update_status", "wb_no": "A",
             "status_code": 20, "commit": True},
        ]})
        self.assertFalse(resp.ok)
        self.assertIsNone(resp.db_base64)
        self.assertEqual(resp.unmapped_statuses[0].wb_no, "A")

    def test_create_existing_wb_no_fails(self):
        with self.assertRaises(RollbackValidationError):
            _run({"init_sql": self.INIT, "transactions": [
                {"tx_id": "c1", "kind": "create", "wb_no": "A",
                 "status_code": 10, "commit": True},
            ]})

    def test_cancel_missing_wb_no_fails(self):
        with self.assertRaises(RollbackValidationError):
            _run({"init_sql": self.INIT, "transactions": [
                {"tx_id": "x1", "kind": "cancel", "wb_no": "NOPE",
                 "commit": True},
            ]})

    def test_rollback_flag_overrides_commit(self):
        resp = _run({"init_sql": self.INIT, "transactions": [
            {"tx_id": "c1", "kind": "create", "wb_no": "C",
             "status_code": 10, "commit": True, "rollback": True},
        ]})
        self.assertTrue(resp.ok)
        self.assertEqual(resp.committed_transactions, 0)
        self.assertEqual(resp.rolled_back_transactions, 1)
        self.assertNotIn("C", {r["wb_no"] for r in resp.waybills})

    def test_raw_sql_transaction_committed_and_rolled_back(self):
        resp = _run({"init_sql": self.INIT, "transactions": [
            {"tx_id": "s1", "commit": True,
             "sql": "INSERT INTO waybills (wb_no, status_code, note, created_at)"
                    " VALUES ('C', 90, 'c', 't3')"},
            {"tx_id": "s2", "commit": False,
             "sql": "UPDATE waybills SET status_code = 10 WHERE wb_no = 'B'"},
        ]})
        self.assertTrue(resp.ok)
        self.assertEqual(
            {r["wb_no"]: r["status"] for r in resp.waybills},
            {"A": "CREATED", "B": "SIGNED", "C": "SIGNED"},
        )

    def test_note_added_when_init_lacks_it(self):
        resp = _run({
            "init_sql": (
                "CREATE TABLE waybills (id INTEGER PRIMARY KEY, wb_no TEXT"
                " NOT NULL UNIQUE, status TEXT NOT NULL, created_at TEXT"
                " NOT NULL); INSERT INTO waybills (wb_no, status, created_at)"
                " VALUES ('A', 'CREATED', 't1');"
            ),
            "transactions": [],
        })
        self.assertTrue(resp.ok)
        self.assertIsNone(resp.waybills[0]["note"])

    def test_init_must_have_waybills(self):
        with self.assertRaises(RollbackValidationError):
            _run({"init_sql": "CREATE TABLE other (x INTEGER);",
                  "transactions": []})

    def test_init_wb_no_must_be_unique(self):
        with self.assertRaises(RollbackValidationError):
            _run({
                "init_sql": (
                    "CREATE TABLE waybills (id INTEGER PRIMARY KEY, wb_no TEXT,"
                    " status TEXT, note TEXT); INSERT INTO waybills (wb_no,"
                    " status) VALUES ('A', 'CREATED'), ('A', 'SIGNED');"
                ),
                "transactions": [],
            })

    def test_reopen_after_raw_delete_clears_note(self):
        resp = _run({"init_sql": self.INIT, "transactions": [
            {"tx_id": "d1", "commit": True,
             "sql": "DELETE FROM waybills WHERE wb_no = 'A'"},
            {"tx_id": "c1", "kind": "create", "wb_no": "A",
             "status_code": 10, "note": "不应带回", "commit": True},
        ]})
        self.assertTrue(resp.ok)
        rows = {r["wb_no"]: r for r in resp.waybills}
        self.assertEqual(rows["A"]["note"], None)
        self.assertEqual(rows["B"]["note"], "oldB")

    def test_unsafe_raw_sql_rejected(self):
        with self.assertRaises(RollbackValidationError):
            _run({"init_sql": self.INIT, "transactions": [
                {"tx_id": "s1", "commit": True,
                 "sql": "PRAGMA journal_mode=WAL"},
            ]})


class RollbackApiTest(unittest.TestCase):
    client = TestClient(app)

    def test_json_endpoint(self):
        r = self.client.post("/api/v1/rollback",
                             json=_load("rollback_waybill.json"))
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["db_base64"])
        self.assertEqual(len(body["waybills"]), 4)

    def test_download_endpoint_returns_sqlite_file(self):
        r = self.client.post(
            "/api/v1/rollback?download=true",
            json=_load("rollback_waybill.json"),
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("sqlite", r.headers["content-type"])
        self.assertIn("attachment", r.headers["content-disposition"])
        data = r.content
        self.assertTrue(data.startswith(b"SQLite format 3\x00"))
        tmp = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
        tmp.write(data)
        tmp.close()
        conn = sqlite3.connect(tmp.name)
        try:
            rows = conn.execute(
                "SELECT wb_no, status FROM waybills ORDER BY wb_no"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(rows[0], ("WB20261128001", "SIGNED"))

    def test_unmapped_returns_json_even_with_download(self):
        r = self.client.post(
            "/api/v1/rollback?download=true",
            json=_load("rollback_blocked.json"),
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertFalse(body["ok"])
        self.assertIsNone(body["db_base64"])
        self.assertEqual(body["unmapped_statuses"][0]["wb_no"], "WB20261128002")

    def test_validation_error_returns_400(self):
        payload = _load("rollback_waybill.json")
        payload["init_sql"] = "CREATE TABLE other (x INTEGER);"
        r = self.client.post("/api/v1/rollback", json=payload)
        self.assertEqual(r.status_code, 400)
        self.assertIn("waybills", r.json()["error"])


if __name__ == "__main__":
    unittest.main()
