"""Slack での承認の状態（runtime/state/approvals.json）。

ガード（guard.py。Claude Code のフックとして別プロセスで動く）と assistant の両方が読み書きするので、
ファイルロックをかけて扱う。スレッドごとに次の 2 つを持つ。
- pending: 承認待ちのコマンド。ガードが積み、assistant がスレッドで承認を求める。
  その操作をせずに済ませるときは、Claude が agent-approval で取り下げる（取り下げたものは、assistant がスレッドに出さない）
- granted: 承認済みで、まだ実行していないコマンド。1 回実行すると消え、GRANT_TTL_SEC を過ぎても消える
コマンドは全文の SHA-256 で照合する（承認したものと 1 文字でも違えば、承認し直しになる）。
フックから assistant の設定（.env）を読まずに使えるよう、標準ライブラリだけで書く。
"""

import hashlib
import json
import os
import secrets
import time
from collections.abc import Collection
from contextlib import contextmanager
from pathlib import Path

from ...domain import approvals as policy
from ...domain.commands import launch_pattern
from ..settings.contracts import EXPERIMENT_DIR_ENV, EXPERIMENT_WRAPPER, ROOT_DIR
from .experiment_state import marker
from .files import append_json, exclusive, write_atomic

# 既定は assistant の runtime/（config.RUNTIME_DIR と同じ場所）。試すときは AGENT_RUNTIME で差し替える
RUNTIME_DIR = Path(os.environ.get("AGENT_RUNTIME") or ROOT_DIR / "runtime")
STATE_FILE = RUNTIME_DIR / "state" / "approvals.json"
LOCK_FILE = RUNTIME_DIR / "state" / "approvals.lock"
# ガードの判定と規則名だけを記録する。
LOG_FILE = RUNTIME_DIR / "logs" / "guard.log"


@contextmanager
def _state():
    with exclusive(LOCK_FILE):
        state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
        yield state
        state = {k: v for k, v in state.items() if v["pending"] or v["granted"]}
        write_atomic(STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2))


def _entry(state, thread):
    return policy.entry_for(state, thread, time.time())


def _scope(command):
    # 同じ起動行でも、変数の展開先が違う依頼に承認を流用しない。
    result = _launch_result(command)
    directory = os.environ.get(EXPERIMENT_DIR_ENV) if result == f'"${EXPERIMENT_DIR_ENV}/result.json"' else None
    return {"owner": os.environ.get("AGENT_USER", ""), "workspace": os.environ.get("AGENT_APPROVAL_DIR", ""),
            "experiment_dir": directory}


def _launch_result(command):
    launch = launch_pattern(str(EXPERIMENT_WRAPPER)).match(command)
    return launch["result"] if launch else None


def _request(entry, command, reason, now):
    return policy.request(entry, command, reason, now, lambda: secrets.token_hex(3), **_scope(command))


def consume_or_request(thread: str, command: str, reason: str) -> str | None:
    """承認の消費と未承認時の登録を同じロックで扱う。消費できたら None。"""
    with _state() as state:
        now = time.time()
        entry = policy.entry_for(state, thread, now)
        if policy.consume(entry, command, **_scope(command)):
            return None
        return _request(entry, command, reason, now)


def request(thread: str, command: str, reason: str) -> str:
    with _state() as state:
        return _request(_entry(state, thread), command, reason, time.time())


def consume(thread: str, command: str) -> bool:
    with _state() as state:
        return policy.consume(_entry(state, thread), command, **_scope(command))


def _read() -> dict:
    # ファイルは原子的に置き換える。表示用の読み取りでロックや再保存は要らない。
    try:
        return json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return {}


def pending(thread: str) -> list[dict]:
    return _read().get(thread, {}).get("pending", [])


def waiting(channel: str, owner: str, work: Path):
    for thread, entry in _read().items():
        if thread.startswith(channel + ":"):
            for item in entry.get("pending", []):
                if item.get("owner") == owner and item.get("workspace") == str(work):
                    yield thread, item


def approve(thread: str, ids: Collection[str] | None = None) -> list[dict]:
    """承認待ちを承認済みにして、承認したものを返す。ids を渡すと、その承認 ID のものだけ。"""
    with _state() as state:
        return policy.grant(_entry(state, thread), ids, time.time())


def withdraw(thread: str, ids: Collection[str] | None = None) -> list[dict]:
    """承認待ちを取り下げて、取り下げたものを返す（却下されたときや、操作が不要になったとき）。ids を渡すと、その承認 ID のものだけ。"""
    with _state() as state:
        entry = _entry(state, thread)
        items, entry["pending"] = policy.split(entry["pending"], ids)
        return items


def log_decision(thread: str, verdict: str, *, rule: str = "", request_id: str = "") -> None:
    append_json(LOG_FILE, {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"), "verdict": verdict, "rule": rule, "id": request_id,
        "thread": hashlib.sha256(thread.encode()).hexdigest()[:16] if thread else "",
    })


def withdraw_requests(thread: str, ids: Collection[str]) -> list[str]:
    """エージェントが、自分のスレッドの承認依頼を取り下げる。"""
    items = withdraw(thread, ids)
    for item in items:
        log_decision(thread, "withdrawn", request_id=item["id"])
    # 同じターンで起動し直せるよう、停止の判断はターン終了時まで待つ。
    if items and (directory := os.environ.get(EXPERIMENT_DIR_ENV)):
        folder = Path(directory)
        result = str(folder / "result.json")
        paths = (result, f'"{result}"', f"'{result}'")
        if marker(folder, "watch.json") and any(item.get("experiment_dir") == directory or _launch_result(item["command"]) in paths for item in items):
            write_atomic(folder / "withdrawn.json", '{"withdrawn":true}\n')
    return [item["id"] for item in items]
