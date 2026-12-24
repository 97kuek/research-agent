"""Slack で教わった好みを、チャンネルと作業場ごとに両方の CLI で共有する。"""

import hashlib
import json
import logging
import os
import re
import shlex
import stat
from pathlib import Path

from .files import exclusive, write_atomic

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
    from ..settings import prompts

    try:
        notes = _notes(path)
    except (OSError, ValueError, RecursionError) as error:
        log.warning("could not read workspace preferences (%s)", type(error).__name__)
        return ""
    if not notes:
        return ""
    return prompts.workflow["saved_preferences"] + "\n" + json.dumps(notes, ensure_ascii=False)


def answer(text: str, path: Path) -> str | None:
    """好みの保存・削除のコマンドだけを判定し、実行結果を返す。"""
    if not re.match(r"^agent-memory(?:\s|$)", text.strip()):
        return None
    args = shlex.split(text)
    replace = len(args) == 4 and args[1] == "--replace"
    if not replace and (len(args) != 3 or args[1] not in ("--remember", "--forget")):
        raise ValueError("agent-memory の引数が不正")
    original = " ".join(args[2].split())
    note = " ".join(args[-1].split())
    if not note or len(note) > MAX_NOTE_LENGTH:
        raise ValueError("agent-memory に保存できない長さ")
    with exclusive(path.with_suffix(".lock")):
        notes = _notes(path)
        if args[1] != "--remember" and original not in notes:
            return "一致する好みの記録はなかった。"
        filtered = [item for item in notes if item not in (original, note)]
        if args[1] != "--forget":
            filtered.append(note)
        write_atomic(path, json.dumps(filtered[-MAX_NOTES:], ensure_ascii=False))
    if args[1] != "--forget":
        return "好みを保存した。同じチャンネルと作業場の会話・実験終了報告・定期報告に適用される。"
    return "好みの記録を削除した。"
