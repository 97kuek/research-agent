"""同じ作業場の実験記録を監視処理と直接 CLI から更新する。Slack への送信は行わない。"""

import hashlib
import re
from pathlib import Path

from ...domain.review import MARKER, evidence, ledger_entries
from ..settings.contracts import LEDGER_FILE
from .files import exclusive, read_note, read_note_with_time, write_atomic

LIMIT = 16_000_000


def figure_basis(work: Path, key: str, body: str) -> str:
    # 抜粋で一致を判定すると、節の途中の訂正を見落とす。
    return hashlib.sha256(f"{work.resolve()}\0{key}\0{body}".encode()).hexdigest()


def read(work: Path) -> str:
    return read_note(work / LEDGER_FILE, LIMIT)


def nightly_entries(work: Path) -> dict[str, str]:
    """返信先を特定できる単一チャンネルの実験記録だけを棚卸しする。"""
    raw = read(work)
    channels = {key.partition(":")[0] for key in MARKER.findall(raw)}
    if len(channels) != 1:
        return {}
    return evidence(raw, channels.pop(), None, nightly=True)


def entries(work: Path, channel: str, *, corrected: set[str] | None = None) -> dict[str, str]:
    return read_entries(work, channel, corrected=corrected)[0]


def read_entries(work: Path, channel: str, *, corrected: set[str] | None = None) -> tuple[dict[str, str], float | None]:
    raw, updated = read_note_with_time(work / LEDGER_FILE, LIMIT)
    if any(not key.startswith(channel + ":") for key in MARKER.findall(raw)):
        raise ValueError("複数チャンネルの記録が混在しています")
    return ledger_entries(raw, channel, corrected=corrected), updated


def append(path: Path, key: str, body: str, *, local: bool = False) -> bool:
    """同時追記を直列化。登録済みの監視結果や同一の直接記録は上書きしない。"""
    marker = f"<!-- research-agent:{key} -->"
    with exclusive(path.with_name(".research-agent-ledger.lock")):
        raw = read_note(path, LIMIT)
        if local:
            channel = key.partition(":")[0]
            if not raw or any(not item.startswith(channel + ":") for item in MARKER.findall(raw)):
                raise ValueError("共有する作業場とチャンネルを確認してください")
            old = ledger_entries(raw, channel).get(key)
            if old is not None and old != body:
                raise ValueError("同じ実験 ID に別の記録があります")
        if any(line.rstrip() == marker for line in raw.splitlines()):
            return False
        updated = (raw or "# 実験記録\n") + f'\n{marker}\n<a id="{key}"></a>\n{body}\n'
        if len(updated.encode()) > LIMIT:
            raise ValueError("実験記録の上限を超えます")
        write_atomic(path, updated)
        return True


def record(work: Path, channel: str, name: str, note: str) -> tuple[str, bool]:
    """ローカルの記録は監視 ID と区別し、承認、起動、通知は作らない。"""
    if not re.fullmatch(r"[CG][A-Z0-9]{1,30}", channel) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
        raise ValueError("チャンネル ID と実験名を確認してください")
    if (work / "RESEARCH.md").is_symlink() or not (work / "RESEARCH.md").is_file():
        raise ValueError("初期化済みの研究作業場で実行してください")
    note = note.strip()
    if not note or len(note) > 4000 or "<!--" in note or re.search(r"^#{1,2} ", note, re.MULTILINE) or "\x00" in note:
        raise ValueError("実験条件と結果は見出しやコメントを除き4000字以内で指定してください")
    key = f"{channel}:local:{name}"
    return key, append(work / LEDGER_FILE, key, f"## CLI 記録　{name}\n{note}", local=True)
