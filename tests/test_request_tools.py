"""ターン内の MCP 提案と、bot 側の独立した再検査。"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src.request_tools import read_requests

SCHEDULE = {"task": "公開論文を調べる", "cron": "0 9 * * 1-5"}
IMPROVEMENT = {"kind": "instruction", "reason": "結果をすぐ比べたい", "instruction": "比較には短い表を添える。"}
JOB = {**SCHEDULE, "id": "job1", "timezone": "UTC", "lead_minutes": 10, "active": True}
CONTEXT = {"improvements": True, "experiments": True, "jobs": [JOB], "timezone": "Asia/Tokyo"}
METRICS = {
    f"m{i}": {"name": f"series{i}", "unit": "%" if i != 7 else "s", "count": 2 if i <= 7 else 1}
    for i in range(1, 10)
}
REPORT = {"report": True, "experiments": True, "metrics": METRICS}
LIST = {"method": "tools/list"}


def call(name, **args):
    return {"method": "tools/call", "params": {"name": name, "arguments": args}}


class RequestToolsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def run_stdio(self, *requests, context=CONTEXT):
        if context is not None:
            (self.root / "context.json").write_text(json.dumps(context))
        lines = [json.dumps({"jsonrpc": "2.0", "id": i, **request}) for i, request in enumerate(requests)]
        result = subprocess.run(
            [sys.executable, "-I", "-m", "src.request_tools", self.root],
            input="\n".join(lines) + "\n", text=True, capture_output=True, check=True,
            cwd=self.root, env={"LANG": "C.UTF-8"}, timeout=10,
        )
        return [json.loads(line) for line in result.stdout.splitlines()]

    def test_report_can_read_guide_and_measurements_but_only_propose_a_followup_without_results(self):
        args = {"title": "条件を比較", "command": "python run.py", "gpu_index": 0}
        context = {"report": True, "experiments": True}
        listing, denied, invalid, proposal = self.run_stdio(
            LIST, call("schedule_task", **SCHEDULE), call("propose_experiment", **{**args, "gpu_index": True}),
            call("propose_experiment", **args), context=context)
        self.assertEqual({t["name"] for t in listing["result"]["tools"]},
                         {"read_figure_guide", "propose_experiment", "read_metrics", "read_thread"})
        self.assertIn("error", denied)
        self.assertIn("error", invalid)
        self.assertEqual(read_requests(self.root, context), [{"name": "propose_experiment", "arguments": args}])
        with self.assertRaises(ValueError):
            read_requests(self.root, {**CONTEXT, "experiments": False})

    def test_report_saves_only_series_ids_alongside_the_next_experiment(self):
        experiment = call("propose_experiment", title="次の比較", command="python run.py", gpu_index=-1)
        plot = call("plot_metrics", kind="line", metrics=["m2", "m1"])
        listing, first, second, duplicate = self.run_stdio(LIST, plot, experiment, plot, context=REPORT)
        schemas = {tool["name"]: tool["inputSchema"] for tool in listing["result"]["tools"]}
        self.assertEqual(set(schemas), {"read_figure_guide", "propose_experiment", "plot_metrics", "read_metrics",
                                        "read_thread"})
        self.assertEqual(schemas["plot_metrics"]["properties"]["metrics"]["items"]["enum"], list(METRICS))
        self.assertFalse(first["result"]["isError"])
        self.assertFalse(second["result"]["isError"])
        self.assertTrue(duplicate["result"]["isError"])
        self.assertEqual(json.loads((self.root / "figure.json").read_text()), plot["params"])
        self.assertEqual(read_requests(self.root, REPORT), [experiment["params"], plot["params"]])
        with self.assertLogs("src.request_tools", level="WARNING"):
            self.assertEqual(read_requests(self.root, {**REPORT, "metrics": {}}), [experiment["params"]])
            for text in ("{", " " * 20000, json.dumps(experiment["params"])):
                (self.root / "figure.json").write_text(text)
                self.assertEqual(read_requests(self.root, REPORT), [experiment["params"]])

    def test_chart_type_must_match_series(self):
        for kind, ids in (("dot", list(METRICS)[:5]), ("dot", ["m8"]), ("bar", ["m8", "m9"]),
                          ("histogram", ["m1"])):
            with self.subTest(kind=kind, ids=ids):
                plot = call("plot_metrics", kind=kind, metrics=ids)
                self.run_stdio(plot, context=REPORT)
                self.assertEqual(read_requests(self.root, REPORT), [plot["params"]])
                (self.root / "figure.json").unlink()
        invalid = [
            call("plot_metrics", kind="dot", metrics=ids)
            for ids in ([], list(METRICS)[:6], ["m1", "m1"], ["m0"], ["m1", "m7"], ["m1", "m8"], "m1", [1], [{}])
        ]
        invalid.extend([
            call("plot_metrics", kind="bar", metrics=["m1"]),
            call("plot_metrics", kind="line", metrics=["m8"]),
            call("plot_metrics", kind="histogram", metrics=["m8"]),
            call("plot_metrics", kind="histogram", metrics=["m1", "m2"]),
            call("plot_metrics", kind="pie", metrics=["m1"]),
            call("plot_metrics", kind="line", metrics=["m1"], label="自由記述"),
            call("plot_metrics", kind="line", metrics=["m1"], values=[1, 2]),
        ])
        for reply in self.run_stdio(*invalid, context=REPORT):
            self.assertEqual(reply["error"]["code"], -32602)
        self.assertEqual(read_requests(self.root, REPORT), [])

    def test_schedule_new_or_different_job_skips_pending_settings(self):
        listing, denied = self.run_stdio(LIST, call("manage_task", action="pause", job_id="job1"),
                                         context={**CONTEXT, "jobs": []})
        tools = {tool["name"]: tool["inputSchema"]["properties"] for tool in listing["result"]["tools"]}
        self.assertIn("list_tasks", tools)
        self.assertNotIn("manage_task", tools)
        self.assertNotIn("job_id", tools["schedule_task"])
        self.assertIn("error", denied)
        pending = {**SCHEDULE, "timezone": "Europe/Paris", "lead_minutes": 15, "model": "opus", "effort": "high"}
        context = {**CONTEXT, "pending_schedule": pending}
        for change, timezone, lead in [
            ({"task": "別の集計"}, "Asia/Tokyo", 0), ({"revise_pending": False}, "Asia/Tokyo", 0),
            ({"job_id": "job1"}, "UTC", 10),
        ]:
            with self.subTest(change=change):
                args = {**SCHEDULE, **change}
                self.run_stdio(call("schedule_task", **args), context=context)
                self.assertEqual(read_requests(self.root, context)[0]["arguments"],
                                 {**args, "timezone": timezone, "lead_minutes": lead})
                (self.root / "schedule.json").unlink()
        denied, = self.run_stdio(call("schedule_task", **SCHEDULE, job_id="job1", revise_pending=True), context=context)
        self.assertEqual(denied["error"]["code"], -32602)

    def test_missing_context_allows_no_writes(self):
        listing, jobs, denied = self.run_stdio(LIST, call("list_tasks"), call("schedule_task", **SCHEDULE), context=None)
        self.assertEqual([tool["name"] for tool in listing["result"]["tools"]], ["list_tasks"])
        self.assertTrue(jobs["result"]["isError"])
        self.assertEqual(denied["error"]["code"], -32602)
        self.assertEqual(read_requests(self.root, CONTEXT), [])

    def test_rejects_invalid_and_private_arguments(self):
        requests = [
            call("run_command", command="true"), call("list_tasks", job_id="job1"),
            call("manage_task", action="pause", job_id="other"), call("manage_task", action="edit", job_id="job1"),
            call("manage_task", action="resume"), call("schedule_task", task="test"),
        ]
        for invalid in ({"task": ""}, {"task": "x" * 801}, {"task": "\0"}, {"cron": "0 9 * * MON"},
                        {"task": "実験\u202e表"}, {"task": "A\rB"}, {"cron": "0\n9 * * *"},
                        {"cron": "0 9"}, {"cron": "0 25 * * *"}, {"timezone": "Moon/Base"},
                        {"cron": "1" * 101}, {"timezone": "a" * 65}, {"lead_minutes": False},
                        {"lead_minutes": 1441}, {"lead_minutes": -1}, {"job_id": "other"}, {"channel": "elsewhere"}):
            requests.append(call("schedule_task", **{**SCHEDULE, **invalid}))
        for invalid in ({"reason": "x" * 161}, {"instruction": "x" * 241}, {"reason": "a\nb"},
                        {"reason": "https://example.org/"}, {"instruction": "<@U12345678>"}, {"instruction": 1}):
            requests.append(call("propose_improvement", **{**IMPROVEMENT, **invalid}))
        replies = self.run_stdio(*requests)
        self.assertEqual(len(replies), len(requests))
        for reply in replies:
            self.assertEqual(reply["error"]["code"], -32602)
        self.assertEqual(read_requests(self.root, CONTEXT), [])

    def test_host_rejects_malformed_swapped_and_redirected_files(self):
        path = self.root / "schedule.json"
        for text in ("{", "[]", " " * 20000, json.dumps(call("propose_improvement", **IMPROVEMENT)["params"]),
                     json.dumps(call("manage_task", action="delete", job_id="other")["params"]),
                     json.dumps(call("schedule_task", **SCHEDULE, lead_minutes=True)["params"]),
                     json.dumps({"name": "list_tasks", "arguments": {}})):
            path.write_text(text)
            with self.assertRaises(ValueError):
                read_requests(self.root, CONTEXT)
        path.unlink()
        path.symlink_to(self.root / "missing")
        with self.assertRaises(ValueError):
            read_requests(self.root, CONTEXT)
        path.unlink()
        os.mkfifo(path)
        with self.assertRaises(ValueError):
            read_requests(self.root, CONTEXT)
