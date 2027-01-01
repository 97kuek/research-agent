"""実行単位の明細、累計からの差分と記録内容を確かめる。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bot_case import threadstate
from src import reply_records, usage_report
from src.usage import Usage, summary, thread_usage


class UsageTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(threadstate, "THREADS_FILE", root / "runtime" / "threads.sqlite3"))
        self.path = threadstate.THREADS_FILE.with_name("usage.jsonl")

    def records(self):
        return [json.loads(line) for line in self.path.read_text().splitlines()]

    def test_summary_uses_the_recorded_total_and_only_known_model_names(self):
        self.assertEqual(summary("gpt-6.2-sol", "medium", 141.9, 1_470_000), "2m 21s / Sol 6.2 (medium) / 1.47M tokens")
        self.assertEqual(summary("claude-opus-4-8", "high", 7, 12_345), "7s / Opus 4.8 (high) / 12.3K tokens")
        self.assertEqual(summary("<@U123>", "private", 1, None), "1s / モデル未取得 / トークン数未取得")

    def codex(self, incoming, cached, outgoing, session="session-a", resume=None, task="normal"):
        usage = Usage("thread", "sol", "medium", resume, task=task)
        usage.on_event({"type": "thread.started", "session_id": session})
        usage.on_event({"type": "turn.completed", "usage": {
            "input_tokens": incoming, "cached_input_tokens": cached, "output_tokens": outgoing,
            "reasoning_output_tokens": outgoing // 2, "cache_write_input_tokens": incoming // 10,
        }})
        return usage.finish(False)

    def test_claude_counts_result_once_and_excludes_the_conversation(self):
        usage = Usage("C123:9876543210.123456", "opus", "high", "previous")
        counts = {"input_tokens": 42, "output_tokens": 31, "cache_creation_input_tokens": 8, "cache_read_input_tokens": 100}
        usage.on_event({"type": "system", "subtype": "init", "model": "claude-opus-4-8"})
        usage.on_event({"type": "assistant", "message": {"usage": counts, "text": "private prompt"}})
        usage.on_event({"type": "result", "result": "private response", "usage": counts,
                        "modelUsage": {"claude-opus-4-8": {"inputTokens": 1_000_000}}})
        self.assertIsNone(usage.finish(True))
        self.assertIn("Opus 4.8 (high) / 181 tokens", usage.footer)
        record, = self.records()
        self.assertEqual(record["total_tokens"], 181)
        self.assertEqual((record["input_tokens"], record["output_tokens"], record["cache_tokens"]), (50, 31, 100))
        self.assertFalse(record["success"])
        self.assertEqual(record["channel"], "C123")
        self.assertFalse(record["weekly"])
        self.assertNotIn("9876543210.123456", self.path.read_text())
        self.assertNotIn("private", self.path.read_text())

    def test_only_this_codex_turn_counts_and_feedback_has_its_own_baseline(self):
        self.codex(10_000, 6_000, 300)
        self.codex(900, 150, 21, session="b", task="feedback")
        self.codex(15_000, 9_000, 400, resume="session-a")
        self.codex(1000, 200, 31, session="b", resume="b", task="feedback")
        records = self.records()
        self.assertNotIn("session-a", str(records))
        self.assertNotIn("thread", str(records))
        self.assertEqual([r["total_tokens"] for r in records], [10_300, 921, 5_100, 110])
        self.assertEqual([(r["input_tokens"], r["output_tokens"], r["cache_tokens"]) for r in records[-2:]],
                         [(2_000, 100, 3_000), (50, 10, 50)])

    def test_only_a_manual_weekly_report_advances_the_conversation_baseline(self):
        self.codex(100, 50, 5)
        self.codex(120, 55, 7, resume="session-a", task="weekly")
        self.codex(40, 10, 6, session="scheduled", task="scheduled_weekly")
        self.codex(130, 60, 8, resume="session-a")
        _, manual, scheduled, answer = self.records()
        self.assertEqual([r["total_tokens"] for r in (manual, scheduled, answer)], [22, 46, 11])
        self.assertTrue(manual["weekly"] and scheduled["weekly"])
        self.assertFalse(manual["scheduled"])
        self.assertTrue(scheduled["scheduled"])

    def test_skill_runs_share_one_reply_and_leave_codex_session_totals_alone(self):
        key = "C1:100.1"
        threadstate.update(key, codex_usage=dict(session="previous", input_tokens=50, output_tokens=2, cache_tokens=50))
        usage = Usage(key, "sol", "medium", "previous")
        usage.start_attempt()
        child = usage.for_skill("scientific-figures", "opus", "high")
        child.start_attempt()
        child.on_event({"type": "system", "subtype": "init", "model": "claude-opus-4-8"})
        child.on_event({"type": "result", "num_turns": 6, "usage": {"input_tokens": 4, "output_tokens": 2,
                        "cache_read_input_tokens": 3, "cache_creation_input_tokens": 1}})
        child.finish(False)
        for name, incoming in (("slides", 18), ("literature-review", 9)):
            child = usage.for_skill(name, "sol", "high")
            child.on_event({"type": "thread.started", "session_id": "temporary"})
            if name == "literature-review":
                child.on_event({"type": "item.completed", "item": {"type": "web_search", "query": "private"}})
            child.on_event({"type": "turn.completed", "usage": {
                "input_tokens": incoming, "cached_input_tokens": 5, "output_tokens": 3}})
            child.finish(False)
        self.assertFalse(self.path.exists())
        self.assertEqual(threadstate.get(key)["codex_usage"]["session"], "previous")
        usage.on_event({"type": "item.completed", "item": {"type": "mcp_tool_call", "arguments": "private"}})
        usage.on_event({"type": "turn.completed", "usage": {
            "input_tokens": 120, "cached_input_tokens": 60, "output_tokens": 5}})
        usage.finish(False)
        record, = self.records()
        self.assertEqual(record["main_tokens"]["total_tokens"], 23)
        self.assertEqual(record["total_tokens"], 66)
        self.assertIn("Sol 6.2 (medium) + Opus 4.8 (high) + Sol 6.2 (high) / 66 tokens", usage.footer)
        self.assertEqual(threadstate.get(key)["codex_usage"]["input_tokens"], 60)
        reply_records.register("C1", "100.1", "102.2", usage.reply_id)
        answer, = json.loads(thread_usage(key))["replies"]
        expected = [("scientific-figures", 10), ("slides", 21), ("literature-review", 12)]
        self.assertNotIn("private", self.path.read_text())
        self.assertEqual(answer["mcp_tool_call"], 1)
        self.assertEqual(answer["skills"][0]["claude_turns"], 6)
        self.assertEqual([s["web_search"] for s in answer["skills"][1:]], [0, 1])
        self.assertEqual([(s["skill"], s["total_tokens"]) for s in answer["skills"]], expected)
        self.assertEqual(usage_report.weekly_models(self.path.parent, "C1", 0, float("inf")),
                         [("claude-opus-4-8", 1), ("gpt-6.2-sol", 1)])
        report = usage_report.report(self.path.parent)
        self.assertEqual(report.count("Slack 本文の投稿確認"), 1)
        self.assertTrue(report.startswith("実行 4件"))
        self.assertIn("トークン 23（", report)
        for name, total in expected:
            section = report.partition(f"スキル {name} / ")[2].partition("\nスキル ")[0]
            self.assertIn("成功 1/1件", section)
            self.assertIn(f"トークン {total}（", section)

    def test_unknown_skill_usage_preserves_measured_main_tokens_only_in_breakdown(self):
        usage = Usage("thread", "opus", "medium")
        child = usage.for_skill("literature-review", "sol", "high")
        child.failed(TimeoutError("private"))
        child.finish(True)
        usage.on_event({"type": "result", "usage": {"input_tokens": 4, "output_tokens": 2,
                        "cache_read_input_tokens": 3, "cache_creation_input_tokens": 1}})
        usage.finish(False)
        record, = self.records()
        self.assertEqual((record["total_tokens"], record["tokens_missing"]), (None, "partial_skill"))
        self.assertEqual(record["main_tokens"]["total_tokens"], 10)
        self.assertEqual(record["skills"][0]["failure"], "timeout")
        self.assertTrue(usage.footer.endswith("トークン数未取得"))
        self.assertNotIn("private", str(record))

    def test_retries_accumulate_measured_claude_calls_but_never_estimate_missing_usage(self):
        event = {"type": "result", "usage": {"input_tokens": 4, "output_tokens": 2,
                 "cache_read_input_tokens": 3, "cache_creation_input_tokens": 1}}
        for measured in (True, False):
            usage = Usage("thread", "sonnet", "medium")
            usage.start_attempt()
            if measured:
                usage.on_event(event)
            usage.start_attempt()
            usage.on_event(event)
            usage.finish(False)
            self.assertTrue(usage.footer.endswith("20 tokens" if measured else "トークン数未取得"))
        known, partial = self.records()
        self.assertEqual((known["total_tokens"], known["attempts"]), (20, 2))
        self.assertEqual((partial["total_tokens"], partial["tokens_missing"]), (None, "partial_retry"))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_incomplete_codex_retry_updates_the_baseline_without_reporting_a_partial_total(self):
        usage = Usage("thread", "sol", "medium")
        usage.start_attempt()
        usage.on_event({"type": "thread.started", "thread_id": "session-a"})
        usage.failed(TimeoutError("private"))
        usage.start_attempt()
        usage.on_event({"type": "turn.completed", "usage": {
            "input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 10}})
        usage.finish(False)
        self.codex(105, 82, 11, resume="session-a")
        first, second = self.records()
        self.assertIsNone(first["total_tokens"])
        self.assertEqual(second["total_tokens"], 6)
        self.assertEqual((first["attempts"], first["timeouts"], first["failure"]), (2, 1, None))
        self.assertNotIn("private", self.path.read_text())

    def test_on_demand_only_includes_answers_delivered_in_this_thread(self):
        key = "C1:100.1"
        for i, (channel, thread) in enumerate([("C1", None), ("C1", "100.1"), ("C1", "100.1"),
                                               ("C2", "100.1"), ("C1", "100.2"), ("C1", "100.1")]):
            task = "scheduled" if not thread else "experiment" if i == 1 else "normal"
            usage = Usage("scheduled:task" if not thread else f"{channel}:{thread}", "opus", "high",
                          task=task, channel=channel)
            if i:
                usage.on_event({"type": "result", "usage": {"input_tokens": i, "output_tokens": 2,
                                "cache_read_input_tokens": 3, "cache_creation_input_tokens": 1}})
            usage.finish(False)
            if i != 5:
                reply_records.register(channel, thread, f"10{i}.1", usage.reply_id)
        result = json.loads(thread_usage(key))
        self.assertEqual([r["task"] for r in result["replies"]], ["normal", "experiment", "scheduled"])
        self.assertEqual([r["total_tokens"] for r in result["replies"]], [8, 7, None])
        latest = result["replies"][0]
        self.assertEqual(latest["message_ts"], "102.1")
        self.assertEqual(latest["model"], self.records()[2]["model"])
        self.assertEqual(latest["effort"], "high")
        self.assertNotIn("reply_id", str(result))
        self.assertNotIn("channel", str(result))
