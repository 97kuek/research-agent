"""Slack の標準ステータスは最後に一度だけ解除する。"""

import unittest
from unittest import mock

from slack_sdk.errors import SlackApiError

from research_agent.infrastructure.slack.status import StatusReporter


class StatusTest(unittest.TestCase):
    def test_stop_is_idempotent(self):
        for pending in (True, False):
            client = mock.Mock()
            reporter = StatusReporter(client, "C1", "100.1")
            reporter.start(0)
            reporter.stop(pending)
            reporter.stop()
            self.assertEqual(client.agents_sessions_setStatus.call_args_list, [
                mock.call(channel_id="C1", thread_ts="100.1", status=status)
                for status in ("processing", "suspended" if pending else "active")
            ])

    def test_unsupported_channel_does_not_block_a_turn(self):
        client = mock.Mock()
        client.agents_sessions_setStatus.side_effect = TimeoutError
        reporter = StatusReporter(client, "C1", "100.1")
        reporter.start(0)
        reporter.stop()
        client.chat_postMessage.assert_not_called()
        client.assistant_threads_setStatus.assert_not_called()

    def test_denied_session_uses_thread_status_for_this_channel_only(self):
        client = mock.Mock()
        client.agents_sessions_setStatus.side_effect = [SlackApiError("denied", {"error": "not_authorized"}), None]
        for ts in ("100.1", "101.1"):
            reporter = StatusReporter(client, "C1", ts)
            reporter.start(0)
            reporter.stop(approval=True)
            reporter.stop()
        StatusReporter(client, "C2", "102.1").start(0)
        self.assertEqual(client.agents_sessions_setStatus.call_count, 2)
        self.assertEqual(client.assistant_threads_setStatus.call_args_list, [
            mock.call(channel_id="C1", thread_ts=ts, status=status)
            for ts in ("100.1", "101.1") for status in ("処理中です…", "")
        ])
        client.chat_postMessage.assert_not_called()
