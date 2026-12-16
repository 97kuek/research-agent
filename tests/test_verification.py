import json
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from research_agent.domain.review import Review
from research_agent.domain.verification import check, grounded
from research_agent.infrastructure.cli import experiment_commands, runner
from research_agent.infrastructure.settings.contracts import REPORT_MATERIALS_FILE
from research_agent.infrastructure.storage import manifests

KEY = "C1:100.1:101.1"


class VerificationTest(unittest.TestCase):
    def test_only_cited_evidence_counts(self):
        entries = {KEY: "成功率50%", "C1:100.1:102.1": "別実験90%"}
        for name in ["finding", "caveat"]:
            with self.assertRaises(ValueError):
                Review.parse(json.dumps({"sources": [KEY], "finding": "成功率50%", name: "成功率90%"}), entries, KEY)
        self.assertTrue(grounded("０.５％", "0.50%"))
        self.assertFalse(grounded("5%", "15%"))
        self.assertFalse(grounded("5%", "−5%"))
        self.assertTrue(grounded("loss=1e-3", "loss=0.001"))
        self.assertFalse(grounded("loss=0.01", "loss=0.001"))

    def test_original_experiment_and_report_have_different_request_ids(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = work / "outbox/100.1/.experiments/C1/201.1"
        folder.mkdir(parents=True)
        (work / "EXPERIMENTS.md").write_text(f"<!-- research-agent:{KEY} -->\n成功率50%")
        path = folder / REPORT_MATERIALS_FILE
        path.write_text("成功率50%")
        with mock.patch.object(runner, "_read_only", return_value="成功率90%") as ask:
            self.assertEqual(runner.write_report(folder, "", key=KEY), "成功率50%")
            ask.assert_called_once()
            path.write_text("成功率90%")
            self.assertIn("保留", runner.write_report(folder, "", key=KEY))
            path.unlink()
            self.assertIn("保留", runner.write_report(folder, "成功率90%", key=KEY))
            self.assertIn("保留", runner.write_report(folder, "成功率50%", key="C2:100.1:101.1"))
            ask.assert_called_once()
        with mock.patch.object(manifests, "lookup", return_value={"result": {"metrics_match": False}}):
            self.assertIn("保留", runner.write_report(folder, "成功率50%", key=KEY))

    def test_rewrite_of_review_falls_back_to_evidence(self):
        with mock.patch.object(runner, "_read_only", return_value="成功率99%"):
            review = Review("成功率50%", "暫定", "", (KEY,), "", "")
            self.assertEqual(runner.write_review(review, None, mock.Mock()), "成功率50%\n暫定")

    def test_budget_uses_reservations_and_never_restarts_unknown_or_rejected(self):
        runs = {"A": ["done", 20], "B": ["unknown", 20], "C": ["rejected", 0], "D": ["queued", 20]}
        data = {"runs": runs, "limit": 55, "start": ["D", "B", "C"]}
        self.assertEqual(check(data), {"blocked": ["B", "C"], "remaining": "-5", "over_budget": True})
        data.update(limit=60, start=["D"])
        self.assertEqual(check(data), {"blocked": [], "remaining": "0", "over_budget": False})
        for start in [["D", "D"], ["Z"]]:
            with self.assertRaises(ValueError):
                check({**data, "start": start})

    def test_check_rejects_unknown_or_malformed_data(self):
        for raw in ['{"p":true,"alpha":0.05}', '[]', '{"pairs":[[0,NaN]]}', '{"train":[],"test":["a"]}', '{']:
            message = experiment_commands.answer("agent-experiments --check " + shlex.quote(raw), "C1:100.1")
            self.assertIn("照合できません", message)
        self.assertEqual(check({"pairs": [[1, None]]})["mean_delta"], None)
        self.assertIsNone(check({"alpha": 0.05, "p": None})["below_alpha"])
