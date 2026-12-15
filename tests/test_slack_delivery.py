"""Slack からの重複受信と、投稿の再試行を確かめる。"""

import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from slack_sdk.http_retry.response import HttpResponse
from slack_sdk.http_retry.state import RetryState

from research_agent.infrastructure.slack.events import RecentEvents
from research_agent.infrastructure.slack.retry import RateLimitRetry


class DeliveryTest(unittest.TestCase):
    def test_concurrent_events_are_accepted_once_until_expiry(self):
        clock = mock.Mock(return_value=10)
        events = RecentEvents(ttl=60, clock=clock)
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(events.accept, ["C1:1"] * 50)), 1)
        self.assertTrue(events.accept("C2:1"))
        clock.return_value = 69
        self.assertFalse(events.accept("C1:1"))
        clock.return_value = 70
        self.assertTrue(events.accept("C1:1"))

    def test_only_retry_short_rate_limits_once(self):
        handler = RateLimitRetry(max_retry_count=1)
        for headers, seconds in (({"retry-after": "4"}, 4), ({}, 1), ({"Retry-After": "?"}, 1)):
            args = {"state": RetryState(), "request": mock.Mock(), "response": HttpResponse(status_code=429, headers=headers)}
            self.assertTrue(handler.can_retry(**args))
            with mock.patch("time.sleep") as sleep:
                handler.prepare_for_next_attempt(**args)
                sleep.assert_called_once_with(seconds)
            self.assertFalse(handler.can_retry(**args))
        for code, delay in ((429, "11"), (429, "-1"), (500, "1"), (200, "1")):
            response = HttpResponse(status_code=code, headers={"Retry-After": delay})
            self.assertFalse(handler.can_retry(state=RetryState(), request=mock.Mock(), response=response))
