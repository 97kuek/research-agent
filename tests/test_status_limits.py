"""ステータスの表示が Slack の文字数の上限で失敗せず、一時的な失敗のあとも出し直す。"""

import os
import unittest
from unittest import mock

from slack_sdk.errors import SlackApiError

for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS"):
    os.environ.setdefault(name, "test")

from research_agent.settings.models import catalog
from research_agent.slack.status import LOADING_MESSAGE_MAX_LEN, StatusReporter


class LoadingMessagesTest(unittest.TestCase):
    def test_every_model_fits_the_loading_message_limit(self):
        for spec in catalog.current().values():
            reporter = StatusReporter(mock.Mock(), "C1", "100.1", spec.label, "medium")
            for message in reporter.loading_messages:
                self.assertLessEqual(len(message), LOADING_MESSAGE_MAX_LEN, message)


class WaitingRequestsTest(unittest.TestCase):
    def test_waiting_requests_are_added_to_the_running_status(self):
        client, count = mock.Mock(), [0]
        reporter = StatusReporter(client, "C1", "100.1", "Opus", "medium", lambda: count[0])
        reporter.start()
        reporter.stop()
        self.assertEqual(client.assistant_threads_setStatus.call_args.kwargs["status"], "(Opus/medium) 考え中...")
        count[0] = 2
        reporter._stop.clear()
        reporter.update("実行中: " + "長い説明" * 30)
        status = client.assistant_threads_setStatus.call_args.kwargs["status"]
        self.assertTrue(status.endswith("（次の依頼 2 件が順番待ち）"), status)
        self.assertLessEqual(len(status), 80)



class FailedUpdateTest(unittest.TestCase):
    def reporter(self, error):
        client = mock.Mock()
        client.assistant_threads_setStatus.side_effect = [SlackApiError(error, {"ok": False, "error": error}), None]
        reporter = StatusReporter(client, "C1", "100.1", "Opus", "medium")
        with self.assertLogs("research_agent.slack.status", "WARNING"):
            reporter.update("実行中: 学習")
        reporter.update("実行中: 評価")
        return client.assistant_threads_setStatus.call_count

    def test_a_temporary_failure_does_not_stop_later_updates(self):
        self.assertEqual(self.reporter("ratelimited"), 2)

    def test_a_permanent_failure_stops_updates(self):
        self.assertEqual(self.reporter("missing_scope"), 1)


if __name__ == "__main__":
    unittest.main()
