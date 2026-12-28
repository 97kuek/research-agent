"""Slack のスレッドごとに CLI と作業場を照合してセッションを再開する。"""

import json
import threading

from .config import SESSIONS_FILE

_lock = threading.Lock()


def thread_key(channel, thread_ts):
    return f"{channel}:{thread_ts}"


def load():
    if not SESSIONS_FILE.exists():
        return {}
    return json.loads(SESSIONS_FILE.read_text())


def is_registered(key):
    return key in load()


def _by_provider(value):
    # 旧形式では ID だけを保存していた。旧 ID を Codex に渡さない。
    if isinstance(value, str):
        return {"claude": {"id": value}}
    return value or {}


def get(key, provider="claude", scope=None):
    record = _by_provider(load().get(key)).get(provider, {})
    if scope is not None and record.get("scope", scope) != scope:
        return None
    return record.get("id")


def save(key, session_id, provider="claude", scope=None):
    with _lock:
        sessions = load()
        current = _by_provider(sessions.get(key))
        current[provider] = {"id": session_id}
        if scope is not None:
            current[provider]["scope"] = scope
        sessions[key] = current
        _write(sessions)


def register(key):
    with _lock:
        sessions = load()
        if key not in sessions:
            sessions[key] = None
            _write(sessions)


def _write(sessions):
    SESSIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
    # ターンの途中でも書くので、書きかけを読んだり、途中で止まって壊したりしないよう、書き終えてから入れ替える
    temp = SESSIONS_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(sessions, indent=2))
    temp.replace(SESSIONS_FILE)
