"""スレッドの処理中・承認待ち・待機中の表示は Slack に任せる。"""

import logging
import time

from slack_sdk import WebClient

log = logging.getLogger(__name__)


class StatusReporter:
    def __init__(self, client: WebClient, channel: str, thread_ts: str) -> None:
        self.client = client
        self.channel = channel
        self.thread_ts = thread_ts
        self.stopped = False

    def start(self, received_at: float) -> None:
        if self._send("processing"):
            log.info("turn latency status_ms=%d", (time.monotonic() - received_at) * 1000)

    def stop(self, approval: bool = False) -> None:
        if not self.stopped:
            self.stopped = True
            self._send("suspended" if approval else "active")

    def _send(self, status: str) -> bool:
        try:
            self.client.agents_sessions_setStatus(channel_id=self.channel, thread_ts=self.thread_ts, status=status)
            return True
        except Exception as error:
            log.warning("Slack session status failed (%s)", getattr(error, "response", {}).get("error") or type(error).__name__)
            return False
