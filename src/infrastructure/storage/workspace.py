"""Slack に添付するファイルの置き場（outbox）。

Claude が <work_dir>/outbox/<スレッド>/ に置いたファイルを、返信のあとにスレッドへ添付し、sent/ に移す。
Write を許していないプロファイルでも、そのスレッドの outbox にだけは書ける（SlackConversation.prepare）。
"""

import logging
import tempfile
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


def hold(path: Path, category: str) -> Path:
    """送信中のファイルを次回の自動添付から外す。同名の古い成果物も残す。"""
    directory = path.parent / category
    if directory.is_symlink():
        raise ValueError("添付先にシンボリックリンクがあります。")
    directory.mkdir(mode=0o700, exist_ok=True)
    target = Path(tempfile.mkdtemp(dir=directory)) / path.name
    return path.rename(target)


def report_dir(outbox: Path, key: str) -> Path:
    return outbox / f"report-{key.rsplit(':', 1)[-1]}"


def stage_files(outbox: Path, key: str, *, verified: bool) -> None:
    """保存済み報告の再送で、後の会話のファイルを拾わない。"""
    folder = report_dir(outbox, key)
    # 本文の保存前に止まった前回の図は、今回の結果と対応する保証がない。
    for path in unsent(folder):
        hold(path, "unsent")
    files = unsent(outbox)
    if files and verified:
        prepare_outbox(folder)
    for path in files:
        if verified:
            path.rename(folder / path.name)
        else:
            hold(path, "unsent")


def finish_upload(path: Path, outbox: Path, category: str) -> None:
    directory = outbox / category
    if directory.is_symlink():
        raise ValueError("添付先にシンボリックリンクがあります。")
    directory.mkdir(mode=0o700, exist_ok=True)
    target = directory / path.name
    if target.exists() or target.is_symlink():
        target = Path(tempfile.mkdtemp(dir=directory)) / path.name
    path.rename(target)
    path.parent.rmdir()
