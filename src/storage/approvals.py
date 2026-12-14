"""Slack での承認の状態（runtime/approvals.json）。

ガード（guard.py。Claude Code のフックとして別プロセスで動く）と assistant の両方が読み書きするので、
ファイルロックをかけて扱う。スレッドごとに次の 2 つを持つ。
- pending: 承認待ちのコマンド。ガードが積み、assistant がスレッドで承認を求める。
  その操作をせずに済ませるときは、Claude が agent-approval で取り下げる（取り下げたものは、assistant がスレッドに出さない）
- granted: 承認済みで、まだ実行していないコマンド。1 回実行すると消え、GRANT_TTL_SEC を過ぎても消える
コマンドは全文の SHA-256 で照合する（承認したものと 1 文字でも違えば、承認し直しになる）。
フックから assistant の設定（.env）を読まずに使えるよう、標準ライブラリだけで書く。
"""

import fcntl
import json
import os
import secrets
import time
from collections.abc import Collection
from contextlib import contextmanager
from pathlib import Path

from ..domain import approvals as policy
from ..settings.contracts import EXPERIMENT_DIR_ENV, ROOT_DIR
from .experiment_state import marker
from .files import write_atomic

# 既定は assistant の runtime/（config.RUNTIME_DIR と同じ場所）。試すときは AGENT_RUNTIME で差し替える
RUNTIME_DIR = Path(os.environ.get("AGENT_RUNTIME") or ROOT_DIR / "runtime")
STATE_FILE = RUNTIME_DIR / "approvals.json"
LOCK_FILE = RUNTIME_DIR / "approvals.lock"
# ガードが止めたコマンドの記録。毎回承認しているものを許可に移すときの材料にする
LOG_FILE = RUNTIME_DIR / "guard.log"


@contextmanager
def _state():
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
        yield state
        state = {k: v for k, v in state.items() if v["pending"] or v["granted"]}
        write_atomic(STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2))


def _entry(state, thread):
    return policy.entry_for(state, thread, time.time())


def consume_or_request(thread: str, command: str, reason: str) -> str | None:
    """承認の消費と未承認時の登録を同じロックで扱う。消費できたら None。"""
    with _state() as state:
        now = time.time()
        entry = policy.entry_for(state, thread, now)
        if policy.consume(entry, command):
            return None
        return policy.request(entry, command, reason, now, lambda: secrets.token_hex(3))


def request(thread: str, command: str, reason: str) -> str:
    with _state() as state:
        return policy.request(_entry(state, thread), command, reason, time.time(), lambda: secrets.token_hex(3))


def consume(thread: str, command: str) -> bool:
    with _state() as state:
        return policy.consume(_entry(state, thread), command)


def pending(thread: str) -> list[dict]:
    # ファイルは原子的に置き換える。表示用の読み取りでロックや再保存は要らない。
    try:
        state = json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return []
    return state.get(thread, {}).get("pending", [])


def approve(thread: str, ids: Collection[str] | None = None) -> list[dict]:
    """承認待ちを承認済みにして、承認したものを返す。ids を渡すと、その承認 ID のものだけ。"""
    with _state() as state:
        return policy.grant(_entry(state, thread), ids, time.time())


def withdraw(thread: str, ids: Collection[str] | None = None) -> list[dict]:
    """承認待ちを取り下げて、取り下げたものを返す（却下されたときや、別の指示が来たとき）。ids を渡すと、その承認 ID のものだけ。"""
    with _state() as state:
        entry = _entry(state, thread)
        items, entry["pending"] = policy.split(entry["pending"], ids)
        return items


def log_decision(record: dict) -> None:
    """ガードの判定を guard.log に 1 行 1 件の JSON で残す。"""
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_FILE, "a") as f:
        f.write(json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S"), **record}, ensure_ascii=False) + "\n")


def withdraw_requests(thread: str, ids: Collection[str]) -> list[str]:
    """エージェントが、自分のスレッドの承認依頼を取り下げる。"""
    items = withdraw(thread, ids)
    for item in items:
        log_decision({"thread": thread, "verdict": "withdrawn", "id": item["id"], "command": item["command"][:2000]})
    # 同じターンで起動し直せるよう、停止の判断はターン終了時まで待つ。
    if items and (directory := os.environ.get(EXPERIMENT_DIR_ENV)):
        folder = Path(directory)
        if marker(folder, "watch.json") and any(str(folder / "result.json") in item["command"] for item in items):
            write_atomic(folder / "withdrawn.json", '{"withdrawn":true}\n')
    return [item["id"] for item in items]
