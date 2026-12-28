"""ターン内の MCP 提案と、bot 側の独立した再検査。"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src.request_tools import NAMES, read_requests

SCHEDULE = {"task": "公開論文を調べる", "cron": "0 9 * * 1-5"}
IMPROVEMENT = {"reason": "結果をすぐ比べたい", "instruction": "比較には短い表を添える。"}
JOB = {**SCHEDULE, "id": "job1", "timezone": "UTC", "lead_minutes": 10, "active": True}
CONTEXT = {"improvements": True, "experiments": True, "jobs": [JOB], "timezone": "Asia/Tokyo"}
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

    def test_list_and_propose_both_categories_without_applying(self):
        init, listing, jobs, proposal, schedule, after = self.run_stdio(
            {"method": "initialize"}, LIST, {"method": "tools/call", "params": {"name": "list_tasks"}},
            call("propose_improvement", **IMPROVEMENT), call("schedule_task", **SCHEDULE), call("list_tasks"),
        )
        self.assertEqual(init["result"]["serverInfo"]["name"], "requests")
        schemas = {tool["name"]: tool["inputSchema"] for tool in listing["result"]["tools"]}
        self.assertEqual(tuple(schemas), NAMES)
        self.assertEqual(schemas["schedule_task"]["properties"]["timezone"]["default"], CONTEXT["timezone"])
        for reply in jobs, after:
            self.assertEqual(json.loads(reply["result"]["content"][0]["text"]), [JOB])
        for reply in proposal, schedule:
            self.assertFalse(reply["result"]["isError"])
            self.assertIn("まだ", reply["result"]["content"][0]["text"])
        self.assertEqual(read_requests(self.root, CONTEXT), [
            {"name": "propose_improvement", "arguments": IMPROVEMENT},
            {"name": "schedule_task", "arguments": {**SCHEDULE, "timezone": CONTEXT["timezone"], "lead_minutes": 0}},
        ])
        for filename in "schedule.json", "improvement.json":
            self.assertEqual((self.root / filename).stat().st_mode & 0o777, 0o600)

    def test_new_servers_cannot_overwrite_existing_proposals(self):
        first = call("manage_task", job_id="job1", action="pause")
        self.run_stdio(first, call("propose_improvement", **IMPROVEMENT))
        again = self.run_stdio(call("schedule_task", **SCHEDULE), call("manage_task", job_id="job1", action="delete"),
                               call("propose_improvement", reason="別の理由", instruction="短くする。"))
        for reply in again:
            self.assertTrue(reply["result"]["isError"])
        self.assertEqual(read_requests(self.root, CONTEXT), [
            {"name": "propose_improvement", "arguments": IMPROVEMENT}, first["params"],
        ])

    def test_experiment_report_can_only_propose_a_followup(self):
        args = {"title": "条件を比較", "command": "python run.py", "gpu_index": 0}
        context = {"report": True, "experiments": True}
        listing, denied, invalid, proposal = self.run_stdio(
            LIST, call("schedule_task", **SCHEDULE), call("propose_experiment", **{**args, "gpu_index": True}),
            call("propose_experiment", **args), context=context)
        self.assertEqual([t["name"] for t in listing["result"]["tools"]], ["propose_experiment"])
        self.assertIn("error", denied)
        self.assertIn("error", invalid)
        self.assertEqual(read_requests(self.root, context), [{"name": "propose_experiment", "arguments": args}])
        with self.assertRaises(ValueError):
            read_requests(self.root, {**CONTEXT, "experiments": False})

    def test_update_existing_task_preserves_explicit_settings_and_rechecks_job_id(self):
        update = call("schedule_task", **SCHEDULE, job_id="job1", timezone="UTC", lead_minutes=10)
        self.run_stdio(update)
        self.assertEqual(read_requests(self.root, CONTEXT), [update["params"]])
        with self.assertRaises(ValueError):
            read_requests(self.root, {**CONTEXT, "jobs": []})

    def test_disabled_improvements_are_hidden_and_rejected(self):
        disabled = {**CONTEXT, "improvements": False}
        proposal = call("propose_improvement", **IMPROVEMENT)
        listing, denied = self.run_stdio(LIST, proposal, context=disabled)
        self.assertNotIn("propose_improvement", [tool["name"] for tool in listing["result"]["tools"]])
        self.assertEqual(denied["error"]["code"], -32602)
        self.assertEqual(read_requests(self.root, CONTEXT), [])
        self.run_stdio(proposal)
        with self.assertRaises(ValueError):
            read_requests(self.root, disabled)

    def test_missing_context_allows_no_writes(self):
        listing, jobs, denied = self.run_stdio(LIST, call("list_tasks"), call("schedule_task", **SCHEDULE), context=None)
        self.assertEqual([tool["name"] for tool in listing["result"]["tools"]], ["list_tasks"])
        self.assertTrue(jobs["result"]["isError"])
        self.assertEqual(denied["error"]["code"], -32602)
        self.assertEqual(read_requests(self.root, CONTEXT), [])

    def test_no_default_change_tool_without_both_admin_and_research(self):
        for disabled in ("experiments", "improvements"):
            response, = self.run_stdio(call("propose_default_model", model="sol"), context={**CONTEXT, disabled: False})
            self.assertIn("error", response)
        proposal = call("propose_default_model", model="gpt-6.3-sol")
        self.run_stdio(proposal)
        self.assertEqual(read_requests(self.root, CONTEXT), [proposal["params"]])

    def test_rejects_invalid_and_private_arguments(self):
        requests = [
            call("run_command", command="true"), call("list_tasks", job_id="job1"),
            call("manage_task", action="pause", job_id="other"), call("manage_task", action="edit", job_id="job1"),
            call("manage_task", action="resume"), call("schedule_task", task="test"),
        ]
        for invalid in ({"task": ""}, {"task": "x" * 801}, {"task": "\0"}, {"cron": "0 9 * * MON"},
                        {"task": "実験\u202e表"}, {"task": "A\rB"}, {"cron": "0\n9 * * *"},
                        {"cron": "0 9"}, {"cron": "1" * 101}, {"timezone": "a" * 65}, {"lead_minutes": False},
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

    def test_multiline_task_is_displayed_and_saved_verbatim(self):
        task = "実験 A　条件別の件数を集計する。\n実験 B　差を表にする。"
        self.run_stdio(call("schedule_task", **{**SCHEDULE, "task": task}))
        self.assertEqual(read_requests(self.root, CONTEXT)[0]["arguments"]["task"], task)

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
