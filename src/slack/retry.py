"""Slack に明示的に拒否された 429 のみを短時間待って再送する。"""

import time
from contextvars import ContextVar

from slack_sdk.http_retry import RetryHandler
from slack_sdk.http_retry.response import HttpResponse

MAX_WAIT_SECONDS = 10
attempts: ContextVar[int] = ContextVar("slack_retries", default=0)


def _wait_seconds(response: HttpResponse | None) -> int | None:
    if response is None or response.status_code != 429:
        return None
    values = next((value for name, value in response.headers.items() if name.lower() == "retry-after"), "1")
    raw = values[0] if isinstance(values, list) and values else values
    try:
        seconds = int(str(raw))
    except ValueError:
        seconds = 1
    return seconds if 0 <= seconds <= MAX_WAIT_SECONDS else None


class RateLimitRetry(RetryHandler):
    def _can_retry(self, *, state, request, response=None, error=None) -> bool:
        return _wait_seconds(response) is not None

    def prepare_for_next_attempt(self, *, state, request, response=None, error=None) -> None:
        if (delay := _wait_seconds(response)) is not None:
            time.sleep(delay)
            state.next_attempt_requested = True
            state.increment_current_attempt()
            attempts.set(attempts.get() + 1)
