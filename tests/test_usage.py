"""実行単位の表示、累計からの差分と記録内容を確かめる。"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS"):
    os.environ.setdefault(name, "test")

from src import threadstate
from src.usage import Usage


class UsageTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(threadstate, "THREADS_FILE", root / "runtime" / "threads.json"))
        self.path = threadstate.THREADS_FILE.with_name("usage.jsonl")

    def records(self):
        return [json.loads(line) for line in self.path.read_text().splitlines()]

    def codex(self, incoming, cached, outgoing, session="session-a", resume=None, feedback=False, *, model="sol"):
        usage = Usage("thread", model, "medium", resume, feedback)
        usage.on_event({"type": "thread.started", "session_id": session})
        usage.on_event({"type": "turn.completed", "usage": {
            "input_tokens": incoming, "cached_input_tokens": cached, "output_tokens": outgoing,
            "reasoning_output_tokens": outgoing // 2, "cache_write_input_tokens": incoming // 10,
        }})
        return usage.finish(False)

    def test_slack_only_shows_the_total(self):
        with patch("src.usage.time.monotonic", side_effect=[10, 18.2]):
            footer = self.codex(12_000, 9_000, 500, model="astra")
        self.assertEqual(footer, "8s / Astra 6.3 (medium) / 12.5K tokens")

    def test_footer_and_log_use_the_same_counts(self):
        with patch("src.usage.time.monotonic", side_effect=[10, 151.32]):
            footer = self.codex(1_462_500, 1_400_000, 3_100)
        self.assertEqual(footer, "2m 21s / Sol 6.2 (medium) / 1.47M tokens")
        record, = self.records()
        self.assertEqual(record["duration_seconds"], 141.32)
        self.assertEqual(record["total_tokens"], 1_465_600)
        self.assertEqual((record["input_tokens"], record["output_tokens"], record["cache_tokens"]),
                         (62_500, 3_100, 1_400_000))
        self.assertEqual(record["model"], "gpt-6.2-sol")
        self.assertTrue(record["success"])
        self.assertNotIn("session-a", self.path.read_text())
        self.assertNotIn("thread", self.path.read_text())

    def test_claude_counts_result_once_and_excludes_the_conversation(self):
        usage = Usage("thread", "opus", "high", "previous", False)
        counts = {"input_tokens": 42, "output_tokens": 31, "cache_creation_input_tokens": 8, "cache_read_input_tokens": 100}
        usage.on_event({"type": "system", "subtype": "init", "model": "claude-opus-4-8"})
        usage.on_event({"type": "assistant", "message": {"usage": counts, "text": "private prompt"}})
        usage.on_event({"type": "result", "result": "private response", "usage": counts,
                        "modelUsage": {"claude-opus-4-8": {"inputTokens": 1_000_000}}})
        self.assertTrue(usage.finish(True).endswith(" / Opus 4.8 (high) / 181 tokens"))
        record, = self.records()
        self.assertEqual(record["total_tokens"], 181)
        self.assertEqual((record["input_tokens"], record["output_tokens"], record["cache_tokens"]), (50, 31, 100))
        self.assertFalse(record["success"])
        self.assertNotIn("private", self.path.read_text())

    def test_claude_version_and_unrecognized_id_come_from_the_actual_run(self):
        for model, name in (("claude-haiku-4-5-20251001", "Haiku 4.5"), ("claude-new-id", "claude-new-id")):
            with self.subTest(model=model):
                usage = Usage("thread", "haiku", "low", None, False)
                usage.on_event({"type": "system", "subtype": "init", "model": model})
                self.assertTrue(usage.finish(False).endswith(f" / {name} (low) / tokens 未取得"))
                self.assertEqual(self.records()[-1]["model"], model)

    def test_only_this_codex_turn_counts_and_feedback_has_its_own_baseline(self):
        self.codex(10_000, 6_000, 300)
        self.codex(900, 150, 21, session="b", feedback=True)
        self.assertTrue(self.codex(15_000, 9_000, 400, resume="session-a").endswith(" / 5.1K tokens"))
        self.assertTrue(self.codex(1000, 200, 31, "b", "b", True).endswith(" / 110 tokens"))
        records = self.records()
        self.assertEqual([r["total_tokens"] for r in records], [10_300, 921, 5_100, 110])
        self.assertEqual([(r["input_tokens"], r["output_tokens"], r["cache_tokens"]) for r in records[-2:]],
                         [(2_000, 100, 3_000), (50, 10, 50)])

    def test_missing_changed_and_decreasing_baselines_are_unknown_then_recover(self):
        self.codex(100, 60, 12, resume="session-a")
        self.codex(16, 7, 5, resume="session-a")
        self.codex(19, 8, 7, resume="session-a")
        self.codex(50, 10, 12, session="b", resume="b")
        self.codex(55, 11, 12, session="b", resume="b")
        self.assertEqual([r["total_tokens"] for r in self.records()], [None, None, 5, None, 5])

    def test_unknown_is_not_zero_or_added_to_the_next_call(self):
        self.assertTrue(self.codex(0, 0, 0).endswith(" / 0 tokens"))
        usage = Usage("thread", "astra", "medium", "session-a", False)
        usage.on_event({"type": "turn.completed", "usage": {"input_tokens": "invalid"}})
        self.assertIn("tokens 未取得", usage.finish(True))
        self.codex(20, 5, 3, resume="session-a")
        self.assertEqual([r["total_tokens"] for r in self.records()], [0, None, None])

    def test_retries_accumulate_measured_claude_calls_but_never_estimate_missing_usage(self):
        event = {"type": "result", "usage": {"input_tokens": 4, "output_tokens": 2,
                 "cache_read_input_tokens": 3, "cache_creation_input_tokens": 1}}
        for measured in (True, False):
            usage = Usage("thread", "sonnet", "medium", None, False)
            usage.start_attempt()
            if measured:
                usage.on_event(event)
            usage.start_attempt()
            usage.on_event(event)
            usage.finish(False)
        known, partial = self.records()
        self.assertEqual((known["total_tokens"], known["attempts"]), (20, 2))
        self.assertEqual((partial["total_tokens"], partial["tokens_missing"]), (None, "partial_retry"))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_incomplete_codex_retry_updates_the_baseline_without_reporting_a_partial_total(self):
        usage = Usage("thread", "sol", "medium", None, False)
        usage.start_attempt()
        usage.on_event({"type": "thread.started", "thread_id": "session-a"})
        usage.failed(TimeoutError("private"))
        usage.start_attempt()
        usage.on_event({"type": "turn.completed", "usage": {
            "input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 10}})
        self.assertIn("未取得", usage.finish(False))
        self.assertIn("6 tokens", self.codex(105, 82, 11, resume="session-a"))
        first = self.records()[0]
        self.assertEqual((first["attempts"], first["timeouts"], first["failure"]), (2, 1, None))
        self.assertNotIn("private", self.path.read_text())

    def test_bad_storage_does_not_stop_the_reply(self):
        self.path.parent.touch()
        with self.assertLogs("src.usage", level="WARNING"):
            self.assertIn("13 tokens", self.codex(10, 5, 3))
            self.assertIn("tokens 未取得", self.codex(12, 6, 4, resume="session-a"))
