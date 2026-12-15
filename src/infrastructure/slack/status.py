"""スレッドの処理中・承認待ち・待機中の表示は Slack に任せる。"""

import logging
import time
from weakref import WeakKeyDictionary

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

log = logging.getLogger(__name__)
_thread_channels: WeakKeyDictionary[WebClient, set[str]] = WeakKeyDictionary()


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
            channels = _thread_channels.setdefault(self.client, set())
            if self.channel not in channels:
                try:
                    self.client.agents_sessions_setStatus(channel_id=self.channel, thread_ts=self.thread_ts, status=status)
                    return True
                except SlackApiError as error:
                    if error.response.get("error") not in {"not_authorized", "unknown_method", "method_not_supported_for_channel_type"}:
                        raise
            # セッションを使えないチャンネルではスレッドの標準表示を使う。
            # 承認待ちはボタンが残るので、処理中の表示はここで消す。
            self.client.assistant_threads_setStatus(channel_id=self.channel, thread_ts=self.thread_ts,
                                                    status="処理中です…" if status == "processing" else "")
            if self.channel not in channels:
                channels.add(self.channel)
                log.info("using Slack thread status for %s", self.channel)
            return True
        except Exception as error:
            log.warning("Slack status failed (%s)", getattr(error, "response", {}).get("error") or type(error).__name__)
            return False
