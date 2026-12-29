"""Slack のスレッドで、返信まで「作業中…」を表示する。"""

import logging
import threading

from .config import STATUS_HEARTBEAT_SEC

log = logging.getLogger(__name__)


class StatusReporter:
    def __init__(self, client, channel, thread_ts):
        self.client = client
        self.channel = channel
        self.thread_ts = thread_ts
        self._stop = threading.Event()
        self._heartbeat = threading.Thread(target=self._refresh, daemon=True)

    def start(self):
        if self._send():
            self._heartbeat.start()

    def stop(self):
        # 返信すると Slack が表示を消す。送信中の更新が返信後に届かないように待つ。
        self._stop.set()
        if self._heartbeat.is_alive():
            self._heartbeat.join()

    def clear(self):
        """カードの更新だけで終わったときや、新しい返信が届かなかったときに消す。"""
        self._send("")

    def _refresh(self):
        while not self._stop.wait(STATUS_HEARTBEAT_SEC):
            if not self._send():
                break

    def _send(self, text="作業中…"):
        try:
            self.client.assistant_threads_setStatus(channel_id=self.channel, thread_ts=self.thread_ts, status=text)
            return True
        except Exception as e:
            log.warning("setStatus failed, disabling status updates (%s)", type(e).__name__)
            return False
