"""Slack での承認の状態（runtime/approvals.json）。

ガード（guard.py。Claude Code のフックと Codex のローカルツールから呼ぶ）と bot の両方が読み書きするので、
ファイルロックをかけて扱う。スレッドごとに次の 2 つを持つ。
- pending: 承認待ちのコマンド。ガードが積み、bot がスレッドで承認を求める。
  その操作をせずに済ませるときは、モデルが agent-approval で取り下げる（取り下げたものは、bot がスレッドに出さない）
- granted: Slack のボタンで明示的に承認済みのコマンド。1 回実行すると消え、GRANT_TTL_SEC を過ぎても消える
作業場・プロファイル・許可利用者・モデルの組み合わせとコマンド全文を照合する。
フックから bot の設定（.env）を読まずに使えるよう、標準ライブラリだけで書く。
"""

import argparse
import fcntl
import hashlib
import json
import os
import secrets
import sys
import time
from contextlib import contextmanager
from pathlib import Path

# 既定は bot の runtime/（config.RUNTIME_DIR と同じ場所）。試すときは AGENT_RUNTIME で差し替える
RUNTIME_DIR = Path(os.environ.get("AGENT_RUNTIME") or Path(__file__).resolve().parents[1] / "runtime")
STATE_FILE = RUNTIME_DIR / "approvals.json"
LOCK_FILE = RUNTIME_DIR / "approvals.lock"
# ガードが止めたコマンドの記録。毎回承認しているものを許可に移すときの材料にする
LOG_FILE = RUNTIME_DIR / "guard.log"
GRANT_TTL_SEC = 3600


def _digest(command):
    scope = os.environ.get("AGENT_SCOPE", "")
    return hashlib.sha256(f"{scope}\0{command}".encode()).hexdigest()


@contextmanager
def _state():
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
        yield state
        # 空になったスレッドは消す
        state = {k: v for k, v in state.items() if v["pending"] or v["granted"]}
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2))


def _entry(state, thread):
    entry = state.setdefault(thread, {"pending": [], "granted": []})
    now = time.time()
    # 旧版の承認は、返信とボタンのどちらで許可されたか分からないため引き継がない。
    entry["granted"] = [g for g in entry["granted"] if g.get("button") is True and g["until"] > now]
    return entry


def request(thread, command, reason):
    """承認待ちに積み、承認 ID を返す（同じコマンドがすでに待っていれば、その ID）。"""
    digest = _digest(command)
    with _state() as state:
        entry = _entry(state, thread)
        for item in entry["pending"]:
            if item["hash"] == digest:
                return item["id"]
        item = {
            "id": secrets.token_hex(3),
            "hash": digest,
            "scope": os.environ.get("AGENT_SCOPE"),
            "command": command,
            "reason": reason,
            "at": time.time(),
        }
        entry["pending"].append(item)
        return item["id"]


def consume(thread, command):
    """承認済みのコマンドなら、その承認を使い切って True を返す。"""
    digest = _digest(command)
    with _state() as state:
        entry = _entry(state, thread)
        for grant in entry["granted"]:
            if grant["hash"] == digest:
                entry["granted"].remove(grant)
                return True
        return False


def pending(thread):
    with _state() as state:
        return list(_entry(state, thread)["pending"])


def _split(pending, ids):
    """承認待ちを (答えるもの, 残すもの) に分ける。"""
    return [item for item in pending if item["id"] in ids], [item for item in pending if item["id"] not in ids]


def approve(thread, ids, *, button=False):
    """Slack に掲示し、ボタン操作を照合した ID だけを承認済みにする。"""
    if button is not True:
        return []
    with _state() as state:
        entry = _entry(state, thread)
        items, rest = _split(entry["pending"], ids)
        # 一部を取り下げた後、元の一括承認ボタンで残りだけを許可しない。
        if len(items) != len(ids):
            return []
        entry["pending"] = rest
        until = time.time() + GRANT_TTL_SEC
        entry["granted"] += [{"hash": item["hash"], "until": until, "button": True} for item in items]
        return items


def revoke_unused(thread, items):
    """承認直後の実行で使わなかった許可を、次の依頼に持ち越さない。"""
    hashes = {item["hash"] for item in items}
    with _state() as state:
        entry = _entry(state, thread)
        entry["granted"] = [grant for grant in entry["granted"] if grant["hash"] not in hashes]


def withdraw(thread, ids=None):
    """承認待ちを取り下げて、取り下げたものを返す（却下・変更・取り消し時）。ids を渡すと、その承認 ID のものだけ。"""
    with _state() as state:
        entry = _entry(state, thread)
        items, entry["pending"] = (entry["pending"], []) if ids is None else _split(entry["pending"], ids)
        return items


def log(record):
    """ガードの判定を guard.log に 1 行 1 件の JSON で残す。"""
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_FILE, "a") as f:
        f.write(json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S"), **record}, ensure_ascii=False) + "\n")


def main():
    """agent-approval: 承認の依頼を Claude が取り下げる。承認はできない（答えるのは Slack の利用者だけ）。"""
    parser = argparse.ArgumentParser(prog="agent-approval", description="ガードが止めたコマンドの承認の依頼を取り下げる")
    parser.add_argument("--withdraw", nargs="+", required=True, metavar="ID", help="取り下げる承認 ID（ガードの返事にある）")
    args = parser.parse_args()
    thread = os.environ.get("AGENT_THREAD")
    if not thread:
        sys.exit("agent-approval は bot から動かした Claude の中でだけ使える（AGENT_THREAD がない）")
    items = withdraw(thread, args.withdraw)
    for item in items:
        log({"thread": thread, "verdict": "withdrawn", "id": item["id"], "command": item["command"][:2000]})
    if items:
        print(f"取り下げた: {' '.join(item['id'] for item in items)}。承認の案内はスレッドに出さない（出していたら、このターンの終わりに消す）")
    if missing := [i for i in args.withdraw if i not in {item["id"] for item in items}]:
        sys.exit(f"このスレッドの承認待ちにない: {' '.join(missing)}")


if __name__ == "__main__":
    main()
