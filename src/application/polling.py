"""周期ごとの失敗を分離し、次の確認を続ける。"""

import logging
import threading
import time
from collections.abc import Callable

log = logging.getLogger(__name__)


def start(name: str, seconds: int, check: Callable[[], None]) -> None:
    def loop():
        while True:
            try:
                check()
            except Exception as error:
                log.warning("%s failed (%s)", name, type(error).__name__)
            time.sleep(seconds)

    threading.Thread(target=loop, name=name, daemon=True).start()
