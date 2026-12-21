"""スレッドごとの状態（runtime/state/threads.json）。CLI のセッションの外で、assistant がスレッドについて覚えておくこと。

1 つのスレッドで研究を進めると、ターンがいくつも続く。ターンをまたいで要るものをここに置く。
- plan: 段取りのメッセージ（plan.py）
- brief: スレッドの題（conversation.thread_brief）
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
from pathlib import Path

from ..settings.config import THREADS_FILE
from .experiments import RegistrationError, watch
from .files import write_atomic

log = logging.getLogger(__name__)
_lock = threading.RLock()
# 実行中のターンだけを監視対象にする。復旧用ファイルに残った古い依頼では報告を待たせない。
_active: dict[tuple[str, str], tuple[str, str, str, Path]] = {}


def _load():
    try:
        state = json.loads(THREADS_FILE.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict) or any(not isinstance(item, dict) for item in state.values()):
        raise ValueError("threads.json の形式が正しくありません。元の記録を保全して復元してください。")
    return state


def _write(state):
    write_atomic(THREADS_FILE, json.dumps(state, ensure_ascii=False, indent=2))


def get(key: str) -> dict:
    with _lock:
        return _load().get(key, {})


def change(key: str, fields: Callable[[dict], dict]) -> dict:
    """同じロック内で最新の記録を一度読み、指定された項目だけを書き戻す。"""
    with _lock:
        state = _load()
        entry = state.setdefault(key, {})
        if changes := fields(entry):
            entry.update(changes)
            _write(state)
        return entry


def update(key: str, **fields: object) -> None:
    change(key, lambda _: fields)


@contextmanager
def record_turn(key: str, ts: str, **record: object) -> Generator[dict, None, None]:
    """依頼を受けてから終わるまで、記録を残す。ts はその依頼のメッセージ。

    プロセスの停止と監視登録の失敗では、次回の起動で実験と照合できるように記録を残す。
    """
    entry = change(key, lambda entry: {"turns": {**entry.get("turns", {}), ts: record}})
    folder, user = record.get("job_dir"), record.get("user")
    if isinstance(folder, str) and isinstance(user, str) and not record.get("report"):
        with _lock:
            _active[key, ts] = key, str(record.get("experiment_ts") or ts), user, Path(folder)
    try:
        yield entry
    except RegistrationError:
        raise
    except BaseException:
        end_turn(key, ts)
        raise
    else:
        end_turn(key, ts)
    finally:
        with _lock:
            _active.pop((key, ts), None)


def sending(key: str, ts: str) -> None:
    """返信開始後に停止した通常の依頼は、再実行せず本人の判断を待つ。"""
    def mark(entry):
        turns = entry.get("turns", {})
        if ts not in turns:
            return {}
        return {"turns": {**turns, ts: {**turns[ts], "sending": True}}}

    change(key, mark)


def end_turn(key: str, ts: str) -> None:
    """依頼の記録を消す（もう消えていれば何もしない）。"""
    def remove(entry):
        turns = entry.get("turns", {})
        if ts not in turns:
            return {}
        del turns[ts]
        return {"turns": turns}

    change(key, remove)


def watch_active_turns() -> set[str]:
    """元の返信を待たずに開始・終了を検知する。台帳への追記と報告は返信後に行う。"""
    with _lock:
        turns = list(_active.values())
    active = set()
    for key, origin, user, folder in turns:
        active.add(f"{key}:{origin}")
        try:
            if (folder / "started.json").exists() or (folder / "result.json").exists():
                channel, thread_ts = key.split(":", 1)
                watch(channel=channel, thread_ts=thread_ts, ts=origin, user=user, folder=folder)
        except (OSError, ValueError) as error:
            log.warning("early experiment registration deferred (%s)", type(error).__name__)
    return active


def active_count(channel: str, user: str, exclude_ts: str) -> int:
    with _lock:
        return sum(1 for key, state in _load().items() if key.startswith(channel + ":")
                   for ts, turn in state.get("turns", {}).items() if ts != exclude_ts and turn.get("user") == user)


def take_unfinished_turns(before_clear: Callable[[dict], None] | None = None) -> dict[str, dict[str, dict]]:
    """監視を復元してから再開権を確保する。再開前の再停止でも記録を失わない。"""
    with _lock:
        state = _load()
        unfinished = {key: thread["turns"] for key, thread in state.items() if thread.get("turns")}
        if unfinished:
            if before_clear:
                before_clear(unfinished)
            for key, turns in unfinished.items():
                state[key]["turns"] = {ts: {**turn, "resumed": True} for ts, turn in turns.items()}
            _write(state)
        return unfinished
