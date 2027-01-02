"""ターン内の MCP 提案と、bot 側の独立した再検査。"""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import request_tools, skills
from src.request_tools import read_requests

SCHEDULE = {"task": "公開論文を調べる", "cron": "0 9 * * 1-5"}
IMPROVEMENT = {"kind": "instruction", "reason": "結果をすぐ比べたい", "instruction": "比較には短い表を添える。"}
JOB = {**SCHEDULE, "id": "job1", "timezone": "UTC", "lead_minutes": 10, "active": True}
CONTEXT = {"improvements": True, "research": True, "experiments": True, "jobs": [JOB], "timezone": "Asia/Tokyo"}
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
        with (patch.object(sys, "argv", ["request_tools", str(self.root)]), patch.object(os, "environ", {}),
              patch.object(sys, "stdin", io.StringIO("\n".join(lines) + "\n")),
              patch.object(sys, "stdout", io.StringIO()) as output):
            request_tools.main()
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def test_research_guide_serves_only_the_topics_available_in_this_context(self):
        invalid, details, main, setup = self.run_stdio(*(
            call("read_research_guide", topic=topic)
            for topic in ("../../config/.env", "literature-review/references/search.md", "literature-review", "experiment-setup")
        ))
        self.assertIn("実験を提案する前", main["result"]["content"][0]["text"])
        self.assertIn("返信時の確認", main["result"]["content"][0]["text"])
        self.assertNotIn("返信時の確認", setup["result"]["content"][0]["text"])
        self.assertNotIn("返信時の確認", details["result"]["content"][0]["text"])
        self.assertIn("PRISMA", details["result"]["content"][0]["text"])
        for name in ("METRIC", "AGENT_EXPERIMENT_DIR", "RESEARCH_FIGURE_DIR"):
            self.assertIn(name, setup["result"]["content"][0]["text"])
        self.assertIn("error", invalid)
        self.assertIn("experiment-setup", skills.guides({"report": True, "experiments": True}))
        for context in (CONTEXT, {"report": True}, {**CONTEXT, "experiments": False}):
            files = skills.guides(context, "research-evaluation")
            self.assertIn("research-evaluation", files)
            for name in ("design", "evidence"):
                self.assertIn(f"research-evaluation/references/{name}.md", files)
        for context in ({"admin": True}, {"scheduled_research": True}, {"nightly_metrics": True}):
            self.assertNotIn("research-evaluation", skills.guides(context))
        for context in ({"scheduled_research": True}, {**CONTEXT, "experiments": False}, {"report": True}):
            denied, = self.run_stdio(call("read_research_guide", topic="experiment-setup"), context=context)
            self.assertIn("error", denied)

    def test_slide_export_requires_the_standard_layout_unless_another_is_requested(self):
        guide, = self.run_stdio(call("read_research_guide", topic="slides/assets/layout.md"))
        assets = skills.ROOT / "slides" / "assets"
        self.assertIn(str(assets), guide["result"]["content"][0]["text"])
        draft, output = self.root / "draft.html", self.root / "slides.html"
        command = [sys.executable, assets.parent / "scripts/embed_font.py", draft, output]
        draft.write_text("<html><head></head><body><article><section>発表</section></article></body></html>")
        rejected = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("lab-seminar", rejected.stderr)
        self.assertFalse(output.exists())
        subprocess.run([*command, "--custom-template"], check=True)
        self.assertTrue(output.exists())
        output.unlink()
        draft.write_text((assets / "template.html").read_text())
        subprocess.run(command, check=True)
        self.assertIn('id="slide-fonts"', output.read_text())

    def test_reference_section_keeps_context_and_falls_back_to_the_complete_guide(self):
        topic = "scientific-figures/references/relationships.md"

        def read(section):
            reply, = self.run_stdio(call("read_research_guide", topic=topic, section=section))
            return reply["result"]["content"][0]["text"]

        full = skills.read(skills.guides(CONTEXT), topic)
        excerpt = read("折れ線図")
        self.assertTrue(excerpt.startswith(full.partition("## ")[0]))
        self.assertIn("## 折れ線図", excerpt)
        self.assertIn("### しきい値", excerpt)
        self.assertIn("散布図", excerpt)
        self.assertNotIn("## 散布図", excerpt)
        self.assertLess(len(excerpt), len(full) // 2)
        for section in ("図", "存在しない節"):
            self.assertEqual(read(section), full)
        code = "## 手順\n```python\n## 例\nprint(1)\n```"
        self.assertEqual(skills._section(code, "手順"), code)

    def test_new_skill_is_discovered_on_the_next_turn_without_granting_tools_or_file_access(self):
        folder = self.root / "seminar"
        self.enterContext(patch.object(skills, "ROOT", self.root))
        self.assertNotIn("seminar", skills.instructions(CONTEXT))
        tools = request_tools._tools({"scheduled_research": True})
        self.assertEqual([tool["name"] for tool in tools], ["read_paper_history"])
        self.assertNotIn("literature-review", str(tools))
        refs = folder / "references"
        refs.mkdir(parents=True)
        source = folder / "SKILL.md"
        source.write_text("---\nname: seminar\ndescription: ゼミの資料を準備する。\n---\n当番表を確認。")
        (refs / "schedule.md").write_text("金曜日")
        (refs / "link.md").symlink_to(source)
        for context in (CONTEXT, {"admin": True, "timezone": "UTC"}, {"scheduled_research": True}):
            hint = skills.instructions(context)
            self.assertIn("seminar", hint)
            self.assertNotIn("当番表", hint)
            guides = skills.guides(context)
            guide = skills.read(guides, "seminar")
            self.assertIn("当番表を確認。", guide)
            self.assertIn("seminar/references/schedule.md", guide)
            self.assertNotIn("schedule.md", str(request_tools._tools(context)))
            self.assertEqual(skills.read(guides, "seminar/references/schedule.md"), "金曜日")
            self.assertNotIn("seminar/references/link.md", skills.guides(context))
        for context in ({"report": True}, {"nightly_metrics": {}}, {"notion": {"a" * 32: {"write": False}}},
                        {**CONTEXT, "experiments": False, "research": False}):
            self.assertNotIn("seminar", skills.instructions(context))
            with self.assertRaises(ValueError):
                request_tools._call(self.root, context, "read_research_guide", {"topic": "seminar"})
        schemas = request_tools._schemas(request_tools._tools(CONTEXT))
        with patch.object(skills, "guides", wraps=skills.guides) as lookup:
            request_tools._call(self.root, {**CONTEXT, "jobs": []}, "list_tasks", {}, schemas=schemas)
            lookup.assert_not_called()
            request_tools._call(self.root, CONTEXT, "read_research_guide", {"topic": "seminar"}, schemas=schemas)
            lookup.assert_called_once()
        source.write_text("---\nname: invalid\n---\n")
        with self.assertLogs("src.skills", "WARNING"):
            with self.assertRaises(ValueError):
                request_tools._call(self.root, CONTEXT, "read_research_guide", {"topic": "seminar"}, schemas=schemas)
            self.assertNotIn("seminar", skills.instructions(CONTEXT))

    def test_report_can_read_guide_and_measurements_but_only_propose_a_followup_without_results(self):
        args = {"title": "条件を比較", "command": "python run.py", "gpu_index": 0,
                "start_message": "集計を含めて{eta}に報告します。", "report_seconds": 120}
        context = {"report": True, "experiments": True}
        listing, denied, invalid, bad_command, bad_device, proposal = self.run_stdio(
            LIST, call("schedule_task", **SCHEDULE), call("propose_experiment", **{**args, "gpu_index": True}),
            call("propose_experiment", **{**args, "command": "python -c pass"}),
            call("propose_experiment", **{**args, "command": "python run.py --device cpu"}),
            call("propose_experiment", **args), context=context)
        self.assertEqual({t["name"] for t in listing["result"]["tools"]},
                         {"read_research_guide", "propose_experiment", "read_metrics", "read_thread",
                          "read_experiment_timings"})
        with self.assertRaises(ValueError):
            request_tools._call(self.root, context, "read_metrics", {"thread_key": "C1:100.1"})
        report = dict(context, research=True, experiments=False)
        tools = {t["name"] for t in request_tools._tools(report)}
        self.assertTrue({"search_experiments", "read_metrics", "search_slack", "read_thread"} <= tools)
        self.assertNotIn("propose_experiment", tools)
        self.assertIn("error", denied)
        self.assertIn("error", invalid)
        self.assertIn("python -m", bad_command["error"]["message"])
        self.assertIn("GPU", bad_device["error"]["message"])
        self.assertFalse(proposal["result"]["isError"])
        self.assertEqual(read_requests(self.root, context), [{"name": "propose_experiment", "arguments": args}])
        for message in ("まもなく報告", "{eta}と{eta}", "<!channel> {eta}", "連絡先 lab@example.org {eta}"):
            with self.subTest(message=message), self.assertRaises(ValueError):
                request_tools._call(self.root, context, "propose_experiment", {**args, "start_message": message})
        with self.assertRaises(ValueError):
            read_requests(self.root, {**CONTEXT, "experiments": False})

    def test_only_the_live_report_can_prepare_and_select_a_preview(self):
        context = {"report": True, "experiments": True, "metrics": {"m1": {"name": "time", "unit": "s", "count": 2}}}
        render = call("render_figure", code="ax = fig.subplots()\nax.plot(metrics['m1']['values'])")
        attach = call("attach_figure", id="unknown")
        experiment = call("propose_experiment", title="次の比較", command="python run.py", gpu_index=-1,
                          start_message="初めて使う機器なので、まだ所要時間は分かりません。")
        # 未接続の MCP や CLI が直接書いたファイルだけでは、図の送信を確定できない。
        listing, preview, choice, proposal = self.run_stdio(LIST, render, attach, experiment, context=context)
        names = {tool["name"] for tool in listing["result"]["tools"]}
        self.assertTrue({"render_figure", "attach_figure"} <= names)
        self.assertNotIn("plot_metrics", names)
        self.assertTrue(preview["result"]["isError"])
        self.assertTrue(choice["result"]["isError"])
        self.assertFalse(proposal["result"]["isError"])
        self.assertFalse((self.root / "figure.json").exists())
        (self.root / "figure.json").write_text(json.dumps(attach["params"]))
        with self.assertLogs("src.request_tools", level="WARNING"):
            self.assertEqual(read_requests(self.root, context), [experiment["params"]])
        for reply in self.run_stdio(render, attach):
            self.assertEqual(reply["error"]["code"], -32602)

    def test_shared_memory_and_other_proposals_keep_the_first_in_either_order(self):
        context = dict(CONTEXT, memory=True)
        share = call("manage_memory", kind="share", text="ゼミは金曜")
        experiment = call("propose_experiment", title="比較", command="python run.py", gpu_index=-1,
                          start_message="計算時間はまだ分かりません。")
        for other in (experiment, call("schedule_task", **SCHEDULE)):
            for first, second in ((share, other), (other, share)):
                with self.subTest(first=first, second=second), tempfile.TemporaryDirectory() as root:
                    self.root = Path(root)
                    accepted, rejected = self.run_stdio(first, second, context=context)
                    self.assertFalse(accepted["result"]["isError"])
                    self.assertTrue(rejected["result"]["isError"])
                    saved, = read_requests(self.root, context)
                    self.assertEqual(saved["name"], first["params"]["name"])

    def test_schedule_new_or_different_job_skips_pending_settings(self):
        listing, denied = self.run_stdio(LIST, call("manage_task", action="pause", job_id="job1"),
                                         context={**CONTEXT, "jobs": []})
        tools = {tool["name"]: tool["inputSchema"]["properties"] for tool in listing["result"]["tools"]}
        self.assertIn("list_tasks", tools)
        self.assertNotIn("manage_task", tools)
        self.assertNotIn("job_id", tools["schedule_task"])
        self.assertIn("error", denied)
        pending = {**SCHEDULE, "timezone": "Europe/Paris", "lead_minutes": 15, "model": "opus", "effort": "high"}
        context = {**CONTEXT, "jobs": [{**JOB, "notion": ""}], "pending_schedule": pending}
        for change, timezone, lead in [
            ({"task": "別の集計", "revise_pending": False}, "Asia/Tokyo", 0), ({"revise_pending": False}, "Asia/Tokyo", 0),
            ({"job_id": "job1"}, "UTC", 10),
        ]:
            with self.subTest(change=change):
                args = {**SCHEDULE, **change}
                self.run_stdio(call("schedule_task", **args), context=context)
                self.assertEqual(read_requests(self.root, context)[0]["arguments"],
                                 {**args, "timezone": timezone, "lead_minutes": lead})
                (self.root / "schedule.json").unlink()
        invalid = [
            call("schedule_task", **SCHEDULE, job_id="job1", revise_pending=True),
            call("schedule_task", task="別の集計", revise_pending=False),
            call("schedule_task", cron="0 6 * * *", revise_pending=False),
            call("schedule_task", job_id="job1"),
            call("schedule_task"),
        ]
        for denied in self.run_stdio(*invalid, context=context):
            self.assertEqual(denied["error"]["code"], -32602)
        self.assertFalse((self.root / "schedule.json").exists())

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
                        {"reason": "https://example.org/"}, {"instruction": "<@U12345678>"}, {"instruction": 1},
                        {"requester": "U42"}, {"owner": "U42"}, {"include_answer": "false"}):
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
