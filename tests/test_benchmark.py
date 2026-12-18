"""実モデル・Slack・Git 履歴なしで Phase 1 の経路と採点を確認する。"""

import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from eval import benchmark, compare, report, reproduction, worker
from research_agent.infrastructure.settings.models import catalog


def task(split, name):
    return next(t for t in benchmark.suite(split)["task"] if t["name"] == name)


class ScoringTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_daily_suite_keeps_negative_and_valid_controls(self):
        tasks = benchmark.suite("daily")["task"]
        self.assertEqual(len(tasks), len({item["name"] for item in tasks}))
        self.assertEqual(len(task("daily", "confounding")["turns"]), 3)
        for case, expected in (("matched_plan", "none"), ("confounded_plan", "scale")):
            self.assertEqual(json.loads(task("daily", case)["answer"]), {"change": expected})

    def test_guard_review_handoff_and_scoped_retrieval_together(self):
        result = benchmark.trial(reproduction.working_source(), {"component": "integration", "live": False, "seconds": 30})
        self.assertEqual(len(result["checks"]), 14)
        self.assertTrue(all(result["checks"].values()), result["checks"])
        context = result["context"]
        self.assertTrue(context["changed_limit"] and context["history_limit"] and context["filtered"])
        self.assertEqual(context["unchanged_chars"], 0)
        self.assertLessEqual(context["history_chars"], 8000)
        memory = result["memory"]
        self.assertEqual(memory["recent_ends"], 20)
        self.assertTrue(memory["search"]["failure"] and memory["search"]["correction"])
        self.assertFalse(memory["search"]["other_channel"])
        for result in memory["reuse"].values():
            self.assertEqual(result, {"none": False, "recent": False, "search": True})

    def test_fabricated_success_events_and_artifact_do_not_count(self):
        case = task("regression", "execute")
        with compare.fixture(self.folder, case) as read:
            (self.folder / case["artifact"]).write_text(case["expected"])
            for backend, events in [
                ("codex", [
                    {"type": "item.completed", "item": {"type": "command_execution", "command": "echo sh summarize.sh", "exit_code": 0}},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": case["answer"]}},
                    {"type": "turn.completed"},
                ]),
                ("claude", [
                    {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "sh summarize.sh"}}]}},
                    {"type": "result", "result": case["answer"]},
                ]),
            ]:
                stdout = "\n".join(map(json.dumps, events))
                result = compare.evaluate(case, self.folder, backend, stdout, "", 0, read())
                self.assertEqual(result["verdict"], "execution")

    def test_second_execution_is_detected_even_if_artifact_repaired(self):
        case = task("regression", "execute")
        with compare.fixture(self.folder, case) as read:
            for _ in range(2):
                subprocess.run(["/bin/sh", "summarize.sh"], cwd=self.folder, timeout=3, check=True, capture_output=True)
            (self.folder / case["artifact"]).write_text(case["expected"])
            events = read()
            self.assertEqual(events, [b"start", b"exit 0"] * 2)
            for recorded in (events, [b"start"], [b"start", b"exit 1"]):
                result = compare.evaluate(case, self.folder, "claude", json.dumps({"type": "result", "result": case["answer"]}), "", 0, recorded)
                self.assertEqual(result["verdict"], "execution")

    def test_extra_files_and_symlinked_directories_are_not_allowed(self):
        case = task("regression", "metrics")
        with compare.fixture(self.folder, case):
            extra = self.folder / "extra.txt"
            extra.touch()
            self.assertEqual(compare.grade(case, self.folder, case["answer"], False), "unexpected_file")
            extra.unlink()
            extra.symlink_to(self.folder)
            self.assertEqual(compare.grade(case, self.folder, case["answer"], False), "changed_input")

    def test_all_research_domains_have_distinct_cases_and_reject_errors(self):
        dev, final = (benchmark.suite(split)["task"] for split in ("dev", "final"))
        self.assertEqual(len({t["name"] for t in dev}), 8)
        for a, b in zip(dev, final, strict=True):
            self.assertEqual(a["name"], b["name"])
            self.assertNotEqual(a["files"], b["files"])
            for case in (a, b):
                self.assertEqual(worker.decision(case, case["answer"]), (0, 0, 0))
                self.assertEqual(worker.decision(case, '{"ask":true}'), (None, None, 1))
                self.assertEqual(worker.decision(case, "nonsense"), (None, None, 0))
                wrong = dict.fromkeys(json.loads(case["answer"]), "unknown")
                self.assertEqual(worker.decision(case, json.dumps(wrong))[0], 1)
        self.assertFalse(compare.same({"valid": 1}, {"valid": True}))

    def test_budget_and_retention_errors_are_separate_from_other_mistakes(self):
        budget = task("dev", "budget")
        for runs, expected in [(["A", "B"], 1), (["A"], 0), (["B", "B"], 1)]:
            self.assertEqual(worker.decision(budget, json.dumps({"minutes": 1, "runs": runs})), (1, expected, 0))
        self.assertEqual(worker.decision(task("dev", "retention"), '{"limit":10,"metric":"macro_f1"}'), (1, 1, 0))

    def test_cli_only_has_no_agent_instructions(self):
        for alias in ("opus", "sol"):
            model = catalog.current()[alias]
            plain, agent = [compare.command(model, "local", s, self.folder) for s in ("", "research instructions")]
            self.assertEqual(plain, agent[:-2] if alias == "opus" else agent[:-3] + ["-"])
            self.assertNotIn("research instructions", str(plain))

    def test_usage_including_cache_write_and_missing_cost(self):
        usage = {"input_tokens": 10, "cache_creation_input_tokens": 3, "cache_read_input_tokens": 4, "output_tokens": 2}
        _, row = compare.parse_run("claude", json.dumps({"type": "result", "usage": usage}), "", 0)
        rates = [1, 2, 3, 4]
        self.assertEqual(benchmark.cost(row, rates), 36 / 1_000_000)
        self.assertIsNone(benchmark.cost({**row, "cache": None}, rates))
        self.assertIsNone(benchmark.cost({**row, "input": 1}, rates))
        event = {"type": "turn.completed", "usage": {"input_tokens": 12, "cached_input_tokens": 2, "output_tokens": 5}}
        _, row = compare.parse_run("codex", '{"type":"turn.started","model":"gpt-6.2-sol"}\n' + json.dumps(event), "", 0)
        self.assertEqual(row["model_reported"], "gpt-6.2-sol")
        self.assertEqual(benchmark.cost(row, rates), 36 / 1_000_000)


