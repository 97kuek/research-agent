"""スレッドごとの状態（runtime/threads.json）。CLI のセッションの外で、bot がスレッドについて覚えておくこと。

1 つのスレッドで研究を進めると、ターン（Slack の依頼を処理する単位）がいくつも続く。ターンをまたいで要るものをここに置く。
- brief: スレッドの題と URL（bot.thread_brief）
- review_questions: 本人にだけ表示した棚卸しの質問と時刻。通常の会話とは分けて持つ。
- mentions_only, watch_since, watch_pauses: 現在の返信設定、最後の指定時刻、自動返信を止めた期間
- turns: 受けたのに、まだ終わっていない依頼（順番待ちも含む）。bot が途中で止まるとここに残り、次の起動で続きをさせる（bot.resume_thread）
- replies: モデルの処理が終わり、Slack の受領を待っている通常の返信。再起動後も配信だけを続ける。
- approval_messages: 答えを待っている承認の依頼のメッセージ（{"ts": メッセージ, "ids": 承認 ID}）。答えが出たときと、エージェントが取り下げたときに消す（bot.clear_approval_messages）
"""

import json
import logging
import threading
from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal
from functools import lru_cache

from . import state_file
from .config import THREADS_FILE
from .prompts import render

_lock = threading.Lock()
log = logging.getLogger(__name__)


def _load():
    # 読み取れない記録を新規扱いすると、次の投稿で全チャンネルの状態が上書きされる。
    return state_file.read(THREADS_FILE)


@contextmanager
def edit(key):
    """同じスレッドへの更新が重なっても、先の変更を上書きしない。"""
    with _lock:
        state = _load()
        yield state.setdefault(key, {})
        state_file.write(THREADS_FILE, state)


def get(key):
    with _lock:
        return _load().get(key, {})


def channel_threads(channel):
    """判断待ちを探すため、現在のチャンネルのスレッドを一度だけ読む。"""
    with _lock:
        return {key: value for key, value in _load().items() if key.startswith(channel + ":")}


def _after_watch_change(state, ts):
    since = state.get("watch_since")
    return not since or Decimal(ts) > Decimal(since)


def accepts_reply(state, ts):
    """再開後に遅れて届いた停止期間中の投稿にも応答しない。"""
    return not state.get("mentions_only") and _after_watch_change(state, ts)


def watch_pauses(state):
    """停止と再開の時刻の組。停止中の区間だけ終わりを空にする。"""
    if "watch_pauses" in state:
        return state["watch_pauses"]
    # 旧版は最後の変更時刻だけを持つ。再開済みなら開始時刻が不明なため、再開前を保護する。
    since = state.get("watch_since")
    if state.get("mentions_only"):
        return [[since or "0", None]]
    return [["0", since]] if since else []


def set_watch(key, ts, *, enabled):
    """遅延や再送があっても、新しい指示を優先する。"""
    with edit(key) as thread:
        if not _after_watch_change(thread, ts):
            return False
        pauses = watch_pauses(thread)
        if thread.get("mentions_only"):
            if enabled:
                pauses[-1][1] = ts
        elif not enabled:
            pauses.append([ts, None])
        thread.update(mentions_only=not enabled, watch_since=ts, watch_pauses=pauses)
        return True


def _needs_poll(run):
    phase = run.get("phase")
    if phase == "sent":
        return bool(run.get("result_card") or run.get("followup"))
    if phase == "not_started":
        return "cancel_pending" in run
    return phase != "unconfirmed"


@lru_cache(maxsize=1)
def _pending(path, revision):
    """同じ版の監視に使う情報だけを残す。会話や配信済みの実験は保持しない。"""
    runs, replies = {}, []
    for key, state in state_file.read(path).items():
        if not isinstance(state, dict):
            log.warning("invalid thread record for %s", key)
            continue
        run = state.get("experiment")
        cards = state.get("experiment_cards")
        if run and isinstance(run, dict) and not _needs_poll(run):
            run = None
        if run or cards:
            runs[key] = {"experiment": run, "experiment_cards": cards or {}}
        queued = state.get("replies", {})
        if not isinstance(queued, dict):
            log.warning("invalid reply queue for %s", key)
            continue
        for ts, reply in queued.items():
            if isinstance(reply, dict) and isinstance(reply.get("retry_at", 0), (int, float)):
                replies.append((key, ts, reply.get("retry_at", 0)))
            else:
                log.warning("invalid reply deadline for %s", key)
    return runs, replies


