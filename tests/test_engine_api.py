# -*- coding: utf-8 -*-
"""演练引擎关键场景测试。"""
import json
import pathlib
import unittest

from fastapi.testclient import TestClient

from app.engine import (
    RehearsalValidationError,
    _all_orders,
    run_rehearsal,
)
from app.main import app
from app.schemas import ProbeSpec, RehearseRequest

EX_DIR = pathlib.Path(__file__).resolve().parent.parent / "examples"


def _load(name: str) -> dict:
    return json.loads((EX_DIR / name).read_text(encoding="utf-8"))


def _req(payload: dict) -> RehearseRequest:
    return RehearseRequest(**payload)


class OrderEnumerationTest(unittest.TestCase):
    def test_constraints(self):
        orders = _all_orders(2)
        # 4 个动作 24 种全排列：迁移保序除以 2!，activate 先于 deactivate 再除以 2
        self.assertEqual(len(orders), 6)
        for o in orders:
            self.assertLess(o.index("migrate:1"), o.index("migrate:2"))
            self.assertLess(o.index("activate:new"), o.index("deactivate:old"))
        # 5 条迁移: 7!/(2*5!) = 21
        self.assertEqual(len(_all_orders(5)), 21)


class FeasibleScenarioTest(unittest.TestCase):
    def setUp(self):
        self.report = run_rehearsal(_req(_load("feasible_waybill_cutover.json")))

    def test_finds_order(self):
        self.assertTrue(self.report.feasible)
        order = self.report.selected_order
        self.assertIn("migrate:1", order)
        self.assertLess(order.index("activate:new"),
                        order.index("deactivate:old"))
        # 旧版下线必须在删除 status 列之前
        self.assertLess(order.index("deactivate:old"),
                        order.index("migrate:4"))
        # 双跑开始必须在回填 status_code 之后（否则新探针结果不符）
        self.assertLess(order.index("migrate:2"),
                        order.index("activate:new"))

    def test_every_checkpoint_runs_online_probes(self):
        winner = self.report.winner
        for cp in winner.checkpoints:
            self.assertTrue(cp.passed, msg=cp.checkpoint)
            for r in cp.probe_results:
                self.assertTrue(r.passed, msg=f"{cp.checkpoint}/{r.probe}")
        # 初始只有 old；双跑点 old+new；末态只有 new
        self.assertEqual(winner.checkpoints[0].online_versions, ["old"])
        labels = [cp.checkpoint for cp in winner.checkpoints]
        dual = next(cp for cp in winner.checkpoints
                    if cp.online_versions == ["new", "old"])
        self.assertEqual(len(dual.probe_results), 4)
        final = winner.checkpoints[-1]
        self.assertEqual(final.online_versions, ["new"])
        self.assertIn("step", labels[-1])

    def test_probe_write_isolation(self):
        # 只读探针永远看到 2 行；若写探针的数据泄漏，会变成 3 行
        winner = self.report.winner
        for cp in winner.checkpoints:
            for r in cp.probe_results:
                if r.probe == "new_readonly_same_snapshot":
                    self.assertEqual(r.actual_rows, [{"cnt": 2}])

    def test_naive_all_migrations_first_is_blocked(self):
        # "先跑完所有迁移再切流" 是被阻塞的候选之一
        naive = ["migrate:1", "migrate:2", "migrate:3", "migrate:4",
                 "activate:new", "deactivate:old"]
        hit = next(b for b in self.report.blockers if b.order == naive)
        self.assertIn("migrate:4", hit.blocked_at)
        self.assertIn("old_list_waybills", hit.block_reason)


class InfeasibleScenarioTest(unittest.TestCase):
    def test_all_candidates_blocked_with_reasons(self):
        report = run_rehearsal(_req(_load("infeasible_blocked.json")))
        self.assertFalse(report.feasible)
        self.assertIsNone(report.selected_order)
        self.assertEqual(report.accepted_candidates, 0)
        self.assertEqual(len(report.blockers), report.candidates_evaluated)
        for b in report.blockers:
            self.assertIsNotNone(b.blocked_at)
            self.assertTrue(b.block_reason)
        # 根因：新探针期望 10/90，但没有任何迁移回填 status_code
        reasons = " ".join(b.block_reason for b in report.blockers)
        self.assertIn("new_needs_populated_status_code", reasons)


