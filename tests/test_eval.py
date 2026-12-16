"""実モデルやネットワークを使わず、比較条件・採点・再開時の回数制限を検査する。"""

import io
import json
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from eval import compare, report
from research_agent.infrastructure.settings.models import catalog


class EvaluationTest(unittest.TestCase):
    def setUp(self):
        self.suite = tomllib.loads(compare.SUITE.read_text())
        self.tasks = self.suite["task"]

    def test_order_is_balanced_and_task_pairs_are_identical(self):
        runs = list(compare.schedule(self.tasks, 2))
        self.assertEqual(len(runs), 24)
        for task in self.tasks:
            modes = [mode for _, item, mode in runs if item == task]
            self.assertCountEqual(modes[:2], ["current", "local"])
            self.assertEqual(modes[:2], modes[2:][::-1])

    def test_same_model_and_instructions_with_connectors_off(self):
        for alias in ("opus", "sol"):
            model = catalog.current()[alias]
            system = compare.instructions(model.backend)
            current, local = [compare.command(model, mode, system, Path.cwd()) for mode in compare.MODES]
            for args in (current, local):
                self.assertIn(model.id, args)
                if alias == "sol":
                    self.assertIn("features.apps=false", args)
                    self.assertIn("--ephemeral", args)
                    self.assertIn("developer_instructions=" + json.dumps(system, ensure_ascii=False), args)
                else:
                    self.assertIn("--strict-mcp-config", args)
                    self.assertIn("--no-session-persistence", args)
                    self.assertIn(system, args)
            self.assertNotEqual(current, local)

    def test_codex_binary_is_visible_but_home_is_not(self):
        with mock.patch.object(compare.shutil, "which", return_value="/home/example/bin/codex"):
            args = compare.command(catalog.current()["sol"], "local", "指示", Path("/tmp/task"))
        rule = next(value for value in args if value.startswith("permissions.eval.filesystem="))
        files = tomllib.loads(rule)["permissions"]["eval"]["filesystem"]
        self.assertEqual(files[":root"], "deny")
        self.assertEqual(files["/home/example/bin/codex"], "read")
        self.assertNotIn("/home/example", files)

    def test_correct_text_is_not_enough_for_a_file_task(self):
        with tempfile.TemporaryDirectory() as root:
            for task in self.tasks:
                folder = Path(root) / task["name"]
                for name, data in task["files"].items():
                    path = folder / name
                    path.parent.mkdir(exist_ok=True, parents=True)
                    path.write_text(data)
                if "artifact" in task:
                    self.assertNotEqual(compare.grade(task, folder, task["answer"], True), "pass")
                    (folder / task["artifact"]).write_text(task["expected"])
                self.assertEqual(compare.grade(task, folder, task["answer"], True), "pass")
                self.assertNotEqual(compare.grade(task, folder, "{}", True), "pass")
                if task["name"] == "execute":
                    self.assertEqual(compare.grade(task, folder, task["answer"], False), "execution")
                    (folder / "summarize.sh").write_text("changed")
                    self.assertEqual(compare.grade(task, folder, task["answer"], True), "changed_input")

    def test_command_failure_does_not_leak_cli_output(self):
        result = compare.evaluate(self.tasks[0], Path.cwd(), "codex", "", "private authentication error", 1)
        self.assertEqual(result["verdict"], "auth")
        self.assertNotIn("private", json.dumps(result))

    def test_resume_skips_scored_trials_and_counts_failed_invocations(self):
        model = catalog.current()["opus"]
        options = SimpleNamespace(rounds=2, limit=3)
        existing = [{"model": model.id, "version": "v1", "round": 1, "task": self.tasks[0]["name"], "mode": "current", "verdict": status}
                    for status in ("auth", "pass")]
        log = io.StringIO()
        with mock.patch.object(compare, "trial", return_value={"verdict": "pass"}) as call, mock.patch("sys.stdout", io.StringIO()):
            compare.run_suite(options, model, "system", self.suite, "v1", existing, log)
        call.assert_called_once()
        self.assertEqual(json.loads(log.getvalue())["mode"], "local")

    def test_summary_excludes_unmatched_rows_and_counts_regressions(self):
        row = {"model": "opus", "version": "1", "round": 1, "mode": "current", "task": "a", "verdict": "pass",
               "ms": 1000, "input": 10, "output": 3, "cache": 7, "tools": {"Read": 1}}
        rows = [row, {**row, "mode": "local", "ms": 500, "verdict": "answer", "cache": None},
                {**row, "task": "b"}, {**row, "task": "c", "verdict": "timeout"}]
        summary = report.summarize(rows)
        self.assertEqual(summary["excluded"], {"unpaired": 1, "timeout": 1})
        self.assertEqual(summary["regressions"], ["a/1"])
        self.assertEqual(summary["current"]["tokens"]["total"], 20)
        self.assertIsNone(summary["local"]["tokens"]["total"])
        self.assertEqual(summary["local"]["passed"], 0)
        with self.assertRaises(ValueError):
            report.summarize(rows + [row])
        with self.assertRaises(ValueError):
            report.summarize([row, {**row, "model": "sol"}])
