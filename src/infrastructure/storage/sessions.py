"""Slack スレッドと CLI セッションの対応表（runtime/state/sessions.json）。

キーは "チャンネルID:スレッドts"。1 つのスレッドで Claude と Codex を切り替えられるよう、実行先ごとにセッションを持つ。
- backend: いまの実行先（claude・codex）。別の実行先のモデルを指定すると切り替わり、指定のない返信はこの実行先で続ける。
  モデルの指定はその投稿だけに効き、指定のない返信は、実行先が合えばチャンネルの既定、合わなければ実行先の既定のモデルを使う
- claude・codex: 実行先ごとのセッション ID（まだ始めていなければ None か、キーがない）
- note_versions: 渡した研究メモの項目ごとのハッシュ。
- seen: 実行先ごとに、最後にターンを終えた時刻（Slack の ts と同じ形）。自動報告の投稿時刻（report）と合わせて引き継ぎの範囲を決める（handoff.py）
登録済みのスレッドではメンションなしでも応じる。
"""

import hashlib
import json
import threading
from decimal import Decimal

from ...domain import sessions as history
from ...domain.models import DEFAULT_MODEL, Model, select_alias
from ..settings.config import SESSIONS_FILE
from ..settings.models import catalog
from .files import write_atomic

_lock = threading.Lock()


def thread_key(channel: str, thread_ts: str) -> str:
    return f"{channel}:{thread_ts}"


def backend(model: str | Model) -> str:
    return model.backend if isinstance(model, Model) else catalog.current()[model].backend


def load() -> dict:
    if not SESSIONS_FILE.exists():
        return {}
    return json.loads(SESSIONS_FILE.read_text())


def _write(sessions):
    write_atomic(SESSIONS_FILE, json.dumps(sessions, indent=2))


def _entry(raw):
    """書き換えてよい写しを返す（まだないスレッドなら空の表）。"""
    return {**(raw or {}), "seen": dict((raw or {}).get("seen") or {})}


def registered_backend(key: str) -> str | None:
    """メンションのない返信では、登録の確認と同時に実行先を取得する。"""
    return load().get(key, {}).get("backend")


def get(key: str, model: str | Model | None = None) -> str | None:
    """model の実行先のセッション ID。model がなければ、いまの実行先のもの。"""
    if key not in (sessions := load()):
        return None
    entry = _entry(sessions[key])
    return entry.get(backend(model) if model else entry["backend"])


def save(key: str, session_id: str, model: str | Model = DEFAULT_MODEL) -> None:
    with _lock:
        sessions = load()
        entry = _entry(sessions.get(key))
        if key not in sessions:
            entry["backend"] = backend(model)
        name = backend(model)
        if entry.get(name) != session_id:
            entry.get("note_versions", {}).pop(name, None)
            if name == "codex":
                entry.pop("codex_usage", None)
        entry[name] = session_id
        sessions[key] = entry
        _write(sessions)


def exchange_codex_usage(key: str, session: str, totals: list[int] | None = None) -> list[int] | None:
    """再開前に前回値を取り出し、完了時に新しい累計を残す。中断した回の前後で差を取らない。"""
    with _lock:
        sessions = load()
        entry = sessions.get(key)
        if not entry or entry.get("codex") != session:
            return None
        previous = entry.pop("codex_usage", None)
        if totals is not None:
            entry["codex_usage"] = totals
        if previous is not None or totals is not None:
            _write(sessions)
        return previous


def choose_model(models, active: str | None, requested: str | None, channel_default: str | None) -> str:
    selected = select_alias(models, active, requested, channel_default, catalog.default(models))
    if selected not in models:
        raise ValueError("このスレッドのモデルは未設定です。モデル名を指定して再開してください。")
    return selected


def select_model(key: str, model: str | None, channel_default: str | None = None, *, models=None) -> str:
    """このターンのモデルを決めて記録する。指定があればその実行先に切り替え、なければスレッドのモデルを引き継ぐ。"""
    with _lock:
        sessions = load()
        entry = _entry(sessions.get(key))
        models = models or catalog.current()
        selected = choose_model(models, entry.get("backend"), model, channel_default)
        if entry.get("backend") != models[selected].backend:
            sessions[key] = {**entry, "backend": models[selected].backend}
            _write(sessions)
        return selected


def _versions(notes: dict[str, str]) -> dict[str, str]:
    return {key: hashlib.sha256(text.encode()).hexdigest() for key, text in notes.items()}


def for_turn(key: str, model: Model, ts: str) -> history.Session:
    entry = _entry(load().get(key))
    name = model.backend
    return history.Session(
        id=entry.get(name), seen=entry["seen"].get(name),
        handoff=history.handoff_since(entry, name),
        renewal_due=history.renewal_due(entry, name, ts),
        note_versions=entry.get("note_versions", {}).get(name),
    )


def notes_to_send(session: history.Session, resume: str | None, notes: dict[str, str]) -> dict[str, str]:
    """同じセッションが受け取った項目だけ省く。空になった項目も変更として渡す。"""
    previous = session.note_versions
    if not resume or not previous or session.id != resume:
        return notes if any(notes.values()) else {}
    return {k: notes[k] for k, version in _versions(notes).items() if previous.get(k) != version}


def mark_report(key: str, ts: str) -> None:
    """次の会話への引き継ぎ用に投稿時刻だけを残す。"""
    with _lock:
        sessions = load()
        if key in sessions:
            seen = sessions[key].setdefault("seen", {})
            if Decimal(ts) > Decimal(seen.get("report", "0")):
                seen["report"] = ts
                _write(sessions)


def mark_seen(key: str, model: str | Model, ts: str, *, notes: dict[str, str] | None = None) -> None:
    """model の実行先が、ts までのやりとりを見たと記録する。"""
    with _lock:
        sessions = load()
        entry = _entry(sessions.get(key))
        name = backend(model)
        if not entry.get(name):
            return
        if Decimal(entry["seen"].get(name) or 0) < Decimal(ts):
            entry["seen"][name] = ts
            if notes is None:
                entry.get("note_versions", {}).pop(name, None)
            else:
                entry.setdefault("note_versions", {})[name] = _versions(notes)
        sessions[key] = entry
        _write(sessions)
