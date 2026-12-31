"""Slack の入口。メンションとスレッド内の返信を受け、選択した CLI の結果を同じスレッドに返す。

改善要望の扱いは会話中のモデルが選ぶ。管理者が修正案の作成を選ぶと feedback.py で編集を始める。
ガードが止めた操作は、依頼のメッセージのボタンで実行させる（approvals.py）。答えが出たら、依頼のメッセージは消す。
エージェントがその操作をせずに済ませて取り下げた依頼は、スレッドに出さない（出していたら消す）。
スレッドの前の投稿で CLI に届いていないもの（bot を呼ぶ前に書いた文や、まだ渡していない添付）も、依頼に添えて渡す（attachments.py）。
エージェントが作業場の outbox に置いたファイルは、返信のあとにスレッドへ添付する（workspace.py）。
bot の再起動で止まったターンは、次の起動でスレッドに知らせて、同じセッションで 1 回だけ続けさせる（resume_thread）。
"""

import json
import logging
import re
import secrets
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_bolt.middleware.ignoring_self_events import IgnoringSelfEvents
from slack_sdk.errors import SlackApiError, SlackClientError

from . import approvals, attachments, config, controls, experiments, feedback, model_updates
from . import memory, memory_ui, notion, onboarding, profiles, reply_records, request_tools, research_review, review_card
from . import replies, scheduler, sessions, slack_reader, threadstate, workspace
from .claude import run_claude
from .cli import stop_leftovers
from .codex import run_codex
from .config import (
    ALLOWED_USER_IDS,
    APPROVE_ACTION,
    DIFF_MAX_LEN,
    EFFORT_PATTERN,
    EFFORTS,
    LISTENER_WORKERS,
    MAX_ATTACHMENT_BYTES,
    MAX_UPLOADS,
    MODELS,
    REJECT_ACTION,
    RESTART_GIVE_UP,
    RESTART_NOTICE,
    RUNTIME_DIR,
    SLACK_APP_TOKEN,
    SLACK_BOT_TOKEN,
    SLACK_CHUNK,
    THREAD_MESSAGE_SUBTYPES,
    TIMEOUT_CONTINUES,
    TIMEOUT_GIVE_UP,
    TIMEOUT_NOTICE,
    TIMEOUT_SEC,
    WORK_DIR,
)
from .prompts import interactive, render
from .slack_blocks import actions, labeled, plain, posted_ts, publish_card
from .status import StatusReporter
from .usage import Usage

# Bolt は App を作った時点のログレベルを引き継ぐので、App より先に設定する
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger(__name__)


class IgnoreSelfExceptJoin(IgnoringSelfEvents):
    """既存アプリの参加メッセージだけを Bolt 標準の自己投稿除外から外す。"""

    def process(self, *, req, resp, next):
        event = req.body.get("event") or {}
        if event.get("type") == "message" and event.get("subtype") in onboarding.JOINS:
            return next()
        return super().process(req=req, resp=resp, next=next)


app = App(token=SLACK_BOT_TOKEN, listener_executor=ThreadPoolExecutor(max_workers=LISTENER_WORKERS),
          ignoring_self_events_enabled=False)
app.use(IgnoreSelfExceptJoin())
memory_ui.register(app)
thread_locks = defaultdict(threading.RLock)
seen_events = set()
_events_lock = threading.Lock()
_uploads = {}


def _ready(key, ts):
    with _events_lock:
        if event := _uploads.pop((key, ts), None):
            event.set()


@contextmanager
def _registered_turn(key, ts, **record):
    with threadstate.turn(key, ts, **record):
        # turn の保存後、同じスレッドの実行ロックを待つ前に知らせる。
        _ready(key, ts)
        yield


def _has_followups(key, ts):
    """後から届いた短い訂正文が、その直前のファイルを追い越すのを防ぐ。"""
    with _events_lock:
        waiting = [done for (thread, stamp), done in _uploads.items()
                   if thread == key and Decimal(stamp) > Decimal(ts)]
    deadline = time.monotonic() + attachments.CONVERT_TIMEOUT
    return (all(done.wait(max(0, deadline - time.monotonic())) for done in waiting)
            and len(threadstate.get(key).get("turns", {})) > 1)


def pick_model(prompt):
    """メンション直後の独立した 1 語だけを選択とみなし、本文のモデル名は保つ。"""
    words = prompt.split(maxsplit=1)
    if words and (name := unicodedata.normalize("NFKC", words[0]).lower()) in MODELS:
        return name, words[1] if len(words) > 1 else ""
    return None, prompt


def pick_effort(prompt, *, after_model=False):
    """メッセージからエフォートを選び、(エフォート, 指定を除いたプロンプト) を返す。指定がなければエフォートは None。"""
    words = prompt.split(maxsplit=1)
    if words and (after_model or len(words) == 1) and (level := words[0].lower()) in EFFORTS:
        return level, words[1] if len(words) > 1 else ""
    if m := EFFORT_PATTERN.match(prompt):
        return m.group(1).lower(), prompt[m.end():].strip()
    return None, prompt


def post_chunks(client, channel, thread_ts, text, last_blocks=(), *, metadata=None):
    """長い文は分けて投稿し、投稿したメッセージの ts をすべて返す。thread_ts が None ならチャンネルに投稿する。

    last_blocks は最後のメッセージに足すブロック（ボタンなど）。
    """
    posted = []
    if metadata and len(text) > SLACK_CHUNK:
        raise ValueError("送信を照合する投稿は1件ずつ渡してください。")
    destination = {"channel": channel, "thread_ts": thread_ts}
    if metadata:
        destination["metadata"] = metadata
    while True:
        size = slack_reader.chunk_size(text, SLACK_CHUNK)
        chunk, text = text[:size], text[size:]
        blocks = [{"type": "markdown", "text": chunk}]
        last = not text
        if last:
            blocks.extend(last_blocks)
        try:
            res = client.chat_postMessage(**destination, text=chunk, blocks=blocks)
        except SlackApiError as exc:
            # Slack がブロックを拒否したときだけ本文を再送する。承認ボタンは別の投稿に残す。
            if exc.response.get("error") not in {"invalid_blocks", "invalid_blocks_format"}:
                raise
            res = client.chat_postMessage(**destination, text=chunk)
            if last_blocks and last:
                posted.append(posted_ts(res, channel))
                res = client.chat_postMessage(channel=channel, thread_ts=thread_ts,
                                               text="直前のコマンドを確認してください。", blocks=list(last_blocks))
        posted.append(posted_ts(res, channel))
        if last:
            return posted


def post_reply(client, channel, thread_ts, text, *, reply_id=None, metadata=None):
    """最後の投稿と実行記録を結び付ける。通知には reply_id を渡さない。"""
    try:
        ts = post_chunks(client, channel, thread_ts, text, metadata=metadata)[-1]
    except Exception:
        if reply_id:
            log.warning("reply unconfirmed reply_id=%s", reply_id)
        raise
    if reply_id:
        recorded = reply_records.register(channel, thread_ts, ts, reply_id)
        log.info("reply sent reply_id=%s recorded=%s", reply_id, recorded)
    return ts


def accept(event):
    """二重に届いたイベントと、許可していないユーザーのメッセージを除外する。"""
    # 再接続時などに同じイベントが二重に届くことがある
    if event.get("user") not in ALLOWED_USER_IDS:
        log.info("ignored message from %s", event.get("user"))
        return False
    event_key = f"{event['channel']}:{event['ts']}"
    with _events_lock:
        if event_key in seen_events:
            return False
        state = threadstate.get(sessions.thread_key(event["channel"], event.get("thread_ts") or event["ts"]))
        if event["ts"] in state.get("replies", {}) or event["ts"] in state.get("deliveries", {}):
            return False
        seen_events.add(event_key)
    return True


def optional_permalink(client, channel, ts):
    try:
        return slack_reader.permalink(client, channel, ts)
    except Exception:
        log.warning("could not get permalink for %s:%s", channel, ts)
        return ""


