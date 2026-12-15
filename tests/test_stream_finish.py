import sys
import time
import unittest
from unittest import mock

from research_agent.infrastructure.cli import process as cli

# 結果を出したあと終わらない CLI の代わり
LINGERING = 'import json,time;print(json.dumps({"type":"result","result":"ok"}),flush=True);time.sleep(60)'


class StreamFinishTest(unittest.TestCase):
    def run_stream(self, finished):
        events = []
        start = time.monotonic()
        with mock.patch.object(cli, "FINISH_GRACE_SEC", 0.5):
            cli.stream_json([sys.executable, "-c", LINGERING], "", None, {}, events.append, 30, finished=finished)
        return events, time.monotonic() - start

    def test_stops_a_cli_that_lingers_after_its_result(self):
        events, elapsed = self.run_stream(lambda event: event.get("type") == "result")
        self.assertEqual(events, [{"type": "result", "result": "ok"}])
        self.assertLess(elapsed, 10)

    def test_without_a_finish_check_waits_for_the_timeout(self):
        with mock.patch.object(cli, "FINISH_GRACE_SEC", 0.5), self.assertRaises(cli.subprocess.TimeoutExpired):
            cli.stream_json([sys.executable, "-c", LINGERING], "", None, {}, lambda _: None, 1)


if __name__ == "__main__":
    unittest.main()
