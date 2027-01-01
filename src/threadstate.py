"""スレッドごとの状態（runtime/threads.sqlite3）。CLI のセッションの外で、bot がスレッドについて覚えておくこと。

1 つのスレッドで研究を進めると、ターン（Slack の依頼を処理する単位）がいくつも続く。ターンをまたいで要るものをここに置く。
- brief: スレッドの題と URL（bot.thread_brief）
- review_question: スレッドで回答を待っている研究方針の相談と投稿時刻。
- mentions_only, watch_since, watch_pauses: 現在の返信設定、最後の指定時刻、自動返信を止めた期間
- turns: 受けたのに、まだ終わっていない依頼（順番待ちも含む）。bot が途中で止まるとここに残り、次の起動で続きをさせる（bot.resume_thread）
- replies: モデルの処理が終わり、Slack の受領を待っている通常の返信。再起動後も配信だけを続ける。
- approval_messages: 答えを待っている承認の依頼のメッセージ（{"ts": メッセージ, "ids": 承認 ID}）。答えが出たときと、エージェントが取り下げたときに消す（approval_cards.clear_approval_messages）
"""

import json
import logging
import time
from contextlib import contextmanager
from decimal import Decimal

from . import thread_store
from .config import THREADS_FILE
from .prompts import render

log = logging.getLogger(__name__)


def initialize():
    thread_store.initialize(THREADS_FILE)


def running():
    return thread_store.running(THREADS_FILE)


@contextmanager
def edit(key):
    """同じスレッドへの更新が重なっても、先の変更を上書きしない。"""
    with thread_store.connect(THREADS_FILE, write=True) as db:
        state = thread_store.read(db, key)
        yield state
        thread_store.put(db, key, state)


def get(key):
    with thread_store.connect(THREADS_FILE) as db:
        return thread_store.read(db, key)


def channel_threads(channel, *, field=None):
    with thread_store.connect(THREADS_FILE) as db:
        return dict(thread_store.channel_rows(db, channel, field=field))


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


def experiment_threads():
    """監視対象の実験とカードだけを返す。週報や実験ノートは全履歴を使う。"""
    with thread_store.connect(THREADS_FILE) as db:
        records = thread_store.pending(db)
    active = {}
    for key, state in records.items():
        run, cards = state.get("experiment"), thread_store.active_cards(state)
        if not thread_store.needs_poll(run):
            run = None
        if run or cards:
            active[key] = {"experiment": run, "experiment_cards": cards}
    return active


def experiments(channel=None):
    return thread_store.experiments(THREADS_FILE, channel)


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


def remember_memory(key, ts, refs):
    """再起動時に作成途中の添付を照合できるよう、本文は含めず参照した版を残す。"""
    if not refs:
        return
    with edit(key) as state:
        if record := state.get("turns", {}).get(ts):
            record["memory"] = refs


def end_turn(key, ts, *, reply_id=None):
    """再開対象から外し、送信に移る提案は同じ書き込みで再実行も止める。"""
    with thread_store.connect(THREADS_FILE, write=True) as db:
        state = thread_store.read(db, key)
        turns = state.get("turns", {})
        if reply_id or ts in turns:
            turns.pop(ts, None)
            if reply_id:
                record_delivery(state, ts, reply_id, "no_retry")
            thread_store.put(db, key, state)


def record_delivery(state, ts, reply_id, status):
    """再接続時に、回答済みの投稿と取り込み済みの追記を二重に扱わない。"""
    deliveries = state.setdefault("deliveries", {})
    deliveries.pop(ts, None)
    deliveries[ts] = {"reply_id": reply_id, "status": status}
    # 短時間に投稿が集中しても、直近1日分はプロセスをまたいで照合する。
    cutoff = time.time() - 86400
    while len(deliveries) > 20:
        first = next(iter(deliveries))
        if float(first) >= cutoff:
            break
        del deliveries[first]


def take_followups(key, ts, reply_id):
    """同じ人の連続した追記だけを、再起動時にも元の依頼と一緒に再開できる形にする。"""
    with edit(key) as state:
        turns = state.get("turns", {})
        first = turns[ts]
        question = state.get("review_question")
        batch = []
        for stamp in sorted(turns, key=Decimal):
            if stamp == ts:
                continue
            item = turns[stamp]
            # 実行中に届いた相談への返事は、元の依頼への追記にせず質問と一緒に次のターンで渡す。
            if (question and question["scope"] == first["target"]
                    and Decimal(ts) <= Decimal(question["ts"]) < Decimal(stamp)):
                break
            if (Decimal(stamp) <= Decimal((first["followups"] or [ts])[-1]) or not accepts_reply(state, stamp)
                    or not item.get("automatic") or not item.get("deferred_history")
                    or item.get("approved") or item.get("resumed")
                    or any(item[k] != first[k] for k in ("user", "model", "effort", "scope", "target"))):
                break
            batch.append((stamp, turns.pop(stamp)))
            first["prompt"] += "\n\n【追記】\n" + item["prompt"]
            first["files"].extend(item["files"])
            first["followups"].append(stamp)
            record_delivery(state, stamp, reply_id, "grouped")
        return batch


