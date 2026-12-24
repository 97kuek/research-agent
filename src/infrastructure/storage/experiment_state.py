"""監視とガードの一覧で、同じ実験の開始記録・終了結果を読む。"""

import fcntl
import json
import os
import stat
import tempfile
import time
from pathlib import Path

from ...domain.experiments import Status, classify

MARKER_BYTES = 4096


def _regular(folder, name, limit, *, tail=False):
    """監視フォルダ内の通常ファイルから必要な範囲だけ読む。"""
    try:
        if any(path.is_symlink() for path in (folder, *folder.parents[:4])):
            return None
        with open(folder / name, "rb", opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            if tail:
                handle.seek(max(0, info.st_size - limit))
                return handle.read(limit), info.st_mtime
            return handle.read(limit + 1)
    except OSError:
        return None


def progress_log(folder: Path) -> tuple[str, float]:
    data, updated = _regular(folder, "run.log", 4096, tail=True) or (b"", 0)
    return data.decode("utf-8", errors="replace").strip(), updated


def marker(folder, name, limit=MARKER_BYTES):
    try:
        data = _regular(folder, name, limit)
        if data and len(data) <= limit and isinstance(value := json.loads(data), dict):
            return value
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _released(folder: Path) -> bool:
    # ラッパーがロックしてから公開したファイルだけを調べる。読めない場合は終了を推測しない。
    try:
        with open(folder / "started.json", "rb", opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return False
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return True
    except OSError:
        return False


def cancel_pending(folder: Path) -> bool:
    """起動と同じファイルを先に確保できた場合だけ、承認待ちを終了する。"""
    if marker(folder, "watch.json") is None or (folder / "result.json").exists():
        return False
    try:
        with tempfile.NamedTemporaryFile(dir=folder) as temp:
            temp.write(b'{"cancelled":true}\n')
            temp.flush()
            os.link(temp.name, folder / "started.json")
    except FileExistsError:
        return False
    return True


def inspect_experiment(record: dict) -> dict:
    """終了済みの記録は保持し、旧版の開始時刻も引き継ぐ。"""
    if record.get("status") in (Status.COMPLETED, Status.FAILED, Status.STOPPED):
        return record
    folder = Path(record["folder"])
    start = marker(folder, "started.json") or {}
    # 承認を待つ間に対象を絞ることがある。開始時の名前を実験記録と通知に使い、実行中は固定する。
    if record.get("status") == Status.PENDING:
        name = (marker(folder, "watch.json") or {}).get("name")
        if isinstance(name, str) and name.strip():
            record = {**record, "name": name.strip()[:120]}
    if start.get("cancelled") is True:
        return {**record, "status": Status.STOPPED, "exit_code": None, "started": None}
    # 解放を確認してから結果を読む。逆順では正常終了と競合して中断と誤認する。
    interrupted = start.get("locked") is True and _released(folder)
    code = (marker(folder, "result.json") or {}).get("exit_code")
    if type(code) is not int or not 0 <= code <= 255:
        code = None
    started = start.get("started")
    if type(started) is not int or not 0 < started < 2**34:
        started = record.get("started")
    status = classify(code, started=started is not None, stopped=marker(folder, "stopped.json") is not None, interrupted=interrupted)
    if status in (Status.COMPLETED, Status.FAILED):
        record = {**record, "finished": time.time()}
    return {**record, "status": status, "started": started, "exit_code": code}
