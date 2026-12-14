"""Slack に添付するファイルの置き場（outbox）。

Claude が <work_dir>/outbox/<スレッド>/ に置いたファイルを、返信のあとにスレッドへ添付し、sent/ に移す。
Write を許していないプロファイルでも、そのスレッドの outbox にだけは書ける（SlackConversation.prepare）。
"""

import logging
import shutil
from pathlib import Path

log = logging.getLogger(__name__)

OUTBOX = "outbox"
SENT = "sent"



def outbox_dir(work_dir: Path, thread_ts: str) -> Path:
    return Path(work_dir).resolve() / OUTBOX / thread_ts


def prepare_outbox(outbox: Path) -> None:
    """書き込み権限を与える前に、指定されたスレッドの実ディレクトリを用意する。"""
    if outbox.parent.is_symlink() or outbox.is_symlink():
        raise ValueError("outbox のパスにシンボリックリンクがあります。")
    outbox.mkdir(parents=True, exist_ok=True)


def unsent(outbox: Path) -> list[Path]:
    """outbox の直下にある、まだ送っていないファイル。"""
    if outbox.parent.is_symlink() or outbox.is_symlink() or not outbox.is_dir():
        return []
    return sorted(p for p in outbox.iterdir() if not p.is_symlink() and p.is_file())


def mark_sent(path: Path) -> None:
    sent = path.parent / SENT
    if sent.is_symlink():
        raise ValueError("outbox の sent にシンボリックリンクがあります。")
    sent.mkdir(exist_ok=True)
    shutil.move(path, sent / path.name)