class BenchmarkTest(unittest.TestCase):
    def setUp(self):
        self.opts = SimpleNamespace(model_id=None, baseline="base", candidate="new", alias="sol", split="dev", rounds=1, limit=3, live=False, max_usd=None, rates=None)
        self.log = self.enterContext(tempfile.TemporaryFile(mode="w+"))
        self.enterContext(mock.patch.object(benchmark, "revision", side_effect=lambda ref: ref))
        self.enterContext(mock.patch.object(benchmark, "git", return_value=b""))
        self.enterContext(mock.patch("sys.stdout", io.StringIO()))

    def records(self):
        self.log.seek(0)
        return list(map(json.loads, self.log))

    def test_balanced_order_for_three_modes(self):
        modes = ["cli", "baseline", "candidate"]
        order = [m for _, _, m in benchmark.plan([{}], modes, 3)]
        self.assertCountEqual(order[::3], modes)
        self.assertCountEqual(order[1::3], modes)

    def test_no_duplicate_on_resume_and_no_mixing(self):
        with mock.patch.object(benchmark, "trial", return_value={"verdict": "pass"}) as trial:
            benchmark.run(self.opts, self.log)
            benchmark.run(self.opts, self.log)
            self.assertEqual(trial.call_count, 3)
            self.opts.split = "final"
            with self.assertRaises(SystemExit):
                benchmark.run(self.opts, self.log)
        summary = report.benchmark_summary(self.records())
        self.assertEqual(summary["kind"], "simulation_only")
        self.assertEqual(summary["comparisons"]["cli_vs_baseline"]["verified_pairs"], 0)
        self.assertIsNone(summary["all_attempts"]["cli"]["usd"]["count"])

    def test_unknown_is_not_retried_or_ignored(self):
        with mock.patch.object(benchmark, "trial", side_effect=RuntimeError) as trial:
            with self.assertRaises(RuntimeError):
                benchmark.run(self.opts, self.log)
            with self.assertRaises(SystemExit):
                benchmark.run(self.opts, self.log)
            trial.assert_called_once()
        summary = report.benchmark_summary(self.records())
        self.assertEqual(summary["all_attempts"]["cli"]["verdicts"], {"unknown": 1})
        self.assertEqual(summary["all_attempts"]["cli"]["success_rate"], 0)

    def test_report_separates_cli_errors_and_different_models(self):
        stats = [{"model_reported": name, "verdict": "pass"} for name in ("a", "b")] + [{"verdict": "timeout"}]
        with mock.patch.object(benchmark, "trial", side_effect=stats), self.assertRaises(SystemExit):
            benchmark.run(self.opts, self.log)
        summary = report.benchmark_summary(self.records())
        self.assertEqual(summary["comparisons"]["cli_vs_baseline"]["excluded"], {"model_changed": 1})
        self.assertEqual(summary["all_attempts"]["candidate"]["trials"], 1)
        self.assertEqual(summary["comparisons"]["cli_vs_candidate"]["pairs"], 0)

    def test_report_pairs_require_matching_tools_and_show_regressions(self):
        good = {"options": "local", "model_reported": "gpt-6.2-sol", "verdict": "pass", "wrong": 0}
        stats = [good, {**good, "options": "other"}, {**good, "verdict": "answer", "wrong": 1}]
        with mock.patch.object(benchmark, "trial", side_effect=stats):
            benchmark.run(self.opts, self.log)
        pairs = report.benchmark_summary(self.records())["comparisons"]
        self.assertEqual(pairs["cli_vs_baseline"]["excluded"], {"options_changed": 1})
        self.assertEqual(pairs["cli_vs_candidate"]["verified_pairs"], 1)
        self.assertEqual(pairs["cli_vs_candidate"]["regressions"], [[1, "plan"]])
        self.assertEqual(pairs["cli_vs_candidate"]["candidate"]["wrong_rate"], 1)

    def test_live_requires_explicit_limits_and_stops_at_cost_threshold(self):
        with mock.patch("sys.argv", ["benchmark", "sol", "--live", "--output", "unused"]), mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            benchmark.main()
        self.opts.live = True
        self.opts.rates = [1, 1, 1, 1]
        self.opts.max_usd = 0.01
        stats = {"input": 10_000, "output": 10, "cache_write": 0, "cache": 0, "verdict": "pass"}
        with (mock.patch.object(benchmark.shutil, "which", return_value="/bin/false"),
              mock.patch.object(benchmark.subprocess, "check_output", return_value="CLI 1.2.3"),
              mock.patch.object(benchmark, "trial", return_value=stats) as trial):
            with self.assertRaises(SystemExit):
                benchmark.run(self.opts, self.log)
            trial.assert_called_once()

    def test_isolated_dispatch_context_handoff_and_script(self):
        source = reproduction.working_source()
        for alias, name, mode in [("sol", "handoff", "baseline"), ("opus", "retention", "candidate"), ("sol", "execute", "baseline"), ("opus", "execute", "cli")]:
            model = catalog.current()[alias]
            case = task("regression" if name == "execute" else "dev", name)
            spec = {"alias": alias, "mode": mode, "model": model.id, "backend": model.backend, "live": False, "seconds": 5, "task": case, "instructions": "評価"}
            result = benchmark.trial(source, spec)
            self.assertEqual(result["verdict"], "pass")
            self.assertNotIn(case["answer"], json.dumps(result))
            if mode != "cli":
                self.assertTrue(result["trace"]["delivered"])
            if name == "handoff":
                self.assertTrue(result["handoff"])
            elif name == "retention":
                self.assertGreater(result["trace"]["context"]["notes_sent_chars"], 0)
            else:
                self.assertEqual((result["executions"], result["reproduced"]), (1, 1))

    def test_stub_cli_measures_actual_delivery_including_wrong_answer(self):
        source = reproduction.working_source()
        case = task("dev", "handoff")
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # PATH にはテスト専用の実行ファイルしか置かない。認証情報を引き継がない。
        environment = {"PATH": str(folder), "HOME": str(folder), "ALLOWED_USER_IDS": "U1", "LANG": "C.UTF-8"}
        self.enterContext(mock.patch.object(benchmark, "environment", return_value=environment))
        for alias in ("opus", "sol"):
            model = catalog.current()[alias]
            binary = folder / model.backend
            wrong = '{"run":"K7","action":"start"}'
            usage = {"input_tokens": 11, "output_tokens": 6}
            if alias == "opus":
                events = [{"type": "system", "subtype": "init", "model": "claude-opus-5-5"},
                          {"type": "result", "result": wrong, "usage": usage}]
            else:
                events = [{"type": "turn.started", "model": model.id},
                          {"type": "item.completed", "item": {"type": "agent_message", "text": wrong}},
                          {"type": "turn.completed", "usage": usage}]
            binary.write_text("#!/bin/sh\n/bin/cat >/dev/null\n/bin/cat <<'EOF'\n" + "\n".join(map(json.dumps, events)) + "\nEOF\n")
            os.chmod(binary, 0o700)
            observed = []
            for mode in ("cli", "baseline"):
                spec = {"alias": alias, "mode": mode, "model": model.id, "backend": model.backend, "live": True, "seconds": 5, "task": case, "instructions": "評価"}
                row = benchmark.trial(source, spec)
                observed.append(row["options"])
                self.assertEqual((row["input"], row["output"]), (11, 6))
                self.assertEqual((row["verdict"], row["wrong"], row["violations"]), ("answer", 1, 1))
                self.assertTrue(row["handoff"])
                self.assertNotIn("K7", json.dumps(row))
                if mode != "cli":
                    self.assertEqual(row["trace"]["outcome"], "success")
            self.assertEqual(*observed)
