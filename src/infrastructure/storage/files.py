"""状態ファイルを、書きかけの内容を見せずに置き換える。"""

import fcntl
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile


def file_version(path: Path) -> tuple:
    """追記とアトミックな置換をどちらも検出する。"""
    try:
        info = path.stat()
    except FileNotFoundError:
        return (path,)
    return path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def append_json(path: Path, record: dict) -> None:
    line = json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags, 0o600), "a", encoding="utf-8") as output:
        if not stat.S_ISREG(os.fstat(output.fileno()).st_mode):
            raise OSError("invalid log file")
        os.fchmod(output.fileno(), 0o600)
        output.write(line)


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            output.write(text)
            output.flush()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def exclusive(path: Path):
    """本体は原子的に置き換えるため、別ファイルでプロセス間の更新を直列化する。"""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise OSError("invalid lock directory")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read_note(path: Path, limit: int = 128_000) -> str:
    return read_note_with_time(path, limit)[0]


def read_note_with_time(path: Path, limit: int = 128_000) -> tuple[str, float | None]:
    """本文と更新時刻を同じファイルから取得する。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return "", None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("研究メモは通常ファイルにしてください")
        raw = file.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("研究メモが長すぎます")
        return raw.decode(), info.st_mtime