def due_replies(now):
    with thread_store.connect(THREADS_FILE) as db:
        records = thread_store.pending(db)
    due = []
    for key, state in records.items():
        queued = state.get("replies", {})
        if not isinstance(queued, dict):
            log.warning("invalid reply queue for %s", key)
            continue
        for ts, reply in queued.items():
            if not isinstance(reply, dict) or not isinstance(reply.get("retry_at", 0), (int, float)):
                log.warning("invalid reply deadline for %s", key)
            elif reply.get("retry_at", 0) <= now:
                due.append((key, ts))
    return due


def take_unfinished_turns():
    """取り出しと削除を一括で確定し、中断した依頼の再開を1回に限る。"""
    unfinished = {}
    with thread_store.connect(THREADS_FILE, write=True) as db:
        for key, state in thread_store.pending(db).items():
            if state.get("turns"):
                # 旧版で処理中と配信記録が両方残った場合は、配信だけを続ける。
                for ts, entry in state.pop("turns").items():
                    prior = state.get("deliveries", {}).get(ts)
                    if ts in state.get("replies", {}) or (prior and prior.get("status") != "interrupted"):
                        continue
                    unfinished.setdefault(key, {})[ts] = entry
                    record_delivery(state, ts, None, "interrupted")
                thread_store.put(db, key, state)
    return unfinished


def personal_review(exchange, owner, target):
    review = exchange.get("review")
    if review and not review.get("shared") and exchange["user"] == owner and review["scope"] == target:
        return review


def handoff(key, scope, provider, allowed, *, owner=None, target=None):
    """再開する CLI が知らない会話を渡す。旧版の個人宛ての質問は本人に限る。"""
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
        review = exchange.get("review")
        if review and review.get("shared") and review["scope"] == target:
            lines.append("スレッドでの研究方針の相談: " + review["question"])
        elif personal_review(exchange, owner, target):
            lines.append("この投稿の前に本人にだけ表示した相談: " + review["question"])
        lines.append(exchange["text"])
    if not lines:
        return "", files
    return "\n\n" + render("handoff") + "\n" + "\n".join(lines), files


def _append_exchange(context, ts, provider, user, text, review=None, *, after=None):
    exchanges = context.setdefault("exchanges", [])
    if previous := context.pop("provider", None):
        for row in exchanges:
            row.setdefault("provider", previous)
    entry = dict(ts=ts, provider=provider, user=user, text=text)
    if after:
        entry["after"] = after
    if review:
        entry["review"] = review
    exchanges.append(entry)
    # 投稿自体が遅れて届いたら、先に答えた質問の後に置く。配信だけの再試行は元の順序を保つ。
    exchanges.sort(key=lambda row: Decimal(row.get("after") or row.get("ts") or "0"))
    context["exchanges"] = exchanges[-6:]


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


def remember(key, scope, provider, user, request, reply, files, *, attachments_through=None, review=None,
             ts=None, after=None):
    """研究方針の相談と返事をまとめて、次のモデルに渡す会話に残す。"""
    with edit(key) as thread:
        # 応答を届けるまでは再開に備えて残し、同じターンで新たに表示した相談は消さない。
        if review and review.get("shared"):
            if thread.get("review_question") == review:
                del thread["review_question"]
        questions = thread.get("review_questions", {})
        if review and questions.get(user) == review:
            del questions[user]
            if not questions:
                del thread["review_questions"]
        context = thread.get("context", {})
        last = context.get("last_ts")
        late = ts and last and Decimal(ts) <= Decimal(last)
        if late and (context.get("scope") != scope or ts == last or
                     any(row.get("ts") == ts for row in context.get("exchanges", []))):
            return False
        if context.get("scope") != scope:
            context = {"scope": scope}
        _append_exchange(context, ts, provider, user, f"依頼: {request[:1000]}\n回答: {reply[:3000]}", review, after=after)
        # 古い投稿にも回答を残すが、添付の確認位置と夜間の相談相手は巻き戻さない。
        if late:
            if files:
                known = {str(path): user for path in files}
                known.update(context.get("files", []))
                context["files"] = list(known.items())[-20:]
            return False
        context["last_ts"] = ts
        known = dict(context.get("files", []))
        known.update((str(path), user) for path in files)
        context["files"] = list(known.items())[-20:]
        context["attachments_through"] = attachments_through
        thread["context"] = context
        return True


def review_targets(*, include_experiments_for=()):
    """チャンネルを最後に利用した本人と、研究フォルダの照合に必要な情報だけを返す。"""
    with thread_store.connect(THREADS_FILE) as db:
        targets = {key.split(":", 1)[1]: row for key, row in thread_store.channel_rows(db, "_research_review")}
        if include_experiments_for:
            for channel, owner, scope in thread_store.untracked_experiments(db):
                if channel and scope and owner in include_experiments_for:
                    targets.setdefault(channel, dict(scope=scope, owner=owner))
    return targets