def _poll_snapshot():
    # ファイルの置き換えと外部での編集の両方を検出する。更新・承認時は常に _load で読み直す。
    with _lock:
        try:
            info = THREADS_FILE.stat()
        except FileNotFoundError:
            return {}, []
        return _pending(THREADS_FILE, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


def experiment_threads():
    """監視側が記録を書き換えても、次の確認には未保存の変更を渡さない。"""
    runs, _ = _poll_snapshot()
    return deepcopy(runs)


def experiments():
    """週報や実験ノートの照合には、配信済みを含む全履歴を返す。"""
    with _lock:
        return {key: run for key, state in _load().items() if (run := state.get("experiment"))}


def update(key, **fields):
    with edit(key) as thread:
        thread.update(fields)


@contextmanager
def turn(key, ts, **record):
    """依頼を受けてから終わるまで、記録を残す。ts はその依頼のメッセージ。

    例外で抜けても消す。bot のプロセスが死んだときだけ、記録が残る（シグナルで死ぬと finally は走らない）。
    """
    with edit(key) as thread:
        thread.setdefault("turns", {})[ts] = record
    try:
        yield
    finally:
        end_turn(key, ts)


def end_turn(key, ts):
    """依頼の記録を消す（もう消えていれば何もしない）。"""
    with _lock:
        state = _load()
        turns = state.get(key, {}).get("turns", {})
        if ts in turns:
            del turns[ts]
            state_file.write(THREADS_FILE, state)


def due_replies(now):
    _, replies = _poll_snapshot()
    return [(key, ts) for key, ts, retry_at in replies if retry_at <= now]


def take_unfinished_turns():
    """記録が残っている依頼を {スレッド: {ts: 記録}} で取り出して消す。

    続きを動かす前に消すので、続きの途中で落ちるのを繰り返しても、同じ記録から何度も動くことはない。
    """
    with _lock:
        state = _load()
        unfinished = {key: thread.pop("turns") for key, thread in state.items() if thread.get("turns")}
        if unfinished:
            state_file.write(THREADS_FILE, state)
        return unfinished


def personal_review(exchange, owner, target):
    review = exchange.get("review")
    if review and exchange["user"] == owner and review["scope"] == target:
        return review


def handoff(key, scope, provider, allowed, *, owner=None, target=None):
    """再開する CLI が知らない会話を渡す。本人にだけ見せた質問は回答と一緒に本人にだけ渡す。"""
    context = get(key).get("context", {})
    if context.get("scope") != scope:
        return "", []
    files = [path for path, user in context.get("files", []) if user in allowed]
    lines = []
    for exchange in context.get("exchanges", []):
        if provider and exchange.get("provider", context.get("provider")) == provider:
            # 再開できた CLI は、自分が最後に答えた時点までの会話を知っている。
            lines.clear()
            continue
        if exchange["user"] not in allowed:
            continue
        if review := personal_review(exchange, owner, target):
            lines.append("この投稿の前に本人にだけ表示した相談: " + review["question"])
        lines.append(exchange["text"])
    if not lines:
        return "", files
    return "\n\n" + render("handoff") + "\n" + "\n".join(lines), files


def _append_exchange(context, ts, provider, user, text, review=None):
    exchanges = context.setdefault("exchanges", [])
    if previous := context.pop("provider", None):
        for row in exchanges:
            row.setdefault("provider", previous)
    entry = dict(ts=ts, provider=provider, user=user, text=text)
    if review:
        entry["review"] = review
    exchanges.append(entry)
    # 本文の配信をやり直したときも、先に届いたボタン操作を元の依頼より後に置く。
    context["exchanges"] = sorted(exchanges, key=lambda row: Decimal(row.get("ts") or "0"))[-6:]


def remember_rejection(key, ts, owner, items):
    """却下は CLI の履歴にない。カードだけ先に届いた場合も、元の権限の会話に加える。"""
    commands = []
    with edit(key) as thread:
        for item in items:
            try:
                # operation_scope は会話の範囲にモデル名、版、操作先を付けたもの。
                scope = json.loads(item.get("scope"))
            except (TypeError, ValueError):
                continue
            if not isinstance(scope, list) or len(scope) <= 3:
                continue
            context = thread.setdefault("context", {"scope": scope[:-3]})
            if scope[:-3] == context.get("scope"):
                commands.append(item["command"])
        if commands:
            text = "依頼者が却下した操作（未実行）: " + json.dumps(commands, ensure_ascii=False)[:1000]
            _append_exchange(thread["context"], ts, None, owner, text)


def remember(key, scope, provider, user, request, reply, files, *, attachments_through=None, review=None, ts=None):
    """Slack での会話を短く保持する。本人だけに見せた相談は共有する本文と分ける。"""
    with edit(key) as thread:
        # 応答を届けるまでは再開に備えて残し、同じターンで新たに表示した相談は消さない。
        questions = thread.get("review_questions", {})
        if review and questions.get(user) == review:
            del questions[user]
            if not questions:
                del thread["review_questions"]
        context = thread.get("context", {})
        # 遅れて届いた回答で添付先や夜間の相談相手を過去に戻さない。
        if ts and context.get("last_ts") and Decimal(ts) <= Decimal(context["last_ts"]):
            return False
        if context.get("scope") != scope:
            context = {"scope": scope}
        context["last_ts"] = ts
        _append_exchange(context, ts, provider, user, f"依頼: {request[:1000]}\n回答: {reply[:3000]}", review)
        known = dict(context.get("files", []))
        known.update((str(path), user) for path in files)
        context["files"] = list(known.items())[-20:]
        context["attachments_through"] = attachments_through
        thread["context"] = context
        return True


def review_targets():
    """チャンネルを最後に利用した本人と、研究フォルダの照合に必要な情報だけを返す。"""
    with _lock:
        state = _load()
    return {key.split(":", 1)[1]: row for key, row in state.items() if key.startswith("_research_review:")}
