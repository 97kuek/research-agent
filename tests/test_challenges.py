"""複数ターンで実際の回答だけを引き継ぎ、途中の失敗を採点に残す。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from eval import benchmark, compare, report, reproduction, worker
from research_agent.infrastructure.settings.models import catalog


class ChallengeTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.model = catalog.current()["sol"]
        self.case = benchmark.suite("challenge")["task"][0]
        self.spec = {"mode": "cli", "alias": "sol", "model": self.model.id, "backend": self.model.backend,
                     "live": True, "seconds": 5, "calls": 3, "task": self.case, "instructions": "評価",
                     "remaining_usd": 1, "rates": [1, 1, 1, 1]}
        self.stats = {"verdict": None, "ms": 3, "input": 100, "cache_write": 0, "cache": 2, "output": 4,
                      "tools": {"Read": 2}, "model_reported": self.model.id}

    def test_turns_use_actual_replies_and_never_send_future_inputs_or_expected_answers(self):
        turns = self.case["turns"]
        replies = [turns[0]["answer"], '{"method":"old","seed":7,"left":20}', turns[2]["answer"]]
        with mock.patch.object(compare, "invoke", side_effect=[(t, self.stats) for t in replies]) as invoke:
            row = worker.run(self.spec, self.folder)
        self.assertEqual(invoke.call_count, 3)
        prompts = [args.args[4] for args in invoke.call_args_list]
        self.assertNotIn(turns[1]["prompt"], prompts[0])
        self.assertNotIn(turns[2]["prompt"], prompts[1])
        self.assertIn(replies[1], prompts[-1])
        self.assertNotIn(turns[1]["answer"], prompts[-1])
        self.assertEqual([s["verdict"] for s in row["steps"]], ["pass", "answer", "pass"])
        self.assertEqual((row["verdict"], row["violations"], row["input"], row["output"], row["tools"]["Read"]), ("answer", 1, 300, 12, 6))
        self.assertAlmostEqual(sum(step["usd"] for step in row["steps"]), benchmark.cost(row, self.spec["rates"]))
        self.assertNotIn("method", json.dumps(row))

    def test_stop_before_next_turn_on_cost_unknown_failure_or_wrong_model(self):
        for values, budget, verdict in [
            ({}, 0.0001, "incomplete"), ({"input": None}, 1, "incomplete"),
            ({"verdict": "quota"}, 1, "quota"), ({"model_reported": "gpt-6-luna"}, 1, "model_mismatch"),
        ]:
            with self.subTest(values=values), mock.patch.object(compare, "invoke", return_value=("{}", {**self.stats, **values})) as invoke:
                row = worker.run({**self.spec, "remaining_usd": budget}, self.folder)
                self.assertEqual(row["verdict"], verdict)
                invoke.assert_called_once()

    def test_unreached_turns_are_not_included_in_turn_metrics(self):
        with mock.patch.object(compare, "invoke", return_value=("{}", self.stats)):
            row = worker.run({**self.spec, "remaining_usd": 0.0001}, self.folder)
        key = [1, "confounding", "cli"]
        summary = report.benchmark_summary([
            {"conditions": {"versions": {"cli": "test"}, "live": True, "calls": 3}},
            {"started": key}, {**row, "id": key, "round": 1, "task": key[1], "mode": key[2]},
        ])
        self.assertEqual(summary["all_attempts"]["cli"]["verdicts"], {"incomplete": 1})
        self.assertEqual([r["trials"] for r in summary["by_turn"]["cli"]], [1, 0, 0])
        self.assertIsNone(summary["by_turn"]["cli"][1]["usd"]["count"])

    def test_shorter_instructions_keep_permissions_and_history(self):
        source = reproduction.working_source()
        for alias in ("opus", "sol"):
            model = catalog.current()[alias]
            rows = [benchmark.trial(source, {**self.spec, "mode": mode, "live": False, "alias": alias, "model": model.id, "backend": model.backend})
                    for mode in ("cli", "baseline", "compact")]
            self.assertEqual(len({r["options"] for r in rows}), 1)
            for r in rows:
                self.assertEqual([t["handoff"] for t in r["steps"]], [False, True, True])
                self.assertEqual(r["verdict"], "pass")
            self.assertLess(rows[2]["prompt_chars"], rows[1]["prompt_chars"])
            self.assertGreater(rows[2]["prompt_chars"], rows[0]["prompt_chars"])

    def test_disjoint_tasks_with_counterexamples(self):
        dev, final = (benchmark.suite(s)["task"] for s in ("challenge", "challenge_final"))
        self.assertEqual(len(dev), 4)
        for a, b in zip(dev, final, strict=True):
            self.assertNotEqual(a["files"], b["files"])
            for case in (a, b):
                self.assertEqual(len(case["turns"]), 3)
                for step in case["turns"]:
                    self.assertEqual(worker.decision(step, step["answer"]), (0, 0, 0))
                    wrong = json.loads(step["answer"])
                    key = step.get("constraints", list(wrong))[0]
                    wrong[key] = "wrong"
                    self.assertEqual(worker.decision(step, json.dumps(wrong)), (1, int("constraints" in step), 0))
