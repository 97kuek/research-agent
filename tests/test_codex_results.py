"""Codex の JSONL と最終出力を、Slack の返答と再開判定につなぐ。"""

from pathlib import Path
from unittest import mock

from support import AssistantTestCase

from research_agent.application.ports import ModelResult, SessionNotFound
from research_agent.infrastructure.cli import codex


class CodexResultsTest(AssistantTestCase):
    def run_events(self, events, *, resume=None, reply=None, code=0, stderr=""):
        def stream(command, prompt, cwd, env, collect, timeout):
            for event in events:
                collect(event)
            if reply is not None:
                Path(command[command.index("-o") + 1]).write_text(reply)
            return code, stderr

        with (mock.patch.object(codex, "CODEX_STATE_DIR", self.folder / "state"),
              mock.patch.object(codex, "stream_json", side_effect=stream)):
            return codex.run_codex("作業", resume, "sol", self.profile, lambda _: None)

    def test_missing_session_in_json_triggers_the_same_recovery_as_stderr(self):
        events = [{"type": "turn.failed", "error": {"message": "no rollout found for thread id abc"}}]
        with self.assertRaises(SessionNotFound):
            self.run_events(events, resume="abc", code=1)

    def test_final_reply_survives_missing_output_file(self):
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": "計測結果"}},
                  {"type": "turn.completed"}]
        self.assertEqual(self.run_events(events), ModelResult("計測結果", None))
        self.assertEqual(self.run_events(events, reply="正式な最終回答"), ModelResult("正式な最終回答", None))

    def test_rate_limit_is_actionable_and_does_not_publish_raw_error_details(self):
        events = [{"type": "turn.failed", "error": {"message": "429 Too Many Requests; private test detail"}}]
        result = self.run_events(events, code=1)
        self.assertTrue(result.failed)
        self.assertIn("利用上限", result.text)
        self.assertNotIn("private test detail", result.text)

    def test_unknown_failure_logs_only_exit_and_category(self):
        events = [{"type": "error", "message": "sandbox setup failed: bwrap: No permissions to create new namespace"}]
        with mock.patch("research_agent.infrastructure.cli.process.log") as log:
            result = self.run_events(events, code=1, stderr="token sk-abcdefghijklmnop leaked")
        self.assertTrue(result.failed)
        self.assertNotIn("bwrap", result.text)
        logged = str(log.warning.call_args)
        self.assertNotIn("No permissions to create new namespace", logged)
        self.assertNotIn("sk-abcdefghijklmnop", logged)
        self.assertEqual(log.warning.call_args.args[-2:], (1, "unknown"))
