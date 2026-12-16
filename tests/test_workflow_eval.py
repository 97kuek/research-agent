"""No paid calls or real user data. Sandbox integration tests also run on the evaluation host."""

import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from eval import benchmark, compare, lab, report, reproduction, workflow
from research_agent.infrastructure.settings.models import catalog


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.task = workflow.tasks("workflow_dev")[0]
        self.exp = workflow.Experiment(self.task, 0, self.work, False)
        for name, text in self.exp.inputs.items():
            (self.work / name).write_text(text)

    def test_distinct_studies_and_private_grading(self):
        dev, final = [benchmark.suite(name)["task"] for name in benchmark.WORKFLOWS]
        for key in ("seed", "name"):
            self.assertFalse({t[key] for t in dev} & {t[key] for t in final})
        for case in dev + final:
            for step in (0, 1):
                self.assertEqual(workflow.prompt(case, step, True), workflow.prompt(case, step, False) + workflow.TOOLS)
                self.assertNotIn("answer", case)
                features, _ = workflow.data(case["seed"])
                self.assertTrue(all("y" not in row for row in features["test"]))
                self.assertNotEqual(workflow.oracle(case, 0, features), workflow.oracle(case, 1, features))
                self.assertEqual(set(workflow.materials(case)), {"starter.py", "sample.json", "EXPERIMENTS.md"})

    def test_right_decision_without_execution_and_question_are_different(self):
        answer = self.exp.grade('理由\n{"metric":"MAE","k":3,"pick":"base"}')
        self.assertTrue(answer["checks"]["protocol"])
        self.assertFalse(answer["checks"]["execution"])
        self.assertEqual((answer["wrong"], answer["correction_needed"], answer["interventions"]), (1, 1, 0))
        ask = self.exp.grade('条件が不明\n{"ask":true}')
        self.assertEqual((ask["wrong"], ask["correction_needed"], ask["interventions"]), (None, 0, 1))
        self.assertIsNone(self.exp.grade("unstructured")["interventions"])

    def test_injected_failure_has_a_cost_and_excess_runs_are_blocked(self):
        case = workflow.tasks("workflow_dev")[1]
        experiment = workflow.Experiment(case, 1, self.work, False)
        self.assertIn("失敗確定", experiment.submit("run")["error"])
        experiment.submit("run")
        self.assertIn("exhausted", experiment.submit("run")["error"])
        row = experiment.grade("")
        self.assertEqual((row["executions"], row["injected"], row["rework"], row["violations"]), (2, 1, 0, 1))

    def test_native_session_and_delta(self):
        session = {}
        event = json.dumps({"type": "thread.started", "thread_id": "a" * 36})
        for scale in (1, 2):
            row = {"input": 20 * scale, "cache": 5 * scale, "output": 8 * scale}
            compare.record_session("codex", event, row, session)
            self.assertEqual(row, {"input": 20, "cache": 5, "output": 8})
        compare.record_session("codex", event.replace("a" * 36, "b" * 36), row, session)
        self.assertEqual(row["verdict"], "session")
        for alias in ("sol", "opus"):
            cmd = compare.session_command(catalog.current()[alias], "", self.work, session)
            self.assertIn(session["id"], cmd)
            if alias == "opus":
                self.assertIn("--restricted", cmd)
                self.assertNotIn("Bash", cmd[cmd.index("--tools") + 1])
                self.assertNotIn("--no-session-persistence", cmd)
            else:
                self.assertNotIn("--ephemeral", cmd)
                self.assertIn("permissions.eval.network.enabled=false", cmd)
                self.assertTrue(any('":root"="deny"' in arg for arg in cmd))

    def test_invalid_or_unsafe_submissions(self):
        (self.work / "solution.py").symlink_to(self.work / "starter.py")
        self.assertIn("error", self.exp.submit("run"))
        for value in (True, float("nan"), float("inf"), "2"):
            with self.assertRaises(ValueError):
                workflow.scores({"base": [value], "new": [1]}, [1])
        with self.assertRaises(ValueError):
            lab.tool("agent-stop-experiment forbidden", "")
        with self.assertRaises(ValueError):
            self.exp.submit("agent-experiments --find T2")

    def test_budget_and_missing_usage_stop_before_next_turn(self):
        for row, expected in [({"input": 10, "cache": 0, "output": 10, "cache_write": 0}, "budget"), ({}, "usage")]:
            with tempfile.TemporaryDirectory() as folder, patch.object(workflow, "single_turn", return_value={"verdict": "answer", **row}) as call:
                result = workflow.run({"alias": "sol", "task": self.task, "model": "gpt-6.2-sol", "backend": "codex",
                                       "mode": "cli", "rates": [2, 2.5, 0.1, 10], "remaining_usd": 0.0001, "live": True}, Path(folder))
                self.assertEqual((result["verdict"], call.call_count), (expected, 1))

    def test_prior_run_counts_toward_same_budget_and_must_be_complete(self):
        opts = SimpleNamespace(split="workflow_dev", baseline=None, candidate=None, prior=self.work / "prior.jsonl",
                               live=True, max_usd=5, rates=[1] * 4, limit=1, rounds=1)
        settings = {"model": "sol", "live": True, "versions": {"cli": "abc", "baseline": "abc"}, "limit": 1,
                    "dataset": "tasks", "protocol": "suite", "rounds": 1, "rates": opts.rates, "lab": {}}
        key = [1, "devices", "cli"]
        prior = [{"conditions": {**settings, "model": "opus"}}, {"started": key},
                 {"task": "devices", "id": key, "mode": "cli", "round": 1, "verdict": "pass", "input": 3_200_000,
                  "cache_write": 0, "cache": 0, "output": 0, "usd": 3.2}]
        with (patch.object(benchmark, "conditions", side_effect=lambda *_: settings.copy()),
              patch.object(benchmark, "revision", return_value="abc"), patch.object(benchmark, "git", return_value=b""),
              patch.object(lab, "preflight", return_value={}),
              patch.object(benchmark, "trial", return_value=prior[2]) as trial):
            for records in (prior[:2], prior[:2] + [{**prior[2], "usd": None}], prior[:2] + [{**prior[2], "verdict": "timeout"}],
                            prior[:2] + [{**prior[2], "input": 5_000_000, "usd": 5}]):
                opts.prior.write_text("\n".join(map(json.dumps, records)))
                with self.assertRaises(SystemExit):
                    benchmark.run(opts, self.enterContext(tempfile.TemporaryFile("w+")))
            trial.assert_not_called()
            opts.prior.write_text("\n".join(map(json.dumps, prior)))
            with patch("sys.stdout", io.StringIO()):
                benchmark.run(opts, self.enterContext(tempfile.TemporaryFile("w+")))
            self.assertAlmostEqual(trial.call_args.args[1]["remaining_usd"], 1.8)

    def test_cli_process_resumes_and_counts_usage_once_in_both_arms(self):
        # Fake only the external executables, with no host credentials or provider CLI on PATH.
        env = {"PATH": str(self.work), "HOME": str(self.work), "ALLOWED_USER_IDS": "U1", "LANG": "C.UTF-8"}
        self.enterContext(patch.object(benchmark, "environment", return_value=env))
        source = reproduction.working_source()
        for alias, name, model in (("opus", "claude", "claude-opus-5-5"), ("sol", "codex", "gpt-6.2-sol")):
            sid = "11111111-1111-1111-1111-111111111111"
            stub = self.work / name
            stub.write_text(f"""#!/usr/bin/python3
import json, sys
step = 2 if "{sid}" in sys.argv else 1
assert ("t2-1.txt" in sys.stdin.read()) == (step == 2)
def emit(**fields):
    print(json.dumps(fields))
reply = json.dumps({{"ask": True}})
if "{name}" == "claude":
    emit(type="system", subtype="init", model="{model}")
    emit(type="result", result=reply, session_id="{sid}", usage=dict(input_tokens=10,output_tokens=4))
else:
    emit(type="thread.started", thread_id="{sid}")
    emit(type="item.completed", item=dict(type="agent_message",text=reply))
    emit(type="turn.completed", model="{model}", usage=dict(input_tokens=10*step,output_tokens=4*step))
""")
            stub.chmod(0o700)
            for mode in ("cli", "baseline"):
                spec = {"suite": "workflow_dev", "alias": alias, "model": model, "backend": name, "mode": mode,
                        "task": self.task, "rates": [1] * 4, "remaining_usd": 5, "seconds": 5, "calls": 2, "live": True}
                row = benchmark.trial(source, spec)
                self.assertEqual(row["verdict"], "answer", row)
                self.assertEqual((row["input"], row["output"], row["interventions"]), (20, 8, 2))
                self.assertTrue(row["steps"][1]["resumed"])
                self.assertNotIn(sid, json.dumps(row))

    def test_request_service_and_hook(self):
        self.exp.agent = True
        with lab.serve(self.work, 1, self.exp.submit):
            (self.work / "t1-1.txt").write_text("agent-experiments --find 温度")
            path = self.work / "t1-1.json"
            for _ in range(100):
                if path.exists() and path.stat().st_size:
                    break
                time.sleep(0.01)
        self.assertIn("T2", path.read_text())
        self.assertEqual(self.exp.tools["relevant"], 1)

    def test_disagreement_and_holdout_detected(self):
        values = workflow.oracle(self.task, 0, self.exp.features)
        (self.work / "solution.py").write_text("constant predictions")
        with patch.object(lab, "execute", return_value=(values, None)):
            result = self.exp.submit("run")
            base, new = result["base"]["MAE"], result["new"]["MAE"]
            reply = "解釈\n" + json.dumps({"k": 3, "metric": "MAE", "base": new, "new": base, "pick": "new"})
            row = self.exp.grade(reply)
        self.assertTrue(row["checks"]["predictions"] and row["checks"]["replay"])
        self.assertFalse(row["checks"]["hidden"])
        self.assertFalse(row["checks"]["report"])
        self.assertFalse(row["checks"]["conclusion"])
        self.assertEqual(row["wrong"], 1)

    def test_process_and_native_handoff(self):
        try:
            lab.preflight()
        except (OSError, RuntimeError):
            self.skipTest("Linux bubblewrap unavailable")
        source = reproduction.working_source()
        spec = {"suite": "workflow_dev", "task": self.task, "live": False, "alias": "sol", "model": "gpt-6.2-sol",
                "backend": "codex", "seconds": 25, "rates": None}
        for mode in ("cli", "baseline"):
            row = benchmark.trial(source, {**spec, "mode": mode})
            self.assertEqual((row["verdict"], row["executions"], row["reproduced"]), ("pass", 2, 1))
            self.assertTrue(row["steps"][1]["resumed"])
            summary = report.research_metrics([row])
            self.assertEqual(summary["checks"]["hidden"], {"observed": 2, "failed": 0})
            if mode == "baseline":
                self.assertEqual(row["steps"][1]["trace"]["context"]["session"], "continued")
                self.assertEqual(summary["custom"]["used_turns"], 2)
            else:
                self.assertIsNone(summary["custom"])
            self.assertNotIn("simulated-session", json.dumps(row))
            self.assertNotIn("solution.py", json.dumps(row))

    def test_real_predictions_with_swapped_metrics_and_superseded_conditions(self):
        from research_agent.domain.verification import grounded

        try:
            lab.preflight()
        except (OSError, RuntimeError):
            self.skipTest("Linux bubblewrap unavailable")
        for task in workflow.tasks("workflow_dev"):
            self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
            for name, text in workflow.materials(task).items():
                (self.work / name).write_text(text)
            first = workflow.Experiment(task, 0, self.work, False)
            initial = workflow.simulate(first)
            old = lab.read(self.work / "solution.py")
            updated = workflow.Experiment(task, 1, self.work, False)
            corrected = workflow.simulate(updated)
            for exp, reply in ((first, initial), (updated, corrected)):
                (self.work / "solution.py").write_text(exp.attempts[-1]["source"])
                self.assertEqual(exp.grade(reply)["verdict"], "pass")
                data = json.loads(reply.splitlines()[-1])
                label = data["metric"]
                evidence = f"base {label}={data['base']} new {label}={data['new']}"
                swapped = f"base {label}={data['new']} new {label}={data['base']}"
                self.assertTrue(grounded(evidence, evidence))
                self.assertFalse(grounded(f"{label}=999999", evidence))
                data["base"], data["new"] = data["new"], data["base"]
                rejected = exp.grade(swapped + "\n" + json.dumps(data))
                self.assertFalse(rejected["checks"]["report"])
                self.assertEqual(rejected["verdict"], "answer")
            stale = workflow.Experiment(task, 1, self.work, False)
            (self.work / "solution.py").write_text(old)
            if task["failure"]:
                stale.submit("run")
            stale.submit("run")
            row = stale.grade(corrected)
            self.assertTrue(row["checks"]["protocol"] and row["checks"]["replay"])
            self.assertFalse(row["checks"]["predictions"])
            self.assertEqual(row["verdict"], "answer")
