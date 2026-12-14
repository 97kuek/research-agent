"""Socket Mode と再起動時の履歴再生の重複を防ぐ。"""

import threading
import time
from collections import OrderedDict
from collections.abc import Callable


class RecentEvents:
    def __init__(self, ttl: float, clock: Callable[[], float] = time.monotonic):
        self._ttl = ttl
        self._clock = clock
        self._expires: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def accept(self, key: str) -> bool:
        # 再送で期限を延ばさなければ、先頭から期限切れを取り除ける。
        with self._lock:
            now = self._clock()
            while self._expires and next(iter(self._expires.values())) <= now:
                self._expires.popitem(last=False)
            if key in self._expires:
                return False
            self._expires[key] = now + self._ttl
            return True