def route(client, event, prompt, model, effort=None, *, automatic=False, profile=None):
    """確認中の修正案や操作への回答を処理し、新しい依頼は会話中のモデルに渡す。"""
    channel = event["channel"]
    thread_ts = event.get("thread_ts") or event["ts"]
    key = sessions.thread_key(channel, thread_ts)
    admin = (channel == config.ADMIN_CHANNEL_ID and event.get("user") in config.ADMIN_USER_IDS
             and event.get("user") in ALLOWED_USER_IDS)
    pending = approvals.pending(key)
    # 承認待ちのときは、添付の取得中も古いボタンを処理しない。
    editing = admin and (feedback.pending() or {}).get("thread") == key
    with thread_locks[key] if pending or editing else nullcontext():
        if automatic and (pending or editing) and not threadstate.accepts_reply(threadstate.get(key), event["ts"]):
            return
        answer = unicodedata.normalize("NFKC", prompt).strip()
        if editing and (draft := feedback.pending()) and draft.get("thread") == key:
            if not slack_reader.internal_channel(client, channel):
                return
            if draft.get("commit") and draft["remote"] and answer == "差分を再表示":
                show_saved_feedback(client, key, draft)
            elif draft.get("commit"):
                hint = "操作ボタンが見当たらない場合は「差分を再表示」と返信してください。" if draft["remote"] else ""
                post_reply(client, channel, thread_ts, "保存済みです。" + hint)
            elif answer == "差分を再表示":
                post_proposal(client, channel, thread_ts, False, refresh=True)
            elif answer == "承認":
                post_reply(client, channel, thread_ts, "差分を確認し、ボタンで承認してください。見当たらない場合は「差分を再表示」と返信してください。")
            else:
                handle_request(client, event, prompt, model, effort, feedback_mode=True)
            return
        # 「はい」などの短い返事も、相談の文脈と承認待ちの操作を添えてモデルに渡す。
        if pending and answer == "承認":
            state = threadstate.get(key)
            question = review_card.question_for(state, event.get("user"), event["ts"])
            if question and profile is None:
                profile = _request_profile(client, channel, thread_ts)
                if profile is None:
                    return
            if not question or question["scope"] != controls.scope(profile):
                if _posted_approvals(state, event):
                    post_reply(client, channel, thread_ts, "コマンドを確認し、承認ボタンを押してください。")
                else:
                    client.chat_postEphemeral(channel=channel, thread_ts=thread_ts, user=event["user"],
                                              text="この投稿より前に、あなたが回答できる承認依頼はありません。")
                return
        # 承認や修正案のロックを待つ投稿を、実行中の依頼から待たない。
        if automatic and event.get("files"):
            with _events_lock:
                _uploads[key, event["ts"]] = threading.Event()
        try:
            handle_request(client, event, prompt, model, effort, automatic=automatic, profile=profile)
        finally:
            _ready(key, event["ts"])


def post_proposal(client, channel, thread_ts, is_error, *, refresh=False):
    """差分と操作を同じ投稿に置く。管理者が確認できた版だけを保存できるようにする。"""
    key = sessions.thread_key(channel, thread_ts)
    pending = feedback.pending()
    if not pending or pending["thread"] != key or pending.get("commit"):
        return
    if channel != config.ADMIN_CHANNEL_ID or not slack_reader.internal_channel(client, channel):
        return
    card = threadstate.get(key).get("feedback_card") or {}
    if card.get("branch") != pending["branch"]:
        card = {}

    interrupted = card.pop("editing", False)
    if refresh:
        is_error = interrupted or card.get("incomplete", False)

    def publish(text, *, diff="", review=None, retry=False):
        token = secrets.token_hex(16)
        choices = []
        if review:
            choices.append(("approve", "PR を作成" if pending["remote"] else "ブランチに保存"))
        elif retry:
            choices.append(("retry", "差分を再表示"))
        choices.append(("reject", "修正案を破棄"))
        blocks = [plain(diff)] if diff and len(diff) <= DIFF_MAX_LEN else []
        blocks.extend([plain(text), actions("feedback", token, choices)])
        ts = publish_card(client, channel, thread_ts, card.get("ts"), text=text, blocks=blocks)
        if review:
            feedback.mark_shown(diff)
        threadstate.update(key, feedback_card=dict(ts=ts, token=token, branch=pending["branch"],
                                                   digest=review["digest"] if review else None,
                                                   incomplete=is_error, retry=retry))

    # Slack の応答が途切れても、以前の投稿から変更後の案を破棄・保存させない。
    if card.get("token") or is_error or interrupted:
        threadstate.update(key, feedback_card=dict(ts=card.get("ts"), branch=pending["branch"], incomplete=is_error))
    try:
        diff, broken = feedback.proposal()
        if is_error or broken or not diff:
            problem = "編集が途中で止まりました。" if is_error else "保存する変更はありません。"
            if broken:
                problem = labeled("構文エラー", "、".join(broken)[:1000])
            publish(problem + "\n\n修正する内容をこのスレッドに返信できます。", diff=diff)
            return
        review = feedback.pending()["review"]
        if not refresh and review["shown"] and card.get("digest") == review["digest"]:
            threadstate.update(key, feedback_card=card)
            return
        destination = pending["destination"] if pending["remote"] else "ローカルの修正用リポジトリ"
        lines = [labeled("保存先", destination), labeled("ブランチ", pending["branch"])]
        if len(diff) > DIFF_MAX_LEN:
            filename = f"changes-{review['digest'][:8]}.patch"
            uploaded = client.files_upload_v2(channel=channel, thread_ts=thread_ts, content=diff,
                                               filename=filename, title=filename)
            if not uploaded.get("ok") or not uploaded.get("files"):
                raise RuntimeError("差分を添付できませんでした。")
            lines.insert(0, labeled("差分の全文", filename))
        publish("\n\n".join(lines), diff=diff, review=review)
    except Exception as exc:
        unsupported = isinstance(exc, feedback.UnsupportedChange)
        if not unsupported:
            log.exception("failed to post proposal")
        try:
            problem = str(exc) if unsupported else "差分の検査か表示に失敗しました。"
            publish(problem + "\n\n修正する内容をこのスレッドに返信できます。", retry=not (is_error or unsupported))
        except Exception:
            log.exception("failed to post recovery controls")
            post_reply(client, channel, thread_ts, "修正案を表示できませんでした。「差分を再表示」と返信してください。")


def show_saved_feedback(client, key, pending):
    """提出済みの可能性があるため、再試行と受付の終了を明示的に選んでもらう。"""
    channel, thread_ts = key.split(":", 1)
    previous = threadstate.get(key).get("feedback_card") or {}
    token = secrets.token_hex(16)
    text = (f"PR の作成を確認できません。\n\n保存済みのブランチ\n{pending['branch']}\n\n"
            "承認した管理者が次の操作を選べます。依頼を閉じてもブランチと作成済みの PR は残ります。")
    choices = (("approve", "PR 作成を再試行"), ("close", "ブランチを残して依頼を閉じる"))
    try:
        ts = publish_card(client, channel, thread_ts, previous.get("ts"), text=text,
                          blocks=[plain(text), actions("feedback", token, choices)])
    except Exception:
        post_reply(client, channel, thread_ts, "保存済みの依頼を表示できません。「差分を再表示」と返信してください。")
        return
    threadstate.update(key, feedback_card=dict(ts=ts, token=token, branch=pending["branch"],
                                               digest=pending["review"]["digest"], commit=pending["commit"]))


def show_feedback_result(client, key, card):
    channel, thread_ts = key.split(":", 1)
    try:
        publish_card(client, channel, thread_ts, card["ts"], **card["result"])
    except Exception:
        client.chat_postEphemeral(channel=channel, thread_ts=thread_ts, user=card["owner"],
                                  text="処理は完了しました。同じボタンを押すと結果の表示だけを再試行します。")
    else:
        threadstate.update(key, feedback_card=None)