class InitialCheckpointFailureTest(unittest.TestCase):
    def test_old_probe_wrong_at_initial_blocks_all(self):
        payload = _load("feasible_waybill_cutover.json")
        payload["probes"][0]["expected_rows"][0]["status"] = "WRONG"
        report = run_rehearsal(_req(payload))
        self.assertFalse(report.feasible)
        for b in report.blockers:
            self.assertEqual(b.blocked_at, "initial")
            self.assertIn("old_list_waybills", b.block_reason)


class ExpectationMismatchTest(unittest.TestCase):
    def test_new_probe_wrong_expectation_blocks_at_dual_run(self):
        # 旧探针全部正确，只把新版探针预期改错：所有候选都应阻塞在双跑点
        payload = _load("feasible_waybill_cutover.json")
        payload["probes"][1]["expected_rows"][0]["status_code"] = 999
        report = run_rehearsal(_req(payload))
        self.assertFalse(report.feasible)
        # 至少有候选活到双跑点并被新探针拦下；没有任何候选能通过
        dual_blocks = [b for b in report.blockers
                       if "activate:new" in b.blocked_at]
        self.assertTrue(dual_blocks)
        for b in dual_blocks:
            self.assertIn("new_list_waybills", b.block_reason)


class ValidationTest(unittest.TestCase):
    def test_more_than_five_migrations_rejected(self):
        payload = _load("feasible_waybill_cutover.json")
        payload["migrations"] = ["SELECT 1"] * 6
        with self.assertRaises(Exception):  # pydantic 422 或引擎 400 均可
            RehearseRequest(**payload)

    def test_multi_statement_migration_rejected(self):
        payload = _load("feasible_waybill_cutover.json")
        payload["migrations"][0] = "SELECT 1; SELECT 2"
        with self.assertRaises(RehearsalValidationError):
            run_rehearsal(_req(payload))

    def test_pragma_rejected(self):
        payload = _load("feasible_waybill_cutover.json")
        payload["migrations"][0] = "PRAGMA journal_mode=WAL"
        with self.assertRaises(RehearsalValidationError):
            run_rehearsal(_req(payload))

    def test_pragma_in_init_rejected(self):
        payload = _load("feasible_waybill_cutover.json")
        payload["init_sql"] = "PRAGMA foreign_keys=ON; " + payload["init_sql"]
        with self.assertRaises(RehearsalValidationError):
            run_rehearsal(_req(payload))

    def test_non_select_tail_probe_rejected(self):
        payload = _load("feasible_waybill_cutover.json")
        payload["probes"][0]["statements"] = ["INSERT INTO t VALUES (1)"]
        with self.assertRaises(RehearsalValidationError):
            run_rehearsal(_req(payload))

    def test_broken_migration_rejected_with_index(self):
        payload = _load("feasible_waybill_cutover.json")
        payload["migrations"][1] = "UPDATE no_such_table SET x = 1"
        with self.assertRaises(RehearsalValidationError) as ctx:
            run_rehearsal(_req(payload))
        self.assertIn("迁移 #2", str(ctx.exception))


class ApiTest(unittest.TestCase):
    client = TestClient(app)

    def test_healthz(self):
        r = self.client.get("/healthz")
        self.assertEqual(r.status_code, 200)

    def test_rehearse_endpoint_feasible(self):
        r = self.client.post("/api/v1/rehearse",
                             json=_load("feasible_waybill_cutover.json"))
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["feasible"])
        self.assertEqual(len(body["selected_order"]), 6)

    def test_rehearse_endpoint_infeasible(self):
        r = self.client.post("/api/v1/rehearse",
                             json=_load("infeasible_blocked.json"))
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["feasible"])

    def test_validation_error_returns_400(self):
        payload = _load("feasible_waybill_cutover.json")
        payload["migrations"][0] = "PRAGMA foreign_keys=ON"
        r = self.client.post("/api/v1/rehearse", json=payload)
        self.assertEqual(r.status_code, 400)
        self.assertIn("PRAGMA", r.json()["error"])

    def test_schema_422(self):
        r = self.client.post("/api/v1/rehearse", json={"title": "x"})
        self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main()
