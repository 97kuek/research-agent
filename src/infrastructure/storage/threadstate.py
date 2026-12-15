"""スレッドごとの状態（runtime/state/threads.json）。Claude のセッションの外で、assistant がスレッドについて覚えておくこと。

1 つのスレッドで研究を進めると、ターン（claude -p の 1 回の実行）がいくつも続く。ターンをまたいで要るものをここに置く。
- plan: 段取りのメッセージ（plan.py）
- brief: スレッドの題と URL（conversation.thread_brief）
- attachment_paths: Codex が後のターンで読み返せる、このスレッドの添付
- turns: 受けたのに、まだ終わっていない依頼（順番待ちも含む）。assistant が途中で止まるとここに残り、次の起動で続きをさせる（assistant.resume_thread）
- approval_messages: 答えを待っている承認の依頼のメッセージ（{"ts": メッセージ, "ids": 承認 ID}）。答えが出たときと、Claude が取り下げたときに消す（approval_messages.clear）
- unwatched_at・mentioned_at・unread_from: メンションのない返信への反応を止めた位置など（watching.py）
"""

import json
import logging
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from decimal import Decimal

from ..settings.config import THREADS_FILE
from .files import write_atomic

log = logging.getLogger(__name__)

_lock = threading.RLock()


def _load():
    if not THREADS_FILE.exists():
        return {}
    try:
        return json.loads(THREADS_FILE.read_text())
    except json.JSONDecodeError:
        log.warning("%s is not valid JSON; starting over", THREADS_FILE)
        return {}


def _write(state):
    write_atomic(THREADS_FILE, json.dumps(state, ensure_ascii=False, indent=2))


def get(key: str) -> dict:
    with _lock:
        return _load().get(key, {})


def update(key: str, **fields: object) -> None:
    with _lock:
        state = _load()
        state.setdefault(key, {}).update(fields)
        _write(state)


def keep_latest(key: str, field: str, ts: str) -> None:
    """ts を記録する。前の記録のほうが新しければ、そのままにする。"""
    with _lock:
        if Decimal(get(key).get(field) or 0) < Decimal(ts):
            update(key, **{field: ts})


@contextmanager
def record_turn(key: str, ts: str, **record: object) -> Generator[None, None, None]:
    """依頼を受けてから終わるまで、記録を残す。ts はその依頼のメッセージ。

    例外で抜けても消す。assistant のプロセスが死んだときだけ、記録が残る（シグナルで死ぬと finally は走らない）。
    """
    with _lock:
        update(key, turns={**get(key).get("turns", {}), ts: record})
    try:
        yield
    finally:
        end_turn(key, ts)


def end_turn(key: str, ts: str) -> None:
    """依頼の記録を消す（もう消えていれば何もしない）。"""
    with _lock:
        turns = get(key).get("turns", {})
        if ts in turns:
            del turns[ts]
            update(key, turns=turns)


def take_unfinished_turns(before_clear: Callable[[dict], None] | None = None) -> dict[str, dict[str, dict]]:
    """記録が残っている依頼を {スレッド: {ts: 記録}} で取り出して消す。

    before_clear があれば、消す前に取り出した記録を渡す。
    続きを動かす前に消すので、続きの途中で落ちるのを繰り返しても、同じ記録から何度も動くことはない。
    """
    with _lock:
        state = _load()
        unfinished = {key: thread.pop("turns") for key, thread in state.items() if thread.get("turns")}
        if unfinished:
            if before_clear:
                before_clear(unfinished)
            _write(state)
        return unfinished
