"""招待時に作った研究フォルダを、改名後も Slack のチャンネル ID で参照する。"""

import fcntl
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path

from . import config, state_file

_FILES = {
    "AGENTS.md": "# 合意した研究の原則\n",
    "CLAUDE.md": "@AGENTS.md\n",
    "RESEARCH.md": "# 研究の問い\n\n## 現在の方針と理由\n",
    "EXPERIMENTS.md": ("# 実験ノート\n\n最初の実験が終わると、測定値は `EXPERIMENTS.sqlite3` に自動で保存されます。"
                       "主観や推測は残しません。\n"),
}
_INVALID = "研究フォルダの登録先を確認できません。"


@contextmanager
def _directory(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _read():
    file = config.RUNTIME_DIR / "research-folders.json"
    if file.is_symlink():
        raise ValueError(_INVALID)
    records = state_file.read(file)
    if not isinstance(records, dict) or any(
        not isinstance(row, dict) or not isinstance(row.get("path"), str) for row in records.values()
    ):
        raise ValueError(_INVALID)
    return records


def _path(name, reserved):
    if not isinstance(name, str) or not re.fullmatch(r"[\w-]{1,80}", name):
        raise ValueError("研究フォルダに使えないチャンネル名です。")
    root = config.RESEARCH_ROOT.absolute()
    path = root / name
    try:
        if root.resolve() != root:
            raise ValueError(_INVALID)
        for other in (config.ROOT_DIR, *reserved):
            other = Path(other).expanduser().resolve()
            if path.is_relative_to(other) or other.is_relative_to(path):
                raise ValueError("ほかの作業場と重なるため、研究フォルダを作成できません。")
    except (OSError, RuntimeError) as exc:  # 循環リンクなど
        raise ValueError(_INVALID) from exc
    return path


def _existing(row, reserved=()):
    path = Path(row["path"])
    if path != _path(path.name, reserved):
        raise ValueError(_INVALID)
    try:
        info = path.lstat()
    except OSError as exc:
        raise ValueError(_INVALID) from exc
    if not stat.S_ISDIR(info.st_mode) or [info.st_dev, info.st_ino] != row.get("identity"):
        raise ValueError(_INVALID)
    return path


def lookup(channel: str) -> Path | None:
    row = _read().get(channel)
    return _existing(row) if row is not None else None


def _initialize(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _directory(path.parent) as root:
        os.mkdir(path.name, mode=0o700, dir_fd=root)
        with _directory(path.name, root) as folder:
            info = os.fstat(folder)
            for filename, text in _FILES.items():
                fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    file.write(text)
            return {"path": str(path), "identity": [info.st_dev, info.st_ino]}


def create(channel: str, name: str, *, reserved=()) -> Path:
    """同じ招待の再配信は既存の登録を返す。未登録の既存フォルダには一切書き込まない。"""
    if not isinstance(channel, str) or not re.fullmatch(r"[CG][A-Z0-9]+", channel):
        raise ValueError("チャンネル ID を確認できません。")
    try:
        config.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        with _directory(config.RUNTIME_DIR) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            records = _read()
            if channel in records:
                return _existing(records[channel], reserved)
            taken = [row["path"] for row in records.values()]
            path = _path(name, (*reserved, *taken))
            records[channel] = _initialize(path)
            _existing(records[channel])
            state_file.write(config.RUNTIME_DIR / "research-folders.json", records)
            return path
    except FileExistsError as exc:
        raise ValueError("既存のフォルダは管理者が設定してください。") from exc
    except OSError as exc:
        raise ValueError("研究フォルダを新規作成できません。") from exc
