"""スレッド監視を止める指示の読み取り。"""

import re
from decimal import Decimal

UNWATCH_DIRECTIVE = "[[unwatch]]"


def strip_legacy_tag(reply: str) -> str:
    """旧セッションが末尾や監視停止行の直前に付けた計測タグだけ取り除く。"""
    return re.sub(r"(?m)^[ \t]*\[\[interaction:(?:correction|answer|other)\]\][ \t]*(?=\s*(?:^[ \t]*\[\[unwatch\]\]\s*)?\Z)", "", reply).rstrip()


def split_directive(reply: str) -> tuple[str, bool]:
    """(UNWATCH_DIRECTIVE を除いた返答, 監視を止めるか) を返す。最後の行がちょうど UNWATCH_DIRECTIVE のときだけ止める。"""
    body, _, last = reply.rstrip().rpartition("\n")
    if last.strip() == UNWATCH_DIRECTIVE:
        return body.rstrip(), True
    return reply, False


def after(ts, other):
    """other がなければ、どの ts もそれより後とみなす。"""
    return other is None or Decimal(ts) > Decimal(other)


def paused(state: dict, ts: str) -> bool:
    """投稿 ts の時点で、メンションのない返信への反応を止めているか。"""
    stopped, mentioned = state.get("unwatched_at"), state.get("mentioned_at")
    if stopped is None or not after(ts, stopped):
        return False
    resumed = mentioned is not None and after(mentioned, stopped) and not after(mentioned, ts)
    return not resumed


def unread_from(state: dict, ts: str) -> str | None:
    """再開時に渡す未読の範囲を同じ時点の監視状態で決める。"""
    start = state.get("unread_from")
    return start if start is not None and after(ts, start) and not paused(state, ts) else None