def finish_feedback(client, key, card, action, user):
    channel, thread_ts = key.split(":", 1)
    blocks = []
    try:
        if action == "feedback_approve":
            saved = feedback.approve(owner=user)
            if saved.get("url"):
                text = f"<{saved['url']}|PR #{saved['number']}> 作成済み\n反映は管理者が行います。"
            else:
                text = labeled("ローカルに保存済み", f"`{saved['branch']}`")
            if (diff := saved.get("diff")) and len(diff) <= DIFF_MAX_LEN:
                blocks = [plain(diff), {"type": "section", "text": {"type": "mrkdwn", "text": text}}]
        elif action == "feedback_close":
            feedback.close_saved(card["commit"], user)
            text = f"依頼を閉じました。保存済みのブランチと作成済みの PR は残ります。\n\nブランチ\n{card['branch']}"
        else:
            feedback.discard(reviewed=bool(card["digest"]))
            text = "修正案を破棄しました。"
    except Exception:
        log.exception("failed to finish feedback")
        pending = feedback.pending() or {}
        if pending.get("branch") == card["branch"] and pending.get("commit") and pending["remote"]:
            return show_saved_feedback(client, key, pending)
        post_reply(client, channel, thread_ts, "処理の完了を確認できません。保存先を確認し、変更があれば「差分を再表示」と返信してください。")
        return
    card.update(owner=user, result=dict(text=text, blocks=blocks))
    threadstate.update(key, feedback_card=card)
    show_feedback_result(client, key, card)


@app.action(re.compile(r"^feedback_(approve|reject|retry|close)$"))
def on_feedback(ack, body, client):
    ack()
    user, channel = body["user"]["id"], body["channel"]["id"]
    if user not in ALLOWED_USER_IDS or user not in config.ADMIN_USER_IDS or channel != config.ADMIN_CHANNEL_ID:
        return
    message, action = body["message"], body["actions"][0]
    key = sessions.thread_key(channel, message.get("thread_ts", ""))
    with thread_locks[key]:
        card = threadstate.get(key).get("feedback_card")
        if (not card or not card.get("token") or card.get("editing") or card["ts"] != message.get("ts")
                or card["token"] != action.get("value") or not slack_reader.internal_channel(client, channel)):
            return
        if "result" in card:
            if user == card["owner"]:
                show_feedback_result(client, key, card)
            return
        pending = feedback.pending() or {}
        if not feedback.matches_card(pending, key, card, user):
            return
        name = action["action_id"]
        if pending.get("commit") and pending["remote"] and card.get("commit") != pending["commit"]:
            show_saved_feedback(client, key, pending)
        elif name == "feedback_retry" and card.get("retry"):
            post_proposal(client, channel, message["thread_ts"], False, refresh=True)
        elif (name == "feedback_approve" and card["digest"]
              or name == "feedback_reject" and not pending.get("commit")
              or name == "feedback_close" and card.get("commit") and card["commit"] == pending.get("commit")):
            finish_feedback(client, key, card, name, user)


def _posted_approvals(state, event):
    """返信やボタン操作より前に、本人にコマンド全文を掲示したカードだけを返す。"""
    return [card for card in state.get("approval_messages", [])
            if card.get("owner") == event["user"] and Decimal(card["ts"][-1]) < Decimal(event["ts"])]


