"""セッションを切り替えるときに引き継ぐ履歴の範囲。"""

from decimal import Decimal

IDLE_SECONDS = 7 * 86400
MAX_REPLIES = 20


def renewal_due(entry: dict, backend: str, ts: str) -> bool:
    """実行先ごとの最終応答と、現在のセッションで返した回数を使う。"""
    if not entry.get(backend):
        return False
    seen = entry.get("seen", {}).get(backend)
    idle = seen is not None and Decimal(ts) - Decimal(seen) >= IDLE_SECONDS
    return idle or entry.get("replies", {}).get(backend, 0) >= MAX_REPLIES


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
