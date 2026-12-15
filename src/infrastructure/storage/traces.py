"""依頼ごとの計測値を、同時に完了したターン同士で混ぜずに追記する。"""

import json
import os
import stat
import threading

from ..settings.config import RUNTIME_DIR

TRACE_FILE = RUNTIME_DIR / "logs" / "traces.jsonl"
_lock = threading.Lock()


def append(record: dict) -> None:
    line = json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n"
    with _lock:
        TRACE_FILE.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(TRACE_FILE, flags, 0o600), "a", encoding="utf-8") as output:
            if not stat.S_ISREG(os.fstat(output.fileno()).st_mode):
                raise OSError("invalid trace file")
            os.fchmod(output.fileno(), 0o600)
            output.write(line)