def finish_approval(client, event, model, effort, approve, ids, message_ts):
    """承認した操作だけ CLI で続ける。却下は次の会話に引き継ぐ。

    実行できるのは、ボタンを押したメッセージに全文を掲示した分だけ。
    もう答えが出ていたら、何もしない（ボタンの 2 度押しなど）。
    """
    owner = event.get("user")
    if owner not in ALLOWED_USER_IDS or not ids or not message_ts:
        return
    key = sessions.thread_key(event["channel"], event.get("thread_ts") or event["ts"])
    with thread_locks[key]:
        cards = _posted_approvals(threadstate.get(key), event)
        if not any(card["ts"][-1] == message_ts and card["ids"] == ids for card in cards):
            return
        if not approve:
            if items := approvals.withdraw(key, ids, owner=owner):
                threadstate.remember_rejection(key, event["ts"], owner, items)
                clear_approval_messages(client, event["channel"], key, ids)
            return
        # 照会中は承認待ちを保つ。許可を出すのは作業場と権限を確認した後。
        items = [item for item in approvals.pending(key) if item["owner"] == owner and item["id"] in ids]
        if len(items) != len(ids):
            return
        waited = int((time.time() - min(item["at"] for item in items)) // 60)
        commands = "\n".join(f"```\n{item['command']}\n```" for item in items)
        prompt = render("approved", now=time.strftime("%H:%M"), waited=waited, commands=commands)
        try:
            handle_request(client, event, prompt, model, effort, approval=items)
        finally:
            approvals.revoke_unused(key, items)


def approval_buttons(ids):
    """承認の依頼に付けるボタン。押したメッセージの分だけに答えられるよう、value に承認 ID を入れる。

    スマホで触っただけでコマンドが走らないよう、承認には確認を挟む。却下は何も実行しないので挟まない。
    """
    value = ",".join(ids)
    target = f"全{len(ids)}件" if len(ids) > 1 else "この操作"
    confirm = {
        "title": {"type": "plain_text", "text": "実行の確認"},
        "text": {"type": "plain_text", "text": f"{target}を実行しますか？"},
        "confirm": {"type": "plain_text", "text": "実行する"},
        "deny": {"type": "plain_text", "text": "戻る"},
    }
    return [{
        "type": "actions",
        "elements": [
            {"type": "button", "action_id": APPROVE_ACTION, "text": {"type": "plain_text", "text": target + "を承認"},
             "style": "primary", "value": value, "confirm": confirm},
            {"type": "button", "action_id": REJECT_ACTION, "text": {"type": "plain_text", "text": target + "を却下"},
             "value": value},
        ],
    }]


def pending_commands(key, scope_for, owner):
    """同じ作業場・権限・モデルで保留中の本人のコマンドだけを、今回の判断材料にする。"""
    return {item["id"]: item["command"] for item in approvals.pending(key, scope_for=scope_for) if item["owner"] == owner}


def post_approval_requests(client, channel, thread_ts, key, *, can_share=None):
    """ガードが承認待ちに積んだ操作を、ボタンを付けてスレッドに出す。ターンの終わりに呼ぶ。

    エージェントが取り下げた操作（agent-approval）は出さない。前に出した依頼を取り下げていたら、そのメッセージを消し、
    同じメッセージで待っていた残りは、新しいものと一緒に出し直す。
    理由はエージェント向けの説明が続くので、1 文目からカッコ書きを除いて見せる。コマンドは、承認すると走るものなので削らない。
    """
    # Slack への投稿が全部成功したときだけ、メッセージとその承認 ID を一緒に記録する。
    pending = {item["id"]: item for item in approvals.pending(key)}
    requests = threadstate.get(key).get("approval_messages", [])
    withdrawn = {i for request in requests for i in request["ids"] if i not in pending}
    shown = {i for request in requests if not withdrawn.intersection(request["ids"]) for i in request["ids"]}
    if withdrawn:
        clear_approval_messages(client, channel, key, withdrawn)
    # 送信を再試行するときも、別の人の操作を同じボタンにまとめない。
    groups = defaultdict(list)
    for i, item in pending.items():
        if i not in shown and item["owner"] in ALLOWED_USER_IDS:
            groups[item["owner"]].append(item)
    if groups and can_share is not None and not can_share():
        return
    for owner, items in groups.items():
        lines = [
            f"🔐 承認待ち\n{re.sub(r'（[^）]*）', '', item['reason'].split('。')[0])}\n```\n{item['command']}\n```"
            for item in items
        ]
        ids = [item["id"] for item in items]
        posted = post_chunks(client, channel, thread_ts, "\n".join(lines), approval_buttons(ids))
        card = {"ts": posted, "ids": ids, "owner": owner}
        threadstate.update(key, approval_messages=threadstate.get(key).get("approval_messages", []) + [card])


def clear_approval_messages(client, channel, key, ids):
    """回答済みか、取り下げた承認 ID を含むメッセージだけを消す。

    CLI はこのメッセージを読んでいない（コマンドはガードの返事と【承認】の依頼で受け取る）ので、消しても文脈は変わらない。
    何を承認したかは guard.log に残る。
    """
    requests = threadstate.get(key).get("approval_messages", [])
    answered = [request for request in requests if set(request["ids"]).intersection(ids)]
    for request in answered:
        for ts in request["ts"]:
            try:
                client.chat_delete(channel=channel, ts=ts)
            except Exception as e:
                log.warning("could not delete the approval request %s: %s", ts, e)
    threadstate.update(key, approval_messages=[request for request in requests if request not in answered])


def upload_outbox(client, channel, thread_ts, outbox, *, can_share=None):
    """対話も定期実行も、送信を確認できない資料は保留し、次の返信に混ぜない。"""
    def allowed():
        try:
            return can_share is None or can_share()
        except Exception as exc:
            log.warning("attachment destination unconfirmed (%s)", type(exc).__name__)
            return False

    try:
        files = workspace.unsent(outbox)
    except (OSError, ValueError):
        log.exception("failed to list attachments")
        workspace.hold(outbox)
        return
    notices = []
    blocked = False
    for index, path in enumerate(files):
        sent = False
        try:
            if blocked or index >= MAX_UPLOADS:
                continue
            if path.stat().st_size > MAX_ATTACHMENT_BYTES:
                notices.append(f"{path.name} は容量の上限を超えたため添付しませんでした。")
            elif not allowed():
                blocked = True
            else:
                response = client.files_upload_v2(channel=channel, thread_ts=thread_ts, file=str(path),
                                                  filename=path.name, title=path.name)
                sent = response.get("ok") is True
                if not sent:
                    notices.append(f"{path.name} の添付を確認できませんでした。")
        except Exception:
            log.exception("failed to upload %s", path)
            notices.append(f"{path.name} の添付を確認できませんでした。")
        finally:
            try:
                workspace.archive(path, sent=sent)
            except (OSError, ValueError):
                log.exception("failed to archive %s", path)
                notices.append(f"{path.name} の送信状態を記録できませんでした。")
    if extra := files[MAX_UPLOADS:]:
        names = "、".join(path.name for path in extra[:3])
        rest = f" ほか{len(extra) - 3}件" if len(extra) > 3 else ""
        notices.append(f"添付上限（{MAX_UPLOADS}件）を超えたため保留しました。{names}{rest}")
    if notices and not blocked and allowed():
        # 補足通知の通信エラーで、配信済みの本文を「送信結果不明」に戻さない。
        try:
            post_reply(client, channel, thread_ts, "\n".join(notices))
        except Exception:
            log.exception("failed to post attachment notice")


def thread_brief(client, key, state, target, *, parent=None, prompt=""):
    """実験名は実験ノートと同じ権限で、通常の題は親投稿の投稿者を照合して渡す。"""
    channel, thread_ts = key.split(":", 1)

    def describe(title="", url=""):
        return render("thread", title=title or "分からない", url=url or "分からない", thread_ts=thread_ts)

    if memory.excluded(channel, thread_ts):
        return describe()
    cached = state.get("brief", {})
    brief = cached.copy()
    if run := state.get("experiment"):
        if not controls.readable_experiment(run, channel, ALLOWED_USER_IDS, target):
            return describe()
        if url := run.get("permalink"):
            return describe(run["title"], url)
    elif brief.get("scope", target) != target:
        return describe()
    elif "user" in brief and brief["user"] not in ALLOWED_USER_IDS:
        # 権限がなくなったら題を消す。許可されるまでは親投稿を読み直さない。
        brief.pop("title", None)
    elif parent or not brief.get("title") or "user" not in brief:
        if not parent and (state.get("mentions_only") or state.get("watch_since")):
            return describe(url=brief.get("url"))
        try:
            root = parent or client.conversations_replies(channel=channel, ts=thread_ts, limit=1)["messages"][0]
        except Exception:
            log.warning("could not read the first message of %s:%s", channel, thread_ts)
            return describe(url=brief.get("url"))
        if (root.get("channel", channel) != channel or root.get("ts", thread_ts) != thread_ts
                or root.get("hidden") or root.get("bot_id")):
            return describe(url=brief.get("url"))
        brief = {"user": root.get("user"), "url": cached.get("url"), "scope": target}
        if brief["user"] in ALLOWED_USER_IDS:
            _, text = pick_effort(re.sub(r"<@[A-Z0-9]+>", "", root.get("text", "")).strip())
            brief["title"] = (text.splitlines() or ["分からない"])[0][:100]
    if not brief.get("url"):
        brief["url"] = optional_permalink(client, channel, thread_ts)
    if brief != cached:
        threadstate.update(key, brief=brief)
    title = run["title"] if run else brief.get("title")
    if parent and title and title in prompt:
        title = "上の親投稿を参照"
    return describe(title, brief["url"])


def run_turn(client, channel, thread_ts, prompt, resume, model, profile, usage, env, continues, *, on_session=None):
    """選択した CLI を動かす。時間切れになったら、同じセッションで continues 回まで続きをさせる。"""
    spec = MODELS[model]
    runner = run_codex if spec["provider"] == "codex" else run_claude
    session = resume

    def track(event):
        nonlocal session
        usage.on_event(event)
        if (new := event.get("session_id")) and new != session:
            session = new
            if on_session:
                on_session(new)

    minutes = TIMEOUT_SEC // 60
    for attempt in range(continues + 1):
        usage.start_attempt()
        try:
            return runner(prompt, session, spec["id"], profile, track, env)
        except subprocess.TimeoutExpired as exc:
            usage.failed(exc)
            log.warning("CLI timeout reply_id=%s attempt=%d", usage.reply_id, attempt + 1)
            if attempt < continues:
                post_reply(client, channel, thread_ts, TIMEOUT_NOTICE.format(minutes=minutes))
                prompt = render("timeout", minutes=minutes)
    return TIMEOUT_GIVE_UP.format(minutes=minutes, times=continues + 1), session, True


def _request_profile(client, channel, thread_ts, *, approving=False):
    profile = profiles.for_channel(client, channel)
    if profile is None:
        message = ("実行先を確認できず、操作はまだ始まっていません。少し待って同じ承認ボタンを押してください。"
                   if approving else "チャンネルと作業場を確認できません。時間をおいてもう一度お試しください。")
        post_reply(client, channel, thread_ts, message)
    return profile


def _thread_settings(defaults, profile, selected):
    """既存の会話は開始時の設定を使う。以前の記録で省略された effort は設定ファイルの値。"""
    if selected.get("model"):
        return selected["model"], selected.get("effort") or profile.effort
    model, effort = defaults
    return model, selected.get("effort") or effort


def handle_request(client, event, prompt, model, effort=None, feedback_mode=False, resumed=False,
                   saved_scope=None, saved_files=(), *, approval=(), automatic=False, profile=None,
                   schedule_selection=None, deferred_history=None, followups=()):
    """1 件の依頼を処理する：CLI 実行（ステータス更新）→ スレッドに返信。

    返信のあとに、ガードが止めた操作の承認の案内と、outbox のファイルを出す。
    feedback_mode では Bot の修正案を作らせ、返答のあとに差分と確認の案内を貼る。
    それ以外は、受けてから返信するまでを記録し、bot が途中で止まったら次の起動で続きをさせる（resume_thread）。
    resumed はその続きの実行で、また止まっても、もう続けない。
    """
    channel = event["channel"]
    ts = event["ts"]
    thread_ts = event.get("thread_ts") or ts
    key = sessions.thread_key(channel, thread_ts)

    selected = threadstate.get(key)
    if automatic and not threadstate.accepts_reply(selected, ts):
        return
    # 同じ投稿のモデル指定で照合済みなら、Slack に続けて問い合わせない。
    profile = profile or _request_profile(client, channel, thread_ts, approving=bool(approval))
    if profile is None:
        return
    # CLI の履歴には以前許可されていた人の投稿や添付もある。利用者の範囲が変わったら再開しない。
    members = replies.members(ALLOWED_USER_IDS)
    if feedback_mode and profile.external:
        return
    base_scope = [*profiles.workspace_key(profile), profile.guard, members]
    owner = event.get("user")
    use_notion = not feedback_mode and not profile.external and notion.supported(profile, channel)
    linked = notion.connection(owner) if use_notion else None

    def session_scope(user, connection):
        return [*base_scope, [user, connection]] if connection else base_scope

    scope = session_scope(owner, linked)
    if saved_scope is not None and scope != saved_scope:
        post_reply(client, channel, thread_ts, "作業場または権限設定が変わったため、前の依頼を再開しませんでした。")
        return
    # 新しい予定に引き継ぐのは今回メンションで指定した項目だけ。再開時にも会話の設定と区別する。
    schedule_selection = schedule_selection or (model, effort)
    defaults = model_updates.defaults_for(channel, profile)
    if feedback_mode:
        # 提案を話し合ったスレッドでの一時的な指定は、管理者が始める修正に持ち込まない。
        model, effort, resume = feedback.session(*defaults)
    else:
        default_model, default_effort = _thread_settings(defaults, profile, selected)
        model = model or default_model
        effort = effort or default_effort
        if "model" not in selected or "effort" not in selected:
            threadstate.update(key, model=model, effort=effort)
    target = controls.scope(profile)

    def operation_scope(context, model=model):
        # 同じ作業場・モデル名でも、許可設定や実際のモデル ID が変われば再承認する。
        return json.dumps([*context, model, MODELS[model]["id"], target])

    approval_scope = operation_scope(scope)

    def scope_for(user):
        # 同じスレッドで別の人が質問しても、本人の接続に紐づく承認を取り消さない。
        if user == owner:
            return approval_scope
        connection = notion.connection(user) if use_notion else None
        return operation_scope(session_scope(user, connection))

    approval_ids = [item["id"] for item in approval]

    def cancel_approval():
        if approval_ids:
            approvals.withdraw(key, approval_ids, owner=owner)
            clear_approval_messages(client, channel, key, approval_ids)

    if any(item.get("scope") != approval_scope for item in approval):
        cancel_approval()
        post_reply(client, channel, thread_ts, "実行先、権限、モデルのいずれかが変わったため、承認した操作を再開しませんでした。")
        return
    provider = MODELS[model]["provider"]
    profile = replace(profile, effort=effort)
    request = prompt
    use_memory = (not feedback_mode and not approval and not profile.external and memory.enabled()
                  and (profile.research or channel == config.ADMIN_CHANNEL_ID) and owner in ALLOWED_USER_IDS)
    # 再起動前後でメモリーの設定が変わっても、保存済みの履歴を重ねて渡さない。
    if deferred_history is None:
        deferred_history = ts != thread_ts and (use_memory or bool(automatic and selected.get("turns")))
    parent = {}
    prompt, files, complete = attachments.prepare(
        client, event, prompt, state=selected, scope=scope, saved_files=saved_files,
        include_history=not feedback_mode and not resumed and not use_memory and not deferred_history, parent=parent,
    )
    outbox = None
    memories = memory.Context(channel, owner, target)

    def can_share():
        if owner and owner not in ALLOWED_USER_IDS:
            return False
        try:
            memory.check(client, owner, channel, target, memories.refs)
            return replies.destination(client, channel, owner, linked, target)
        except Exception as exc:
            log.warning("reply destination unconfirmed (%s)", type(exc).__name__)
            return False

    if feedback_mode:
        profile = feedback.profile(profile)
    else:
        profile = controls.improved(profile, channel)
        # 投稿ごとに分け、再起動から同じ依頼を再開するときだけ作成済みの資料を引き継ぐ。
        outbox = workspace.outbox_dir(profile.work_dir, f"reply-{channel}-{ts}")
        profile = profiles.with_outbox(profile, outbox)
    settings = render("model_settings", default=MODELS[defaults[0]]["id"], default_effort=defaults[1],
                      model=MODELS[model]["id"], effort=effort)
    profile = replace(profile, turn_hint="\n".join(filter(None, (profile.turn_hint, settings))))
    env = {"AGENT_THREAD": key, "AGENT_SCOPE": approval_scope, "AGENT_OWNER": event.get("user") or ""}
    turn = nullcontext()
    if not feedback_mode:
        # 順番待ちのあいだも記録する。CLI に届く前に止まっても続けられるよう、依頼の文も残す
        turn = _registered_turn(
            key, ts, user=event.get("user"), prompt=prompt, model=model, effort=profile.effort,
            schedule_selection=schedule_selection, deferred_history=deferred_history,
            automatic=automatic, resumed=resumed, approved=bool(approval),
            scope=scope, target=target, files=[str(path) for path in files], complete=complete,
            followups=list(followups),
        )
    # 同じスレッドの依頼は 1 件ずつ順に処理する（同じセッションを同時に再開しないため）
    with turn, thread_locks[key], tempfile.TemporaryDirectory() as directory:
        current = threadstate.get(key)
        if automatic and ts not in current.get("turns", {}):
            return  # 先の依頼に取り込み済み
        # 待っている間に、先の依頼が自動返信を止めた可能性がある。
        if automatic and not threadstate.accepts_reply(current, ts):
            return
        # 添付の取得中や、同じスレッドの依頼を待つ間に作業場が変わったら実行しない。
        if not feedback_mode and (selected.get("turns") or files):
            latest = _request_profile(client, channel, thread_ts, approving=bool(approval))
            if latest is None:
                return
            if controls.scope(latest) != target:
                cancel_approval()
                post_reply(client, channel, thread_ts, "待機中に作業場か権限が変わりました。改めて依頼してください。")
                return
        if linked and notion.connection(owner) != linked:
            cancel_approval()
            post_reply(client, channel, thread_ts, "Notion の接続が変わりました。もう一度依頼してください。")
            return
        prepared = None
        reader = nullcontext()
        run = current.get("experiment") if not feedback_mode else None
        if deferred_history:
            # 先のメモリー操作の判定を待ち、再開時も元の依頼時刻までの履歴を読む。
            prompt, prior_files, history_ok = attachments.prepare(
                client, {**event, "files": []}, prompt, state=current, scope=scope, parent=parent)
            files = list(dict.fromkeys([*files, *prior_files]))
            complete = complete and history_ok
        if use_memory:
            memories = memory.prepare(client, owner, channel, target, interactive=True)
            profile = memories.profile(profile)
        memories.followups.extend(followups)
        latest = followups[-1] if followups else ts
        if not feedback_mode and not approval and event.get("user") in ALLOWED_USER_IDS:
            prepared = controls.prepare(directory, event["user"], channel, thread_ts, target,
                                        memories=memories, defaults=defaults,
                                        mentions_only=current.get("mentions_only", False),
                                        research=profile.research, experiments=profile.experiments,
                                        notion_access=bool(linked) if use_notion else None, external=profile.external,
                                        paper=experiments.can_publish(run, event["user"], channel, target))
            tool_context = prepared[0]
            if tool_context.get("activity") or use_notion or memories.interactive or memories.shared:
                reader = controls.reader(client, channel, event["user"], ALLOWED_USER_IDS, target,
                                         Path(directory), tool_context, env, connection=linked, memories=memories, request_ts=ts,
                                         pending_scope=lambda selected: operation_scope(scope, selected or defaults[0]))
            profile = replace(profile, request_dir=Path(directory),
                              prompt=profile.prompt + "\n\n" + interactive(tool_context))
        review = None
        extra = ""
        if not feedback_mode:
            research = prepared and prepared[0]["research"]
            if research:
                review = review_card.question_for(current, owner, ts, target)
            previous = current.get("context", {})
            after = previous.get("last_ts") if previous.get("scope") == scope else None
            if after and Decimal(ts) < Decimal(after):
                prompt = render("late_request") + "\n" + prompt
            else:
                after = None
            prior_review = previous.get("scope") == scope and any(
                threadstate.personal_review(row, owner, target) for row in previous.get("exchanges", []))
            resume, cli_scope = sessions.for_turn(key, provider, memories.session_scope(scope), owner, target,
                                                  review=review, prior_review=prior_review)
            if profile.transient:
                sessions.detach(key, provider)
                resume = None
            if profile.guard and (not previous or previous.get("scope", [])[:3] == scope[:3]):
                prompt += "\n\n" + thread_brief(client, key, current, target, parent=parent, prompt=prompt)
            if introduction := onboarding.intro(current, channel, profile):
                prompt += "\n\n" + introduction
            extra = experiments.context(key, run, owner, ALLOWED_USER_IDS, target,
                                        paper=prepared and prepared[0]["paper"])
            if research:
                extra += experiments.research_context(profile.work_dir)
                if review:
                    text = json.dumps(review["question"], ensure_ascii=False)
                    extra += "\n\n" + render("review_question", question=text)
                else:
                    review_card.show(client, channel, thread_ts, owner, target)
        pending = {} if feedback_mode or approval else pending_commands(key, scope_for, owner)
        if pending:
            extra += "\n\n" + render("pending_review", commands=json.dumps(pending, ensure_ascii=False))
        usage = Usage(key, model, profile.effort, resume, feedback_mode)

        def save_session(session, *, confirmed=False):
            # 中断時に同じセッションで再開できるよう、新しい ID が分かった時点で残す。
            if not profile.transient:
                # 共有事項の読み出しや設定変更の途中で中断した履歴は、本人にも再開させない。
                pending_scope = [*scope, {"pending_memory_check": True}]
                sessions.save(key, session, provider,
                              pending_scope if memories.interactive and not confirmed else cli_scope)

        def execute(session):
            # セッションが見つからず新しく始めるときは、同じ CLI の過去の回答も必要になる。
            history, prior = "", []
            if not feedback_mode:
                history, prior = threadstate.handoff(key, scope, provider if session else None, ALLOWED_USER_IDS,
                                                     owner=owner, target=target)
                if prior and history:
                    history += "\n前の添付ファイル\n" + "\n".join(prior)
            inputs = replace(profile, attachments=tuple(dict.fromkeys([*map(Path, prior), *files])))
            return run_turn(client, channel, thread_ts, prompt + history + extra, session, model, inputs, usage, env,
                            0 if feedback_mode or profile.transient else TIMEOUT_CONTINUES,
                            on_session=None if feedback_mode else save_session)

        if approval:
            if not approvals.approve(key, approval_ids, owner=owner, button=True):
                return
            clear_approval_messages(client, channel, key, approval_ids)
        if feedback_mode:
            # 編集中の停止・権限変更で再検査に至らなくても、前のボタンは使わせない。
            draft = feedback.pending()
            if not draft or draft["thread"] != key:
                return
            previous = current.get("feedback_card") or {}
            if previous.get("branch") != draft["branch"]:
                previous = {"branch": draft["branch"]}
            threadstate.update(key, feedback_card=dict(previous, editing=True))
        status = StatusReporter(client, channel, thread_ts)
        status.start()
        requests = []
        try:
            if memories.interactive and resume:
                save_session(resume)
            with reader:
                result, session_id, is_error = execute(resume)
                if provider == "claude" and is_error and resume and "No conversation found" in result:
                    log.warning("session unavailable, starting a new one reply_id=%s", usage.reply_id)
                    result, session_id, is_error = execute(None)
                # 両 CLI とも入力は起動時に確定する。送信前の追記は同じセッションで反映する。
                while (session_id and not is_error and prepared and not resumed and not profile.transient
                       and not pending and not after and not memories.restricted
                       and _has_followups(key, latest)
                       and not prepared[0].get("notion_write") and not approvals.pending(key)
                       and not any((Path(directory) / name).exists() for name in request_tools.FILES)
                       and can_share()):
                    batch = threadstate.take_followups(key, ts, usage.reply_id)
                    if not batch:
                        break
                    updates = []
                    for latest, item in batch:
                        memories.followups.append(latest)
                        updates.append(item["prompt"])
                        files.extend(map(Path, item["files"]))
                        complete = complete and item["complete"]
                    # 前の下書きは保留し、モデルが改めて選んだファイルだけを送る。
                    drafts = workspace.unsent(outbox)
                    for path in drafts:
                        workspace.archive(path, sent=False)
                    prompt = render("thread_update", messages="\n\n".join(updates),
                                    drafts=json.dumps([str(outbox / workspace.HELD / p.name) for p in drafts],
                                                      ensure_ascii=False))
                    request = request[:600] + "\n追記: " + "\n".join(updates)[-390:]
                    extra = ""
                    result, session_id, is_error = execute(session_id)
            if not is_error and prepared and owner in ALLOWED_USER_IDS:
                result, requests = controls.prepare_reply(key, latest, directory, prepared[0], result, can_share=can_share)
                if memories.restricted:
                    # メモリーの内容は別の宛先に転記しない。メモリーの変更は参照した版と照合する。
                    safe = [row for row in requests if row["name"] not in (
                        *request_tools.ADMIN_REQUESTS, "propose_notion_change", "schedule_task")]
                    if len(safe) != len(requests):
                        result = "設定の変更や外部への書き込みは、メモリーの参照と分けて依頼してください。"
                        requests = safe
                # 管理者への依頼など、同時に頼まれた別の操作が先に失敗する場合もある。
                if any(item["name"] == "propose_experiment" for item in requests):
                    experiments.withdraw_preview(client, key, owner)
        except Exception as e:
            usage.failed(e)
            log.error("execution failed reply_id=%s (%s)", usage.reply_id, type(e).__name__)
            session_id, is_error = None, True
        finally:
            status.stop()
        if is_error:
            # CLI のエラーには実行引数や接続先が含まれ得る。実行済みの操作も一律に再試行させない。
            if approval:
                result = "承認した操作の完了を確認できません。もう一度実行する前に、このスレッドで進み具合を確認してください。"
            elif usage.failure == "unavailable":
                result = "回答を作るサービスを起動できませんでした。管理者にこの投稿を共有してください。"
            else:
                reason = "時間内に回答を作れませんでした。" if usage.failure == "timeout" else "回答を最後まで作れませんでした。"
                result = reason + "このスレッドで「どこまで進んだ？」と聞くと、続きから確認できます。"
        if prepared and prepared[0].get("weekly_read"):
            usage.weekly = True
        usage.finish(is_error)
        share_request = memories.interactive and (Path(directory) / "memory.json").exists()
        if ts == thread_ts and (share_request or memories.refs.get("modified")):
            with threadstate.edit(key) as state:
                state.pop("brief", None)
        if share_request:
            # 共有申請の本文と承認ボタンは対象者だけに返す。
            status.clear()
            sessions.detach(key, provider)
            if outbox:
                workspace.hold(outbox)
            draft = next((r["arguments"] for r in requests if r["name"] == "manage_memory"), {})
            _show_memory(client, event, memories, **draft)
            return
        if (requests or feedback_mode) and not can_share():
            status.clear()
            if outbox:
                workspace.hold(outbox)
            return
        if memories.restricted:
            # 参照の機会があっただけの回は通常どおり再開する。実際に読んだ回は共有解除に備える。
            sessions.detach(key, provider)
        elif session_id:
            if feedback_mode:
                feedback.set_session(session_id, model, effort)
            else:
                save_session(session_id, confirmed=not is_error)

        try:
            through = latest if not resumed and complete else None
            if not requests and not feedback_mode:
                reply = dict(text=result, reply_id=usage.reply_id, error=is_error,
                             owner=owner, scope=scope, target=target, members=members, linked=linked,
                             research=bool(research), provider=provider, request=request[:1000], summary=result[:3000],
                             files=list(map(str, files)), review=review, through=through, memory=memories.refs,
                             after=after, latest=latest)
                if not replies.deliver(client, key, ts, reply, ALLOWED_USER_IDS, post_reply, upload_outbox):
                    status.clear()
                return
            if feedback_mode:
                try:
                    post_reply(client, channel, thread_ts, result, reply_id=usage.reply_id)
                finally:
                    post_proposal(client, channel, thread_ts, is_error)
                return
            result, figure = _deliver_answer(
                client, key, ts, result, requests, usage, status,
                owner=owner, model=model, schedule_selection=schedule_selection,
                target=target, rows=prepared[1] if prepared else {},
            )
            # 配信後に記録や添付が失敗しても、完了済みの CLI を再実行しない。
            threadstate.end_turn(key, ts)
            if is_error:
                workspace.hold(outbox)
                return
            if owner in ALLOWED_USER_IDS and not memories.restricted:
                current_answer = threadstate.remember(key, scope, provider, owner, request, result, files, review=review,
                                                      attachments_through=through, ts=latest, after=after)
                if current_answer and research:
                    research_review.track(channel, owner, target, thread_ts, request_ts=latest)
            upload_outbox(client, channel, thread_ts, outbox, can_share=can_share)
            if figure is not None and owner in ALLOWED_USER_IDS:
                try:
                    experiments.publish_figure(client, key, owner, target, figure)
                except ValueError as exc:
                    post_reply(client, channel, thread_ts, str(exc))
        except Exception:
            log.exception("failed to post reply")
            status.clear()
            if outbox:
                workspace.hold(outbox)
        finally:
            # 本文の投稿失敗や未送信の添付で、操作の承認ボタンが消えないようにする。
            if not feedback_mode:
                try:
                    post_approval_requests(client, channel, thread_ts, key, can_share=can_share)
                except Exception:
                    log.exception("failed to post approval requests")


def retry_replies(client):
    """通常の依頼と同じロックを使い、応答を生成中のスレッドは次に回す。"""
    for key, ts in threadstate.due_replies(time.time()):
        lock = thread_locks[key]
        if not lock.acquire(blocking=False):
            continue
        try:
            reply = threadstate.get(key).get("replies", {}).get(ts)
            if reply and reply.get("retry_at", 0) <= time.time():
                replies.deliver(client, key, ts, reply, ALLOWED_USER_IDS, post_reply, upload_outbox, retry=True)
        except Exception:
            log.exception("could not resume reply delivery")
        finally:
            lock.release()


def _deliver_answer(client, key, ts, answer, requests, usage, status, *, owner, model, schedule_selection,
                    target, rows):
    """実際に表示した回答と、回答後に送る論文用の図の指定を返す。"""
    channel, thread = key.split(":", 1)
    shown = []

    def send_answer():
        post_reply(client, channel, thread, answer, reply_id=usage.reply_id)
        shown.append(answer)

    cards, admin = [], []
    figure = None
    for item in requests:
        if item["name"] in request_tools.ADMIN_REQUESTS:
            admin.append(item)
        elif item["name"] in request_tools.CARD_KINDS:
            cards.append(item)
        elif item["name"] == "prepare_paper_figure":
            figure = item["arguments"]

    # 送信し始めた提案を、再起動時にもう一度作らない。
    if admin or cards:
        threadstate.end_turn(key, ts)
    if admin:
        receipts = [controls.submit_admin(client, key, owner, item) for item in admin]
        answer = "\n\n".join(part for part in [*receipts, answer] if part) or None
        if answer is None:
            # 管理先に直接出したカードの内容は次の会話に引き継ぐ。
            shown.append("このチャンネルの既定モデル設定の変更を提案し、承認を待っています。")
            status.clear()
    if answer is not None and (admin or not cards):
        send_answer()
    if not cards:
        return "\n".join(shown), figure

    current = threadstate.get(key)
    for item in cards:
        # 検査前に「開始できます」などと伝えない。検査で止まったらその理由だけを表示する。
        before = send_answer if not shown and answer is not None else None
        kind = request_tools.CARD_KINDS[item["name"]]
        choice = schedule_selection if kind == "schedule" else (model, usage.effort)
        text, notice = controls.offer_card(client, key, owner, *choice, target, item, rows, before_card=before)
        log.info("%s card reply_id=%s outcome=%s", kind, usage.reply_id, "not_confirmed" if notice else "sent")
        if notice:
            post_reply(client, channel, thread, notice)
        else:
            previous = current.get(f"{kind}_cards", {}).get(owner, {})
            if previous and answer is None:
                status.clear()
            card = threadstate.get(key).get(f"{kind}_cards", {}).get(owner, {})
            if card.get("token") and card.get("ts") and card["token"] != previous.get("token"):
                # 本文も届いた回は本文だけを参照し、更新したカードの旧記録を明細から外す。
                updated = previous.get("ts") == card["ts"]
                if not shown or updated:
                    reply_records.register(channel, thread, card["ts"], None if shown else usage.reply_id,
                                           updated_card=updated)
        shown.append(notice or text)
    return "\n".join(shown), figure


def resume_thread(key, turns):
    """bot が止まって終わらなかったターン（threadstate.turn の記録）を、スレッドに知らせてから順に続けさせる。

    続けるのは 1 回だけ。続きの実行がまた止まったら、知らせるだけにする。承認した操作の成否が不明なときは自動再実行しない。
    """
    channel, thread_ts = key.split(":", 1)
    client = app.client
    state = threadstate.get(key)
    turns = {ts: turn for ts, turn in turns.items() if turn.get("user") in ALLOWED_USER_IDS
             and not turn.get("rejected") and (not turn.get("automatic") or threadstate.accepts_reply(state, ts))}
    if not turns:
        return
    fresh = {ts: turn for ts, turn in turns.items() if not turn.get("resumed") and not turn.get("approved")}
    log.info("resuming %d of %d unfinished turns in %s", len(fresh), len(turns), key)
    lines = []
    if any(t.get("approved") for t in turns.values()):
        lines.append("承認した操作の途中で再起動しました。実行状況を確認してから、必要なら改めて依頼してください。")
    if any(t.get("resumed") for t in turns.values()):
        lines.append(RESTART_GIVE_UP)
    if fresh:
        lines.append(RESTART_NOTICE)
    try:
        post_reply(client, channel, thread_ts, "\n".join(lines))
    except Exception:
        log.exception("failed to post the restart notice to %s", key)
    for ts, turn in fresh.items():
        event = {"channel": channel, "ts": ts, "thread_ts": thread_ts, "user": turn.get("user")}
        prompt = render("restart", now=time.strftime("%m/%d %H:%M"), prompt=turn["prompt"])
        try:
            handle_request(
                client, event, prompt, turn["model"], turn.get("effort"), resumed=True,
                schedule_selection=turn.get("schedule_selection"), deferred_history=turn.get("deferred_history"),
                followups=turn.get("followups", ()),
                saved_scope=turn.get("scope"), saved_files=turn.get("files", ()), automatic=turn.get("automatic", False),
            )
        except Exception:
            log.exception("failed to resume the turn %s in %s", ts, key)


@app.action(re.compile(rf"^({APPROVE_ACTION}|{REJECT_ACTION})$"))
def on_approval(ack, body, client):
    """コマンドの承認・却下。CLI の実行中も Slack に応答できるようにする。"""
    ack()
    user = body["user"]["id"]
    if user not in ALLOWED_USER_IDS:
        return
    action, message = body["actions"][0], body["message"]
    event = {
        "channel": body["channel"]["id"],
        "ts": action["action_ts"],
        "thread_ts": message.get("thread_ts") or message["ts"],
        "user": user,
    }
    approve = action["action_id"] == APPROVE_ACTION
    args = (client, event, None, None, approve, action["value"].split(","), message["ts"])
    threading.Thread(target=finish_approval, args=args, daemon=True).start()


@app.action(re.compile(r"^(model_targets|rate_reply(?:_up|_down)?)$"))
def acknowledge_only(ack):
    """適用前のチャンネル選択と受付終了した評価ボタンは、受信確認だけ返す。"""
    ack()


@app.action(re.compile(r"^model_(apply|dismiss)$"))
def on_default_model(ack, body, client):
    ack()
    model_updates.respond(client, body)


@app.action(re.compile(r"^improvement_(source|all|code|reject|undo)$"))
def on_improvement(ack, body, client):
    ack()
    user, channel, ts = body["user"]["id"], body["channel"]["id"], body["message"]["ts"]
    if body["actions"][0]["action_id"] == "improvement_code" and user not in ALLOWED_USER_IDS:
        return
    key = sessions.thread_key(channel, ts)

    def prepare_code():
        try:
            busy = feedback.start(key, optional_permalink(client, channel, ts))
        except Exception:
            log.exception("failed to start feedback")
            return "修正用の作業場を準備できませんでした。もう一度「修正案を作る」を押してください。"
        if busy:
            url = busy.get("permalink") if busy.get("thread", "").startswith(channel + ":") else None
            link = f"<{url}|確認待ちの修正案>" if url else "確認待ちの修正案"
            return f"{link}を閉じてから、もう一度「修正案を作る」を押してください。"

    with thread_locks[key]:
        if request := controls.improvements().respond(client, body, prepare_code=prepare_code):
            event = {"channel": channel, "thread_ts": ts, "ts": ts, "user": user}
            sessions.register(key)
            handle_request(client, event, f"【Bot の修正依頼】{request}", None, feedback_mode=True)


@app.action(re.compile(r"^(experiment_(start|dismiss|details)|(schedule|notion)_(confirm|dismiss))$"))
def on_thread_card(ack, body, client):
    """本人用の操作は同じスレッドの提案、変更、ボタン操作と直列化する。"""
    ack()
    owner, message, action = body["user"]["id"], body["message"], body["actions"][0]
    if owner not in ALLOWED_USER_IDS or not message.get("thread_ts"):
        return
    key = sessions.thread_key(body["channel"]["id"], message["thread_ts"])
    kind = action["action_id"].split("_", 1)[0]
    if kind == "experiment":
        log.info("experiment button received")
    with thread_locks[key]:
        respond = {"experiment": experiments.respond, "schedule": controls.respond_schedule,
                   "notion": controls.respond_notion}[kind]
        respond(client, key, owner, message["ts"], action)


@app.action(re.compile(r"^research_review_(keep|share|skip)$"))
def on_research_review(ack, body, client, respond):
    ack()
    review_card.respond(client, body, respond)


@app.event("member_joined_channel")
def on_join(event, client, context):
    onboarding.joined(client, event, context.bot_user_id, run_turn=run_turn)


@app.action(re.compile(r"^setup_(guide|admin|research)$"))
def on_setup(ack, body, client):
    ack()
    onboarding.respond(client, body, run_turn=run_turn)


def _show_memory(client, event, memories, **options):
    channel, owner, ts = event["channel"], event["user"], event["ts"]
    thread = event.get("thread_ts") or ts
    try:
        if memory.enabled():
            for stamp in (ts, *memories.followups):
                memory.exclude(channel, stamp)
        if not options:
            post_reply(client, channel, thread, "共有申請を確認できませんでした。共有したい内容をもう一度教えてください。")
            return
        memory_ui.show(client, owner, channel, thread=thread, ts=ts,
                       target=memories.target, refs=memories.refs, **options)
    except Exception as exc:
        log.warning("memory operation unconfirmed (%s)", type(exc).__name__)
        post_reply(client, channel, thread, "共有申請の結果を確認できませんでした。最新の申請状況を確認してください。")


@app.event("app_mention")
def on_mention(event, client, context=None):
    """モデル名だけの投稿は設定変更として扱い、CLI は起動しない。"""
    if not accept(event):
        return
    channel = event["channel"]
    thread_ts = event.get("thread_ts") or event["ts"]
    key = sessions.thread_key(channel, thread_ts)
    text = event.get("text", "").strip()
    mention = f"<@{context.bot_user_id}>" if context else r"<@[A-Z0-9]+>"
    prefix = re.match(mention, text)
    if prefix:
        model, prompt = pick_model(text[prefix.end():].strip())
    else:
        model, prompt = None, re.sub(mention, "", text).strip()
    effort, prompt = pick_effort(prompt, after_model=bool(model)) if prefix else (None, prompt)
    defaults = None
    if model or effort:
        # 承認待ちの間に別の CLI へ切り替えて、同じ承認を使わせない。
        with thread_locks[key]:
            defaults = _request_profile(client, channel, thread_ts)
            if defaults is None:
                return
            selected = threadstate.get(key)
            current_model, current_effort = _thread_settings(model_updates.defaults_for(channel, defaults),
                                                             defaults, selected)
            changing = approvals.pending(key) and (
                (model and model != selected.get("model"))
                or (effort and effort != current_effort)
            )
            if changing or (feedback.pending() or {}).get("thread") == key:
                post_reply(client, channel, thread_ts, "先にこのスレッドの承認待ちか修正案に回答してください。")
                return
            with threadstate.edit(key) as thread:
                experiments.capture_report_settings(thread)
                thread.update(model=model or current_model, effort=effort or current_effort)
    if not prompt and not event.get("files"):
        if model or effort:
            sessions.register(key)
            selected = threadstate.get(key)
            label = MODELS[selected["model"]]["label"]
            text = f"このスレッドでは {label} ({selected['effort']}) を使います。"
        elif onboarding.help_menu(client, channel, event["user"]):
            return
        else:
            text = "何をしましょう？"
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text)
        return
    sessions.register(key)
    route(client, event, prompt, model, effort, profile=defaults)


