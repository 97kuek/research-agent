"""依頼ごとの添付ファイルを送信済みの sent/ と保留中の held/ に分ける。"""

import logging
from pathlib import Path

log = logging.getLogger(__name__)

OUTBOX = "outbox"
SENT = "sent"
HELD = "held"


def outbox_dir(work_dir, key):
    if not key or key == ".." or Path(key).name != key:
        raise ValueError("送信先の識別子 が不正です。")
    return Path(work_dir).resolve() / OUTBOX / key


def _safe_outbox(outbox):
    # CLI のサンドボックスの外で送信するので、作業場から先のリンクはたどらない。
    return (
        not outbox.parent.is_symlink()
        and not outbox.is_symlink()
        and outbox.is_dir()
        and all(not d.is_symlink() and (not d.exists() or d.is_dir()) for d in (outbox / SENT, outbox / HELD))
    )


def _uploadable(path):
    targets = (path.parent / folder / path.name for folder in (SENT, HELD))
    return not path.is_symlink() and path.is_file() and all(not p.is_symlink() and not p.is_dir() for p in targets)


def unsent(outbox):
    """outbox の直下にある、まだ送っていないファイル。"""
    if not _safe_outbox(outbox):
        return []
    return sorted(p for p in outbox.iterdir() if _uploadable(p))


def archive(path, *, sent):
    if not _safe_outbox(path.parent) or not _uploadable(path):
        raise ValueError("添付ファイルまたは移動先が変わりました。")
    folder = path.parent / (SENT if sent else HELD)
    folder.mkdir(exist_ok=True)
    path.replace(folder / path.name)


def hold(outbox):
    """実行や返信に失敗した回の資料を、送信せずに保留する。"""
    try:
        for path in unsent(outbox):
            archive(path, sent=False)
    except (OSError, ValueError):
        log.exception("failed to hold attachments in %s", outbox)
