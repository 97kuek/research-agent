"""セッションを切り替えるときに引き継ぐ履歴の範囲。"""

from dataclasses import dataclass
from decimal import Decimal

IDLE_SECONDS = 7 * 86400
MAX_REPLIES = 20
MAX_NEW_TOKENS = 128_000


@dataclass(frozen=True)
class Session:
    """同じ依頼で参照する実行先の状態。保存するときは最新の記録に反映する。"""

    id: str | None = None
    handoff: tuple[bool, str | None] = (False, None)
    renewal_due: bool = False
    note_versions: dict[str, str] | None = None


def renewal_due(entry: dict, backend: str, ts: str) -> bool:
    """キャッシュの読み直しを除いた処理量を、長い調査が続いたときの更新の目安にする。"""
    if not entry.get(backend):
        return False
    seen = entry.get("seen", {}).get(backend)
    idle = seen is not None and Decimal(ts) - Decimal(seen) >= IDLE_SECONDS
    replies = entry.get("replies", {}).get(backend, 0)
    tokens = entry.get("new_tokens", {}).get(backend, 0)
    return idle or replies >= MAX_REPLIES or tokens >= MAX_NEW_TOKENS


def handoff_since(entry: dict, mine: str) -> tuple[bool, str | None]:
    other = "claude" if mine == "codex" else "codex"
    own_seen, other_seen = entry["seen"].get(mine), entry["seen"].get(other)
    other_ran = other_seen is not None or entry.get(other) is not None
    if not other_ran:
        return False, None
    if own_seen is None:
        return True, None
    # 時刻を記録する前に動いた実行先には時刻がない。自分の記録があれば、そのときにもう渡している
    return other_seen is not None and Decimal(other_seen) > Decimal(own_seen), own_seen
