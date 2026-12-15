"""Slack との接続が壊れたまま戻らないときに、assistant を終わらせて起動し直させる。

Socket Mode のクライアントは、切れるとつなぎ直す。ところが、つないだ直後に毎回切れる状態に入ると、
プロセスは生きたまま依頼を受け取れなくなる（2026-12-11 から 3 日、標準のクライアントがこの状態で止まっていた）。
短い間にエラーが続いたら、プロセスを終わらせて run.sh に起動し直させる。
再起動で止まったターンは、次の起動で resume_thread が続けさせる。
"""

import logging
import os
import threading
import time
from collections import deque
from collections.abc import Callable

from slack_sdk.socket_mode.websocket_client import SocketModeClient

log = logging.getLogger(__name__)

# WINDOW_SEC 秒のうちに ERROR_LIMIT 回エラーが出たら終わらせる。壊れているときは 10 秒に 1 回出る
ERROR_LIMIT = 6
WINDOW_SEC = 300


class ConnectionWatchdog:
    def __init__(self, limit: int = ERROR_LIMIT, window: float = WINDOW_SEC, exit_process: Callable[[], None] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.window = window
        self._exit = exit_process or _exit_process
        self._clock = clock
        self._errors = deque()
        self._lock = threading.Lock()
        self._fired = False

    def on_error(self, *args: object) -> None:
        """Socket Mode のクライアントの on_error_listeners に登録する。最後の引数がエラー。"""
        error = args[-1]
        now = self._clock()
        with self._lock:
            self._errors.append(now)
            while now - self._errors[0] > self.window:
                self._errors.popleft()
            if self._fired or len(self._errors) < self.limit:
                return
            self._fired = True
        log.error(
            "Slack connection failed %d times in %d s (last: %s: %s); exiting so run.sh restarts the assistant",
            len(self._errors), self.window, type(error).__name__, error,
        )
        self._exit()


def _exit_process():
    # handler.start() が main スレッドを塞いでいるので、ここ（受信スレッド）からはプロセスごと終わらせる
    from ..settings.config import RUNTIME_DIR

    try:
        (RUNTIME_DIR / "state" / "connection-lost").touch(mode=0o600)
    except OSError:
        log.warning("could not record connection failure")
    logging.shutdown()
    os._exit(1)


def attach(socket_client: SocketModeClient) -> None:
    socket_client.on_error_listeners.append(ConnectionWatchdog().on_error)
