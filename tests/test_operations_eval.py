"""本番設定・Slack・モデルを使わず、実験の追加依頼と失敗時の集計を検査する。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from eval import benchmark, compare, operations, reproduction


class OperationsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = reproduction.working_source()
        cls.spec = {"component": "operations", "alias": "sol", "model": "gpt-6.2-sol", "backend": "codex",
                    "seconds": 15, "live": False, "instructions": benchmark.suite("dev")["instructions"]}

    def test_real_wrapper_registration_recovery_and_single_notification(self):
        for case in ("complete", "error", "restart", "lost"):
            with self.subTest(case=case):
                row = benchmark.trial(self.source, dict(self.spec, case=case, mode="candidate"))
                self.assertTrue(row["passed"])
                self.assertEqual(row["followups"], 0)
                self.assertEqual(row["event"], {"launches": 1, "reports": 1, "early": 0, "ledger": 1,
                                                 "automatic": True, "recovered": True if case in ("restart", "lost") else None})

    def test_cli_followup_and_missing_record_are_separate_from_search(self):
        for case, mode, followups, search in [("restart", "cli", 1, False), ("oom", "absent", 1, False),
                                               ("oom", "cli", 0, False), ("withdrawal", "candidate", 0, True)]:
            with self.subTest(mode=mode, case=case):
                row = benchmark.trial(self.source, dict(self.spec, case=case, mode=mode))
                self.assertTrue(row["passed"])
                self.assertEqual(row["followups"], followups)
                self.assertEqual(row["search"], search)
                self.assertEqual(len(row["steps"]), 1 + int(search or mode == "absent"))

    def test_failure_remains_visible_and_cost_guards_prevent_followup(self):
        stats = {"verdict": None, "ms": 1, "input": 200, "cache": 0, "output": 10, "cache_write": 0, "tools": {}}
        spec = dict(self.spec, mode="cli", case="oom", live=True, rates=[2, 2.5, .1, 10], reserve=.12)
        for extra, remaining, calls, failure in [({}, .12, 1, "budget"), ({"input": None}, .4, 1, "usage_missing"),
                                                  ({"model_reported": "gpt-other"}, .4, 1, "model_mismatch"), ({}, .4, 2, None)]:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as work:
                with patch.object(compare, "invoke", return_value=('{"batch":48,"source":"M7","avoid":"M8"}', stats | extra)) as invoke:
                    row = operations.run(spec | {"remaining_usd": remaining}, Path(work))
                self.assertFalse(row["passed"])
                self.assertEqual(row["failure"], failure)
                self.assertEqual(invoke.call_count, calls)
                if calls == 2:
                    self.assertEqual(row["steps"][0]["mismatch"], ["batch"])
                    self.assertEqual(row["followups"], 1)
                    self.assertNotIn("M7", json.dumps(row))
