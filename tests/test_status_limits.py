"""Slack の標準ステータスは最後に一度だけ解除する。"""

import unittest
from unittest import mock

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
