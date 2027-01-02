"""Slack のスレッドごとに CLI と作業場を照合してセッションを再開する。"""

import json
import logging
import sqlite3

from . import thread_store, threadstate


def thread_key(channel, thread_ts):
    return f"{channel}:{thread_ts}"


def is_registered(key):
    with thread_store.connect(threadstate.THREADS_FILE) as db:
        return db.execute("SELECT 1 FROM sessions WHERE key=?", (key,)).fetchone() is not None


def registered_state(key):
    """登録済みで会話履歴がまだない場合は空の状態、未登録なら None を返す。"""
    with thread_store.connect(threadstate.THREADS_FILE) as db:
        row = db.execute(
            "SELECT threads.data FROM sessions LEFT JOIN threads USING (key) WHERE sessions.key=?",
            (key,),
        ).fetchone()
    if row is None:
        return None
    return json.loads(row[0]) if row[0] is not None else {}


def register(key):
    with thread_store.connect(threadstate.THREADS_FILE, write=True) as db:
        db.execute("INSERT INTO sessions VALUES (?, '{}') ON CONFLICT(key) DO NOTHING", (key,))


def register_posted(key):
    """実験や週報を止めず、DB が一時的に使えない場合は登録だけを再試行する。"""
    for attempt in range(2):
        try:
            return register(key)
        except (OSError, ValueError, sqlite3.Error) as exc:
            if attempt or not isinstance(exc, sqlite3.OperationalError):
                logging.getLogger(__name__).warning("could not register thread %s (%s)", key, type(exc).__name__)
                return


def _providers(db, key):
    # 未使用のスレッドや権限の記録がない旧 ID は、新しい会話から始める。
    row = db.execute("SELECT data FROM sessions WHERE key=?", (key,)).fetchone()
    entry = json.loads(row[0]) if row else None
    return entry if isinstance(entry, dict) else {}


def get(key):
    with thread_store.connect(threadstate.THREADS_FILE) as db:
        return _providers(db, key)


def for_turn(key, provider, scope, owner, target, *, review, prior_review):
    """本人だけに見せた相談を含む CLI の履歴は、以後も本人だけが再開する。"""
    personal = [*scope, {"owner": owner, "target": target}]
    record = get(key).get(provider, {})
    if record.get("scope") == personal:
        return record["id"], personal
    if prior_review:
        # 他の参加者が同じ CLI を使った後は、本人の相談も含めた直近の会話から再開する。
        return None, personal
    session = record.get("id") if record.get("scope") == scope else None
    if review and session:
        # CLI に質問を渡した直後に中断しても、他の参加者が同じ履歴を開かないよう先に保存する。
        save(key, session, provider, personal)
    return session, personal if review else scope


def save(key, session_id, provider="claude", scope=None):
    record = {"id": session_id}
    if scope is not None:
        record["scope"] = scope
    with thread_store.connect(threadstate.THREADS_FILE, write=True) as db:
        current = _providers(db, key)
        if current.get(provider) != record:
            current[provider] = record
            thread_store.put_sessions(db, key, current)


def detach(key, provider):
    """今回の入力を含む CLI だけを切り離し、スレッドへの返信は引き続き受け取る。"""
    with thread_store.connect(threadstate.THREADS_FILE, write=True) as db:
        current = _providers(db, key)
        if provider in current:
            del current[provider]
            thread_store.put_sessions(db, key, current)
