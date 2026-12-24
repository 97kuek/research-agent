"""ターンごとのトークンと費用を、ログに 1 行で残す。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from slack_sdk.errors import SlackApiError
from support import AssistantTestCase

from research_agent.application.ports import ModelResult, SessionNotFound
from research_agent.application.usage import RunUsage, Tokens
from research_agent.infrastructure.cli import claude
from research_agent.infrastructure.slack import replies
from research_agent.infrastructure.storage import profiles


def event(kind, **fields):
    return json.dumps({"type": kind, **fields})


class ClaudeUsageTest(unittest.TestCase):
    def test_missing_session_is_only_retried_for_a_failed_resume(self):
        profile = profiles.Profile("default", "指示", "{}", Path.cwd())
        with mock.patch.object(claude, "stream_json", return_value=(1, "No conversation found")):
            with self.assertRaises(SessionNotFound):
                claude.run_claude("依頼", "old", "opus", profile, lambda event: None)
            self.assertTrue(claude.run_claude("依頼", None, "opus", profile, lambda event: None).failed)

    def test_diagnostic_details_are_not_sent_to_slack(self):
        profile = profiles.Profile("default", "指示", "{}", Path.cwd())
        with mock.patch.object(claude, "stream_json", return_value=(1, "private detail")), self.assertLogs("research_agent.infrastructure.cli.process", "WARNING") as logs:
            result = claude.run_claude("依頼", None, "opus", profile, lambda event: None)
        self.assertTrue(result.failed)
        self.assertNotIn("private detail", result.text)
        self.assertNotIn("private detail", str(logs.output))

    def test_cli_failures_give_actionable_guidance(self):
        profile = profiles.Profile("default", "指示", "{}", Path.cwd())
        for error, kind, guidance in (("Invalid API key", "auth", "ログイン"), ("rate limit", "limit", "利用枠"),
                                      ("5-hour limit", "limit", "利用枠"),
                                      ("prompt is too long", "context", "スレッド"), ("unsupported model", "model", "モデル")):
            with self.subTest(kind=kind), mock.patch.object(claude, "stream_json", return_value=(1, error)):
                result = claude.run_claude("依頼", None, "opus", profile, lambda event: None)
                self.assertEqual(result.failure_kind, kind)
                self.assertIn(guidance, result.text)

    def test_structured_limit_is_shared_by_both_claude_roles(self):
        def stream(command, prompt, cwd, env, collect, timeout, **kwargs):
            collect({"type": "assistant", "error": "rate_limit"})
            collect({"type": "result", "is_error": True, "result": "private context length · resets 2:35pm (Asia/Tokyo)"})
            return 1, ""

        events = []
        profile = profiles.Profile("default", "指示", "{}", Path.cwd())
        with mock.patch.object(claude, "stream_json", side_effect=stream):
            result = claude.run_claude("依頼", None, "opus", profile, events.append)
            self.assertEqual(result.failure_kind, "limit")
            self.assertIn("14:35", result.text)
            self.assertNotIn("private", result.text)
            self.assertIsNone(claude.write_without_tools("材料", "指示", "opus", on_event=events.append))
            self.assertEqual(events[-1], {"type": "model_failed", "failure_kind": "limit"})

    def test_only_rejected_rate_limit_marks_a_failed_request(self):
        def stream(command, prompt, cwd, env, collect, timeout, **kwargs):
            collect({"type": "rate_limit_event", "rate_limit_info": {"status": status, "resetsAt": 1735689600}})
            return 1, "private"

        profile = profiles.Profile("default", "指示", "{}", Path.cwd())
        with mock.patch.object(claude, "stream_json", side_effect=stream):
            status = "allowed_warning"
            self.assertIsNone(claude.run_claude("依頼", None, "opus", profile, lambda e: None).failure_kind)
            status = "rejected"
            result = claude.run_claude("依頼", None, "opus", profile, lambda e: None)
            self.assertEqual(result.failure_kind, "limit")
            self.assertIn("01月01日 09:00", result.text)

    def test_reporter_keeps_only_the_failure_category(self):
        events = []
        with mock.patch.object(claude, "stream_json", return_value=(1, "private detail: not logged in")):
            self.assertIsNone(claude.write_without_tools("材料", "指示", "opus", on_event=events.append))
        self.assertEqual(events[-1], {"type": "model_failed", "failure_kind": "auth"})

    def test_reporter_reads_the_final_result(self):
        def stream(command, prompt, cwd, env, collect, timeout, **kwargs):
            collect({"type": "result", "result": "報告"})
            return 0, ""

        with mock.patch.object(claude, "stream_json", side_effect=stream):
            self.assertEqual(claude.write_without_tools("材料", "指示", "opus"), "報告")

    def test_token_counts_are_logged_like_codex(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        lines = [
            event("system", session_id="s1", subtype="init", model="claude-opus-5-5"),
            event("assistant", message={"usage": {"input_tokens": 1, "cache_creation_input_tokens": 30000, "cache_read_input_tokens": 0}}),
            event("assistant", message={"usage": {"input_tokens": 2, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 30000}}),
            event("result", result="答え", session_id="s1", num_turns=2, total_cost_usd=0.4219,
                  usage={"input_tokens": 3, "cache_creation_input_tokens": 31000, "cache_read_input_tokens": 30000, "output_tokens": 120}),
        ]
        executable = root / "claude"
        executable.write_text(f"#!{sys.executable}\nimport sys\nsys.stdin.read()\nprint({chr(10).join(lines)!r})\n")
        executable.chmod(0o700)
        profile = profiles.Profile("default", "指示", "{}", root)
        run = RunUsage("Opus", "high")
        events = []
        with mock.patch.object(claude, "CLAUDE_BIN", str(executable)), self.assertLogs("research_agent.infrastructure.cli.claude", "INFO") as logs:
            result = claude.run_claude("依頼", None, "opus", profile, events.append)
        self.assertEqual(events[0], {"type": "progress", "session_id": "s1", "model_name": "claude-opus-5-5"})
        for item in events:
            self.assertNotIn("message", item)
            run.observe(item)
        self.assertEqual(result, ModelResult("答え", "s1"))
        self.assertEqual((run.model, run.tokens), ("claude-opus-5-5", Tokens(31003, 120, 30000)))
        # 入力は Codex と同じく、キャッシュから読んだ分も含めた全体
        self.assertIn("turn usage model=opus input=61003 cached=30000 output=120", "\n".join(logs.output))


class ReplyFooterTest(AssistantTestCase):
    def test_normal_turn_delivers_elapsed_time_model_effort_and_usage(self):
        self.during_claude = lambda callback: callback({"type": "usage", "tokens": Tokens(44600, 906, 276200)})
        with mock.patch.object(replies, "reply") as post:
            self.request(model="opus")
        footer = post.call_args.kwargs["footer"]
        self.assertRegex(footer, r"^\d+m \d{2}s / Opus \(high\) / 321\.7K tokens$")

    def test_only_last_chunk_has_context_and_accessible_fallback(self):
        footer = replies.usage_footer(35, [RunUsage("GPT-6.1-Terra", "medium", Tokens(44600, 906, 276200))])
        self.assertEqual(footer, "0m 35s / GPT-6.1-Terra (medium) / 321.7K tokens")
        with mock.patch.object(replies, "SLACK_CHUNK", 4):
            replies.post(self.client, "C1", "1.1", "abcdef", footer=footer)
        first, last = [call.kwargs for call in self.client.chat_postMessage.call_args_list]
        self.assertEqual(first["blocks"], [{"type": "markdown", "text": "abcd"}])
        self.assertEqual(last["blocks"], [{"type": "markdown", "text": "ef"}, {"type": "context", "elements": [{"type": "plain_text", "text": footer}]}])
        self.assertEqual(last["text"], "ef\n\n" + footer)

    def test_report_table_stays_in_the_markdown_block(self):
        text = "**結論**\n差は小さい。\n\n**結果**\n\n| 条件 | 誤差 |\n| --- | ---: |\n| A | 0.4 |\n| B | 0.3 |"
        replies.post(self.client, "C1", "1.1", text)
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["blocks"], [{"type": "markdown", "text": text}])

    def test_rejected_chart_keeps_usage_buttons(self):
        actions = {"type": "actions", "elements": [{"type": "button", "action_id": "usage_latest"}]}
        self.client.chat_postMessage.side_effect = [SlackApiError("bad", {"error": "invalid_blocks"}), {"ts": "1.2"}]
        replies.post(self.client, "C1", None, "週報", blocks=[{"type": "data_visualization"}, actions])
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["blocks"], [{"type": "markdown", "text": "週報"}, actions])

    def test_workspace_links_are_labels_in_both_slack_views(self):
        text = "[検証](/srv/example/plan.md:8)・[実測](EXPERIMENTS.md#run:1)・[表](out/table.csv)・![図](file:///tmp/plot.png)"
        with mock.patch.object(replies, "SLACK_CHUNK", 20):
            replies.post(self.client, "C1", "1.1", text, footer="2s")
        self.client.chat_postMessage.assert_called_once()
        post = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(post["blocks"][0]["text"], "検証・実測・表・図")
        self.assertEqual(post["text"], "検証・実測・表・図\n\n2s")
        self.client.files_upload_v2.assert_not_called()

    def test_real_links_and_literal_paths_stay_intact(self):
        text = ("[論文](https://example.org/p.pdf) [投稿](<https://example.slack.com/archives/C1/p1>) "
                "[公開](//example.org/doc) [節](#intro) `notes/a.md` `[例](a.md)`\n```md\n[例](b.md)\n```")
        replies.post(self.client, "C1", "1.1", text)
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["text"], text)

    def test_workspace_link_in_channel_reply_and_plain_text_retry(self):
        self.client.chat_postMessage.side_effect = [SlackApiError("bad", {"error": "invalid_blocks"}), {"ts": "1.2"}]
        replies.post(self.client, "C1", "1.1", "<#C2> [条件](./plan.md)")
        first, retry = self.client.chat_postMessage.call_args_list
        self.assertEqual(first.kwargs["blocks"][0]["text"]["text"], "<#C2> 条件")
        self.assertEqual(retry.kwargs["text"], "<#C2> 条件")

    def test_channel_links_use_slacks_viewer_permissions(self):
        replies.post(self.client, "C1", "1.1", "<#C2>　研究用")
        block, = self.client.chat_postMessage.call_args.kwargs["blocks"]
        self.assertEqual(block["text"], {"type": "mrkdwn", "text": "<#C2>　研究用"})

    def test_unknown_and_zero_usage_and_additional_reporter_are_distinct(self):
        self.assertEqual(replies.usage_footer(65, [RunUsage("Sol", "high"), RunUsage("Opus", None, Tokens(0, 0, 0))]),
                         "1m 05s / Sol (high)\nOpus / 0 tokens")

    def test_only_rejected_blocks_trigger_a_plain_text_reply(self):
        for code in ("invalid_blocks", "invalid_blocks_format"):
            with self.subTest(code=code):
                self.client.chat_postMessage.side_effect = [SlackApiError("rejected", {"error": code}), {"ts": "2.1"}]
                self.assertEqual(replies.post(self.client, "C1", "1.1", "答え", footer="35s"), ["2.1"])
                self.client.chat_postMessage.assert_called_with(channel="C1", thread_ts="1.1", text="答え\n\n35s")

    def test_network_and_other_slack_errors_do_not_resend(self):
        for error in (TimeoutError(), SlackApiError("limited", {"error": "ratelimited"})):
            with self.subTest(error=error):
                self.client.chat_postMessage.reset_mock()
                self.client.chat_postMessage.side_effect = error
                with self.assertRaises(type(error)):
                    replies.post(self.client, "C1", "1.1", "答え")
                self.client.chat_postMessage.assert_called_once()


if __name__ == "__main__":
    unittest.main()
