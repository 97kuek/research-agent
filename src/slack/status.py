"""処理中のスレッドに出すステータス表示（シマー）。

Claude の stream-json イベントを短い日本語に変換し、assistant.threads.setStatus で表示する。
"""

import logging
import threading
import time
from collections.abc import Callable

from slack_sdk import WebClient

from ..settings.config import APP_NAME, STATUS_HEARTBEAT_SEC, STATUS_MAX_LEN

# loading_messages の 1 件の上限（Slack は 51 文字以上を invalid_arguments で拒む）
LOADING_MESSAGE_MAX_LEN = 50
# 送り直しても通らない setStatus のエラー
PERMANENT_ERRORS = {"not_authed", "invalid_auth", "missing_scope", "not_allowed_token_type", "channel_not_found", "not_in_channel", "access_denied"}

log = logging.getLogger(__name__)


class StatusReporter:
    """スレッドの「<アプリ名> (モデル/エフォート) 〇〇中...」表示（シマー）を更新する。

    setStatus が使えない会話では何もしない。
    """

    def __init__(self, client: WebClient, channel: str, thread_ts: str, model_label: str, effort: str, waiting: Callable[[], int] | None = None) -> None:
        self.client = client
        # 同じスレッドで順番を待っている依頼の数（表示の後ろに添える）
        self.waiting = waiting or (lambda: 0)
        self.channel = channel
        self.thread_ts = thread_ts
        # status にはアプリ名を Slack が前に付けるので、その後ろにモデルとエフォートを出す
        self.prefix = f"({model_label}/{effort}) "
        # loading_messages にはアプリ名が付かないので、自分で付ける
        # Slack は 51 文字以上を受け付けず、ステータスごと失敗する（GPT-6.2 Astra の名前だと超える）
        self.loading_messages = [
            f"{APP_NAME} {self.prefix}{text}"[:LOADING_MESSAGE_MAX_LEN]
            for text in ("依頼内容を読んでいます...", "作業を始めています...", "進め方を考えています...")
        ]
        self.enabled = True
        self._text = None
        self._step_started = time.monotonic()
        self._lock = threading.Lock()
        # stop() の後にハートビートがステータスを出し直さないよう、送信と停止を直列化する
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._heartbeat = threading.Thread(target=self._heartbeat_loop, daemon=True)

    def start(self, received_at: float | None = None) -> None:
        self._text = "考え中..."
        self._send(self._text, loading_messages=self.loading_messages)
        if self.enabled:
            self._heartbeat.start()
            if received_at is not None:
                log.info("turn latency model=%s status_ms=%d", self.prefix.strip(), (time.monotonic() - received_at) * 1000)

    def on_event(self, event: dict) -> None:
        """作業の進捗を受け取り、必要ならステータスを更新する。"""
        if text := event.get("status"):
            self.update(text)

    def update(self, text: str) -> None:
        with self._lock:
            if not self.enabled or text == self._text:
                return
            self._text = text
            self._step_started = time.monotonic()
        log.debug("status: %s", text)
        self._send(text)

    def refresh(self) -> None:
        """途中でスレッドに投稿すると消えるステータスを、出し直す。"""
        with self._lock:
            text = self._text
        if text:
            self._send(text)

    def stop(self) -> None:
        # 返信を投稿すると Slack 側でステータスは自動的に消える
        with self._send_lock:
            self._stop.set()

    def clear(self) -> None:
        self.stop()
        self._send("")

    def _heartbeat_loop(self):
        while not self._stop.wait(STATUS_HEARTBEAT_SEC):
            with self._lock:
                text, elapsed = self._text, int(time.monotonic() - self._step_started)
            if elapsed >= 60:
                text = f"{text}（{elapsed // 60} 分経過）"
            self._send(text)

    def _status(self, text):
        if not text:
            return ""
        suffix = f"（次の依頼 {count} 件が順番待ち）" if (count := self.waiting()) else ""
        label = " ".join((self.prefix + text).split())
        limit = STATUS_MAX_LEN - len(suffix)
        return (label if len(label) <= limit else label[:limit - 1] + "…") + suffix

    def _send(self, text, loading_messages=None):
        with self._send_lock:
            if not self.enabled or (self._stop.is_set() and text):
                return
            try:
                self.client.assistant_threads_setStatus(
                    channel_id=self.channel,
                    thread_ts=self.thread_ts,
                    status=self._status(text),
                    loading_messages=loading_messages,
                )
            except Exception as e:
                # 権限やチャンネルの誤りは何度送っても失敗するので止める。それ以外は次の更新で出し直す
                if (error := getattr(e, "response", {}).get("error")) in PERMANENT_ERRORS:
                    log.warning("setStatus failed (%s), disabling status updates", error)
                    self.enabled = False
                else:
                    log.warning("setStatus failed, will retry on the next update: %s", error or type(e).__name__)
