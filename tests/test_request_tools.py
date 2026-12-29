"""ターン内の MCP 提案と、bot 側の独立した再検査。"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src import figures
from src.request_tools import NAMES, read_requests

SCHEDULE = {"task": "公開論文を調べる", "cron": "0 9 * * 1-5"}
IMPROVEMENT = {"kind": "instruction", "reason": "結果をすぐ比べたい", "instruction": "比較には短い表を添える。"}
JOB = {**SCHEDULE, "id": "job1", "timezone": "UTC", "lead_minutes": 10, "active": True}
CONTEXT = {"improvements": True, "experiments": True, "jobs": [JOB], "timezone": "Asia/Tokyo"}
METRICS = {
    f"m{i}": {"name": f"series{i}", "unit": "%" if i != 7 else "s", "count": 2 if i <= 7 else 1}
    for i in range(1, 10)
}
REPORT = {"report": True, "experiments": True, "metrics": METRICS}
PAPER = {"venue": "IEEE/ACM", "width_mm": 85, "font_pt": 8.5}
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
        self.assertEqual(set(schemas), set(NAMES) - {
            "plot_metrics", "read_metrics", "prepare_paper_figure", "view_figure", "attach_figure",
            "manage_notion", "find_notion_targets", "notion_schema", "search_notion", "read_notion", "add_notion_page", "propose_notion_change",
        })
        # 変更時にクライアントが新規登録用の既定値を補わないようにする。
        for field in "timezone", "lead_minutes":
            self.assertNotIn("default", schemas["schedule_task"]["properties"][field])
        self.assertIn("kind", schemas["propose_improvement"]["required"])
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

    def test_thread_watch_only_takes_a_boolean_in_the_current_conversation(self):
        stop = call("set_thread_watch", enabled=False)
        invalid = [call("set_thread_watch", enabled=1), call("set_thread_watch", enabled=True, thread="C2:1.1")]
        for reply in self.run_stdio(*invalid):
            self.assertEqual(reply["error"]["code"], -32602)
        self.assertEqual(self.run_stdio(stop, context=REPORT)[0]["error"]["code"], -32602)
        self.assertFalse(self.run_stdio(stop)[0]["result"]["isError"])
        self.assertEqual(read_requests(self.root, CONTEXT), [stop["params"]])
        with self.assertRaises(ValueError):
            read_requests(self.root, REPORT)

    def test_improvement_kind_is_checked_by_both_tool_and_host(self):
        args = {"reason": "表の比較に時間がかかる", "instruction": "並べ替えボタンを追加する。"}
        invalid = [call("propose_improvement", **args), call("propose_improvement", kind="other", **args)]
        for reply in self.run_stdio(*invalid):
            self.assertEqual(reply["error"]["code"], -32602)
        self.assertEqual(read_requests(self.root, CONTEXT), [])
        for request in invalid:
            (self.root / "improvement.json").write_text(json.dumps(request["params"]))
            with self.assertRaises(ValueError):
                read_requests(self.root, CONTEXT)

    def test_new_servers_cannot_overwrite_existing_proposals(self):
        first = call("manage_task", job_id="job1", action="pause")
        self.run_stdio(first, call("propose_improvement", **IMPROVEMENT))
        again = self.run_stdio(call("schedule_task", **SCHEDULE), call("manage_task", job_id="job1", action="delete"),
                               call("propose_improvement", kind="code", reason="別の理由", instruction="並べ替えボタンを追加する。"))
        for reply in again:
            self.assertTrue(reply["result"]["isError"])
        self.assertEqual(read_requests(self.root, CONTEXT), [
            {"name": "propose_improvement", "arguments": IMPROVEMENT}, first["params"],
        ])

    def test_only_interactive_experiments_accept_an_optional_boolean_for_the_answer(self):
        args = dict(title="条件を比較", command="python run.py", gpu_index=-1)
        invalid, accepted = self.run_stdio(call("propose_experiment", **args, include_answer="false"),
                                           call("propose_experiment", **args, include_answer=True))
        self.assertEqual(invalid["error"]["code"], -32602)
        self.assertFalse(accepted["result"]["isError"])
        self.assertTrue(read_requests(self.root, CONTEXT)[0]["arguments"]["include_answer"])
        with self.assertRaises(ValueError):
            read_requests(self.root, REPORT)

    def test_optional_experiment_estimate_is_a_bounded_number_of_whole_seconds(self):
        args = dict(title="条件を比較", command="python run.py", gpu_index=-1)
        requests = [call("propose_experiment", **args, estimated_seconds=n) for n in (True, 0, 1.5, 31536001, 600)]
        *invalid, accepted = self.run_stdio(*requests)
        for reply in invalid:
            self.assertEqual(reply["error"]["code"], -32602)
        self.assertFalse(accepted["result"]["isError"])
        for context in (CONTEXT, REPORT):
            self.assertEqual(read_requests(self.root, context), [requests[-1]["params"]])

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

    def test_figure_guide_only_reads_packaged_japanese_topics(self):
        for context in (CONTEXT, REPORT):
            *guides, denied = self.run_stdio(*(call("read_figure_guide", topic=t) for t in figures.GUIDES),
                                           call("read_figure_guide", topic="../unsafe"), context=context)
            for topic, reply in zip(figures.GUIDES, guides, strict=True):
                self.assertEqual(reply["result"]["content"][0]["text"], figures.instructions(topic))
            self.assertEqual(denied["error"]["code"], -32602)
            self.assertEqual(read_requests(self.root, context), [])

    def test_report_cannot_choose_a_slack_target_or_search(self):
        invalid = [call("read_thread", **args) for args in (
            {"thread": "C1:100.2"}, {"channel": "C2"}, {"user": "U2"}, {"after": "1" * 25},
        )]
        for reply in self.run_stdio(*invalid, call("search_slack", query="比較"), context=REPORT):
            self.assertEqual(reply["error"]["code"], -32602)

    def test_read_metrics_is_report_only_and_never_accepts_a_thread_or_path(self):
        denied, = self.run_stdio(call("read_metrics"))
        self.assertEqual(denied["error"]["code"], -32602)
        invalid = [call("read_metrics", **args) for args in (
            {"thread": "C2:100.3"}, {"file": "/tmp/other.db"}, {"after_line": -1},
            {"limit": True}, {"limit": 0}, {"limit": 101},
        )]
        for reply in self.run_stdio(*invalid, context=REPORT):
            self.assertEqual(reply["error"]["code"], -32602)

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

    def test_figure_tools_only_available_in_matching_context(self):
        plot = call("plot_metrics", kind="dot", metrics=["m1"])
        paper = call("prepare_paper_figure", **PAPER)
        for context, denied in (({**CONTEXT, "metrics": METRICS}, [plot, paper]),
                                ({**REPORT, "metrics": {}}, [plot, paper]),
                                ({**CONTEXT, "paper": True, "experiments": False}, [plot, paper]),
                                ({**REPORT, "paper": True}, [paper])):
            listing, *results = self.run_stdio(LIST, *denied, context=context)
            for request, reply in zip(denied, results, strict=True):
                self.assertNotIn(request["params"]["name"], [t["name"] for t in listing["result"]["tools"]])
                self.assertEqual(reply["error"]["code"], -32602)

    def test_paper_requires_venue_and_dimensions_only(self):
        context = {**CONTEXT, "paper": True}
        invalid = [call("prepare_paper_figure", **{k: v for k, v in PAPER.items() if k != key}) for key in PAPER]
        for bad in ({"venue": ""}, {"venue": "x" * 81}, {"venue": "A\nB"}, {"venue": "<@U1>"},
                    {"venue": "/tmp/image"}, {"width_mm": 44.9}, {"width_mm": 251}, {"width_mm": "85"},
                    {"font_pt": 5.9}, {"font_pt": 16.1}, {"font_pt": True}, {"font_pt": float("nan")},
                    {"path": "plot.pdf"}, {"values": [10]}):
            invalid.append(call("prepare_paper_figure", **{**PAPER, **bad}))
        paper = call("prepare_paper_figure", **PAPER)
        listing, *denied, accepted = self.run_stdio(LIST, *invalid, paper, context=context)
        names = [tool["name"] for tool in listing["result"]["tools"]]
        self.assertIn("prepare_paper_figure", names)
        self.assertNotIn("plot_metrics", names)
        for reply in denied:
            self.assertEqual(reply["error"]["code"], -32602)
        self.assertFalse(accepted["result"]["isError"])
        self.assertEqual(read_requests(self.root, context), [paper["params"]])
        with self.assertLogs("src.request_tools", level="WARNING"):
            self.assertEqual(read_requests(self.root, CONTEXT), [])

    def test_update_existing_task_preserves_explicit_settings_and_rechecks_job_id(self):
        update = call("schedule_task", **SCHEDULE, job_id="job1", timezone="UTC", lead_minutes=10)
        self.run_stdio(update)
        self.assertEqual(read_requests(self.root, CONTEXT), [update["params"]])
        with self.assertRaises(ValueError):
            read_requests(self.root, {**CONTEXT, "jobs": []})

    def test_schedule_pending_is_listed_separately_and_can_be_edited(self):
        pending = {**SCHEDULE, "timezone": "UTC", "lead_minutes": 15, "model": "opus", "effort": "high"}
        context = {**CONTEXT, "pending_schedule": pending}
        listing, result = self.run_stdio(call("list_tasks"), call("schedule_task", cron="0 7 * * *", lead_minutes=0),
                                         context=context)
        self.assertEqual(json.loads(listing["result"]["content"][0]["text"]), [JOB, {"pending": True, **pending}])
        self.assertFalse(result["result"]["isError"])
        self.assertEqual(read_requests(self.root, context)[0]["arguments"],
                         {**pending, "cron": "0 7 * * *", "lead_minutes": 0})

    def test_schedule_time_alone_requires_a_pending_proposal_or_job_id(self):
        denied, = self.run_stdio(call("schedule_task", cron="0 7 * * *"))
        self.assertEqual(denied["error"]["code"], -32602)
        self.run_stdio(call("schedule_task", cron="0 7 * * *", job_id="job1"))
        self.assertEqual(read_requests(self.root, CONTEXT)[0]["arguments"],
                         {"job_id": "job1", "task": JOB["task"], "cron": "0 7 * * *",
                          "timezone": "UTC", "lead_minutes": 10})

    def test_schedule_rewording_the_pending_proposal_keeps_its_settings(self):
        pending = {**SCHEDULE, "timezone": "UTC", "lead_minutes": 15, "model": "opus", "effort": "high"}
        context = {**CONTEXT, "pending_schedule": pending}
        args = {"revise_pending": True, "task": "論文を3本要約する", "cron": "0 7 * * *"}
        self.run_stdio(call("schedule_task", **args), context=context)
        self.assertEqual(read_requests(self.root, context)[0]["arguments"], {**pending, **args})

    def test_schedule_new_or_different_job_skips_pending_settings(self):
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

    def test_default_effort_can_be_proposed_without_a_model(self):
        proposal = call("propose_default_model", effort="high")
        for disabled in ("experiments", "improvements"):
            response, = self.run_stdio(proposal, context={**CONTEXT, disabled: False})
            self.assertIn("error", response)
        *denied, accepted = self.run_stdio(
            call("propose_default_model"), call("propose_default_model", include_answer=True),
            call("propose_default_model", effort="bogus"), call("propose_default_model", channel="C2", effort="low"),
            proposal)
        self.assertTrue(all("error" in row for row in denied))
        self.assertFalse(accepted["result"]["isError"])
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