@app.event("message")
def on_thread_message(event, client, context):
    """登録済みのスレッドで、自動返信が有効な間だけ通常の投稿にも応じる。"""
    if event.get("subtype") in onboarding.JOINS:
        return on_join(event, client, context)
    thread_ts = event.get("thread_ts")
    if not thread_ts or event.get("subtype") not in THREAD_MESSAGE_SUBTYPES or event.get("bot_id"):
        return
    # メンション付きの返信は app_mention 側で処理する（モデルやエフォートの指定もそちらで判定する）
    if f"<@{context.bot_user_id}>" in event.get("text", ""):
        return
    key = sessions.thread_key(event["channel"], thread_ts)
    if not sessions.is_registered(key) or not accept(event):
        return
    if not threadstate.accepts_reply(threadstate.get(key), event["ts"]):
        return
    prompt = event.get("text", "").strip()
    if prompt or event.get("files"):
        route(client, event, prompt, None, automatic=True)


def _receive_slack(handler):
    # 通常の再接続は SDK に任せる。接続直後の切断が続くときだけ受信側を作り直す。
    restart = threading.Event()
    failures = deque(maxlen=3)

    def on_error(error):
        if isinstance(error, OSError):
            failures.append(time.monotonic())
            if len(failures) == failures.maxlen and failures[-1] - failures[0] <= 45:
                restart.set()

    def on_message(client, message, raw):
        if message.get("type") == "hello":
            log.info("Slack Socket Mode hello received")

    handler.client.on_error_listeners.append(on_error)
    handler.client.message_listeners.append(on_message)
    handler.connect()
    while restart.wait():
        restart.clear()
        # SDK はエラー通知の直後に同じソケットを閉じる。二重に閉じず、復旧済みなら残す。
        for _ in range(20):
            if not handler.client.is_connected():
                log.warning("repeated Slack socket errors, replacing the receiver")
                return
            time.sleep(0.05)


def _serve_slack():
    while True:
        handler = SocketModeHandler(app, SLACK_APP_TOKEN)
        try:
            _receive_slack(handler)
        except (OSError, SlackClientError) as exc:
            log.warning("Slack socket connection failed (%s)", type(exc).__name__)
        finally:
            # SDK の受信スレッドから close すると自分自身の終了待ちになる。
            handler.close()
        time.sleep(10)


def main():
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    log.info("starting Research Agent")
    with threadstate.running():
        _start()


def _start():
    # 新しいターンが動き出す前に、前の bot の後始末をする（新しいターンの CLI と記録を巻き込まないため）
    stop_leftovers()
    memory.start(app.client)
    approvals.expire_grants()
    onboarding.restore()
    if config.notion_tokens() or (RUNTIME_DIR / "notion" / "bindings.sqlite3").exists():
        notion.account()  # 削除・変更された鍵に紐づく連携を無効にする。
    model_updates.restore()
    unfinished = threadstate.take_unfinished_turns()
    scheduler.start(app.client, run_turn, post_reply, upload_outbox, retry_replies)
    for key, turns in unfinished.items():
        threading.Thread(target=resume_thread, args=(key, turns), daemon=True, name=f"resume-{key}").start()
    _serve_slack()
