"""Slack での承認の状態（runtime/approvals.json）。

ガード（guard.py。Claude Code のフックと Codex のローカルツールから呼ぶ）と bot の両方が読み書きするので、
ファイルロックをかけて扱う。スレッドごとに次の 2 つを持つ。
- pending: 承認待ちのコマンド。ガードが積み、bot がスレッドで承認を求める。
  その操作をせずに済ませるときは、モデルが agent-approval で取り下げる（取り下げたものは、bot がスレッドに出さない）
- granted: Slack のボタンで明示的に承認済みのコマンド。1 回実行すると消え、GRANT_TTL_SEC を過ぎても消える
依頼者・作業場・プロファイル・許可利用者・モデルの組み合わせとコマンド全文を照合する。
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

from . import state_file

# 既定は bot の runtime/（config.RUNTIME_DIR と同じ場所）。試すときは AGENT_RUNTIME で差し替える
RUNTIME_DIR = Path(os.environ.get("AGENT_RUNTIME") or Path(__file__).resolve().parents[1] / "runtime")
STATE_FILE = RUNTIME_DIR / "approvals.json"
LOCK_FILE = RUNTIME_DIR / "approvals.lock"
# ガードが止めたコマンドの記録。毎回承認しているものを許可に移すときの材料にする
LOG_FILE = RUNTIME_DIR / "guard.log"
GRANT_TTL_SEC = 3600


def _digest(command):
    scope = os.environ.get("AGENT_SCOPE", "")
    owner = os.environ.get("AGENT_OWNER", "")
    return hashlib.sha256(f"{owner}\0{scope}\0{command}".encode()).hexdigest()


@contextmanager
def _locked_state():
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield state_file.read(STATE_FILE)


def expire_grants():
    """再起動前の実行許可は持ち越さず、まだ判断されていない依頼は残す。"""
    with _locked_state() as state:
        if any(item["granted"] for item in state.values()):
            state_file.write(STATE_FILE, {key: {**item, "granted": []} for key, item in state.items()
                                         if item["pending"]})


@contextmanager
def _entry(thread):
    """期限切れを除き、今回のスレッドに変化があったときだけ保存する。"""
    with _locked_state() as state:
        previous = state.get(thread, {"pending": [], "granted": []})
        now = time.time()
        entry = {
            "pending": [item for item in previous["pending"] if item.get("owner")],
            "granted": [g for g in previous["granted"]
                        if g.get("owner") and g.get("button") is True and g["until"] > now],
        }
        yield entry
        if entry != previous:
            if entry["pending"] or entry["granted"]:
                state[thread] = entry
            else:
                state.pop(thread, None)
            state_file.write(STATE_FILE, state)


def request(thread, command, reason):
    """同じ依頼者・実行先・コマンドで承認待ちなら、既存の ID を返す。"""
    digest = _digest(command)
    with _entry(thread) as entry:
        for item in entry["pending"]:
            if item["hash"] == digest:
                return item["id"]
        item = {
            "id": secrets.token_hex(3),
            "owner": os.environ["AGENT_OWNER"],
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
    with _entry(thread) as entry:
        for grant in entry["granted"]:
            if grant["hash"] == digest:
                entry["granted"].remove(grant)
                return True
        return False


def pending(thread, *, scope_for=None):
    """各依頼者の現在の実行先を照合し、以前の作業場や権限での依頼を失効させる。"""
    with _entry(thread) as entry:
        if scope_for is not None:
            entry["pending"] = [item for item in entry["pending"] if item.get("scope") == scope_for(item["owner"])]
        return list(entry["pending"])


def pending_ids(threads, owner):
    """一覧用に本人の承認待ちだけを一度の読み取りで返す。実行時は改めて照合する。"""
    with _locked_state() as state:
        return {key: {item["id"]: item.get("scope") for item in state[key]["pending"] if item.get("owner") == owner}
                for key in threads if key in state}


def _split(pending, ids, owner):
    """指定した ID のうち本人の依頼だけを取り出す。"""
    items, rest = [], []
    for item in pending:
        target = items if item["owner"] == owner and item["id"] in ids else rest
        target.append(item)
    return items, rest


def approve(thread, ids, *, owner, button=False):
    """Slack に掲示し、ボタン操作を照合した ID だけを承認済みにする。"""
    if button is not True:
        return []
    with _entry(thread) as entry:
        items, rest = _split(entry["pending"], ids, owner)
        # 一部を取り下げた後、元の一括承認ボタンで残りだけを許可しない。
        if len(items) != len(ids):
            return []
        entry["pending"] = rest
        until = time.time() + GRANT_TTL_SEC
        entry["granted"] += [{"owner": owner, "hash": item["hash"], "until": until, "button": True} for item in items]
        return items


def revoke_unused(thread, items):
    """承認直後の実行で使わなかった許可を、次の依頼に持ち越さない。"""
    hashes = {item["hash"] for item in items}
    with _entry(thread) as entry:
        entry["granted"] = [grant for grant in entry["granted"] if grant["hash"] not in hashes]


def withdraw(thread, ids, *, owner=None):
    """却下時はボタンを押した人、CLI からの取り下げ時は現在の依頼者を照合する。"""
    actor = os.environ.get("AGENT_OWNER") if owner is None else owner
    with _entry(thread) as entry:
        items, entry["pending"] = _split(entry["pending"], ids, actor)
    if owner is None:
        for item in items:
            log({"thread": thread, "verdict": "withdrawn", "id": item["id"], "command": item["command"][:2000]})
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
    if items:
        print(f"取り下げた: {' '.join(item['id'] for item in items)}。承認の案内はスレッドに出さない（出していたら、このターンの終わりに消す）")
    if missing := [i for i in args.withdraw if i not in {item["id"] for item in items}]:
        sys.exit(f"このスレッドの承認待ちにない: {' '.join(missing)}")


if __name__ == "__main__":
    main()
