"""Slack で教わった好みを、チャンネルと作業場ごとに両方の CLI で共有する。"""

import fcntl
import hashlib
import json
import logging
import os
import re
import shlex
import stat
from pathlib import Path

from ..settings import prompts
from .files import write_atomic

MAX_NOTES = 20
MAX_NOTE_LENGTH = 400
DIRECTORY = "memory"
log = logging.getLogger(__name__)


def location(runtime: Path, channel: str, work_dir: Path) -> Path:
    scope = json.dumps([channel, str(work_dir.resolve())])
    return runtime / DIRECTORY / f"{hashlib.sha256(scope.encode()).hexdigest()}.json"


def _notes(path):
    if path.parent.is_symlink():
        raise OSError("invalid memory directory")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return []
    limit = MAX_NOTES * (MAX_NOTE_LENGTH * 4 + 10) + 2
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise OSError("invalid memory file")
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("memory file too large")
    notes = json.loads(raw)
    if not isinstance(notes, list) or len(notes) > MAX_NOTES or any(
        not isinstance(note, str) or len(note) > MAX_NOTE_LENGTH for note in notes
    ):
        raise ValueError("invalid memory file")
    return notes


def instructions(path: Path) -> str:
    try:
        notes = _notes(path)
    except (OSError, ValueError) as error:
        log.warning("could not read workspace preferences (%s)", type(error).__name__)
        return prompts.MEMORY_HINT
    if not notes:
        return prompts.MEMORY_HINT
    return prompts.MEMORY_HINT + "\n\n" + prompts.workflow["saved_preferences"] + "\n" + json.dumps(notes, ensure_ascii=False)


def answer(text: str, path: Path) -> str | None:
    """好みの保存・削除のコマンドだけを判定し、実行結果を返す。"""
    if not re.match(r"^agent-memory(?:\s|$)", text.strip()):
        return None
    args = shlex.split(text)
    if len(args) != 3 or args[1] not in ("--remember", "--forget"):
        raise ValueError("agent-memory の引数が不正")
    note = " ".join(args[2].split())
    if not note or len(note) > MAX_NOTE_LENGTH:
        raise ValueError("agent-memory に保存できない長さ")
    with _lock(path):
        notes = _notes(path)
        if args[1] == "--forget" and note not in notes:
            return "一致する好みの記録はなかった。"
        filtered = [item for item in notes if item != note]
        if args[1] == "--remember":
            filtered.append(note)
        write_atomic(path, json.dumps(filtered[-MAX_NOTES:], ensure_ascii=False))
    return "好みを保存した。" if args[1] == "--remember" else "好みの記録を削除した。"


def _lock(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise OSError("invalid memory directory")
    fd = os.open(path.with_suffix(".lock"), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    lock = os.fdopen(fd, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
    except OSError:
        lock.close()
        raise
    return lock
