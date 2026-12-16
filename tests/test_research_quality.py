import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from eval import benchmark, reproduction
from research_agent.domain.review import Review, find_entries, ledger_entries
from research_agent.domain.sessions import research_context
from research_agent.domain.verification import grounded
from research_agent.infrastructure.cli import runner
from research_agent.infrastructure.settings.contracts import REPORT_MATERIALS_FILE
from research_agent.infrastructure.storage import manifests

KEY = "C1:100.1:201.1"


class ResearchQualityTest(unittest.TestCase):
    def test_methods_and_experiment_scope(self):
        source = "base MAE=4 new MAE=3"
        self.assertTrue(grounded("new MAE=3.0", source))
        self.assertFalse(grounded("new MAE=4", source))
        self.assertTrue(grounded("measured MAE=3", source))
        entries = {KEY: "MAE=4", "C1:100.1:202.1": "MAE=3"}
        for field in ("finding", "caveat"):
            data = {"sources": list(entries), "finding": "条件同一", field: f"[{KEY}] MAE=3"}
            with self.assertRaises(ValueError):
                Review.parse(json.dumps(data), entries, KEY)
        self.assertFalse(grounded("[C1:100.1:999.1] MAE=4", entries))

    def test_arithmetic_requires_matching_operands(self):
        source = "base.test.MAE_ms=4 new.test.MAE_ms=3"
        for key, number in (("mean", 3.5), ("delta", -1), ("relative_pct", -25)):
            self.assertTrue(grounded(f"{key}.test.MAE_ms={number}", source))
            self.assertFalse(grounded(f"{key}.test.MAE_ms={number}", source.replace("base.test", "base.train")))
            self.assertFalse(grounded(f"{key}.test.MAE_ms={number}", source.replace("MAE_ms", "MAE_s")))
        self.assertFalse(grounded("delta.test.MAE_ms=1", source + " delta.test.MAE_ms=1"))
        self.assertFalse(grounded("relative_pct.test.MAE_ms=0", source.replace("=4", "=0")))
        self.assertFalse(grounded("delta.test.MAE_ms=-1", source + " base.test.MAE_ms=5"))
        self.assertFalse(grounded("delta.loss=-1", {"one": "base.loss=4", "two": "new.loss=3"}))

    def test_correction_is_explicit_and_supersedes_stale_findings(self):
        old = f"<!-- research-agent:{KEY} -->\n## 測定\nold score=4\n文中の <!-- correction --> は説明のみ"
        self.assertIn("old", ledger_entries(old, "C1")[KEY])
        updated = old + "\n<!-- correction -->\n再測定 score=2\n<!-- correction -->\n訂正 score=3"
        self.assertFalse(find_entries(updated, "C1", "再測定"))
        self.assertEqual(find_entries(updated, "C1", "訂正"), {KEY: "訂正 score=3"})
        self.assertFalse(grounded("score=4", ledger_entries(updated, "C1")))

    def test_report_uses_original_flat_metrics_even_for_derived_materials(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = work / "outbox/100.1/.experiments/C1/201.1"
        folder.mkdir(parents=True)
        (folder / "metrics.json").write_text('{"base.test.MAE":4,"new.test.MAE":3}')
        manifests.finish(folder, {"channel": "C1", "thread_ts": "100.1", "status": "completed", "exit_code": 0})
        ledger = work / "EXPERIMENTS.md"
        (folder / REPORT_MATERIALS_FILE).write_text("delta.test.MAE=-1")
        with patch.object(runner, "_read_only", return_value="delta.test.MAE=1") as ask:
            for a in (4, 5):
                ledger.write_text(f"<!-- research-agent:{KEY} -->\nbase.test.MAE={a} new.test.MAE={a-1}")
                answer = runner.write_report(folder, "", key=KEY)
                self.assertIn("delta.test.MAE=-1" if a == 4 else "保留", answer)
            ask.assert_called_once()

    def test_current_constraints_survive_long_decision_history(self):
        text = ("## 決めた方針と理由\n" + "過去\n"*1200 + "## 仮説・制約・評価条件\nGPU停止\n"
                + "## 合意事項\n上限5\n## 決めた方針と理由\n" + "後日\n"*4000)
        result = research_context(text)["decisions"]
        self.assertIn("上限5", result)
        self.assertIn("GPU停止", result)
        self.assertLessEqual(len(result), 2400)
        self.assertNotEqual(result, research_context(text.replace("過去", "変更", 1))["decisions"])
        for size in (0, 1, 599, 600, 601, 10000):
            text = "## 合意事項\n" + "x"*10000 + "\n## 今の問い\n" + "a"*size
            self.assertLessEqual(len(research_context(text)["decisions"]), 2400)

    def test_isolated_replay_and_audit(self):
        data = benchmark.trial(reproduction.working_source(), {"component": "audit", "live": False, "seconds": 45})
        self.assertTrue(all(data["evidence"]["accepted_valid"].values()))
        self.assertTrue(all(data["evidence"]["rejected_invalid"].values()))
        self.assertTrue(data["evidence"]["causal_claim_passed"])
        self.assertEqual(set(data["state"]["actions"].values()), {"hold"})
        self.assertEqual(data["state"]["unchanged"], 0)
        self.assertEqual(data["skills"]["readable_after"], data["skills"]["declared"])
        replay = data["replay"]
        for key in ("identical_metrics", "tolerance_met", "rerun_of", "lock_matches", "dirty_flag"):
            self.assertTrue(replay[key], key)
        self.assertFalse(replay["dirty_blob"])
        self.assertEqual(replay["restored_by_oid"], 2)
        self.assertEqual(replay["replay_changes"], [])
        self.assertIn("observed.config_sha256", replay["changed"])
        self.assertNotEqual(replay["modified_mae"], replay["mae"][0])
