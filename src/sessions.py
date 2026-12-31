"""Slack のスレッドごとに CLI と作業場を照合してセッションを再開する。"""

import threading

from . import state_file
from .config import SESSIONS_FILE

_lock = threading.Lock()


def thread_key(channel, thread_ts):
    return f"{channel}:{thread_ts}"


def load():
    return state_file.read(SESSIONS_FILE)


def is_registered(key):
    return key in load()


def _providers(sessions, key):
    # 未使用のスレッドや権限の記録がない旧 ID は、新しい会話から始める。
    entry = sessions.get(key)
    return entry if isinstance(entry, dict) else {}


def for_turn(key, provider, scope, owner, target, *, review, prior_review):
    """本人だけに見せた相談を含む CLI の履歴は、以後も本人だけが再開する。"""
    personal = [*scope, {"owner": owner, "target": target}]
    record = _providers(load(), key).get(provider, {})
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
    with _lock:
        sessions = load()
        current = _providers(sessions, key)
        record = {"id": session_id}
        if scope is not None:
            record["scope"] = scope
        if current.get(provider) == record:
            return
        current[provider] = record
        sessions[key] = current
        state_file.write(SESSIONS_FILE, sessions)


def register(key):
    with _lock:
        sessions = load()
        if key not in sessions:
            sessions[key] = None
            state_file.write(SESSIONS_FILE, sessions)


def detach(key, provider):
    """今回の入力を含む CLI だけを切り離し、スレッドへの返信は引き続き受け取る。"""
    with _lock:
        sessions = load()
        current = _providers(sessions, key)
        if provider in current:
            del current[provider]
            state_file.write(SESSIONS_FILE, sessions)
