"""Slack の入口。メンションとスレッド内の返信を受け、選択した CLI の結果を同じスレッドに返す。

改善要望の扱いは会話中のモデルが選ぶ。管理者が修正案の作成を選ぶと feedback.py で編集を始める。
ガードが止めた操作は、依頼のメッセージのボタンで実行させる（approvals.py）。答えが出たら、依頼のメッセージは消す。
エージェントがその操作をせずに済ませて取り下げた依頼は、スレッドに出さない（出していたら消す）。
スレッドの前の投稿で CLI に届いていないもの（bot を呼ぶ前に書いた文や、まだ渡していない添付）も、依頼に添えて渡す（attachments.py）。
エージェントが作業場の outbox に置いたファイルは、返信のあとにスレッドへ添付する（workspace.py）。
bot の再起動で止まったターンは、次の起動でスレッドに知らせて、同じセッションで 1 回だけ続けさせる（resume_thread）。
"""

import logging
import re
import secrets
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections import OrderedDict, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from weakref import WeakValueDictionary

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_bolt.middleware.ignoring_self_events import IgnoringSelfEvents
from slack_sdk.errors import SlackApiError, SlackClientError

from . import approvals, attachments, config, controls, experiments, feedback, model_updates
from . import memory, memory_ui, notion, onboarding, profiles, reply_records, request_tools, review_card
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
from .prompts import render
from .slack_blocks import actions, labeled, plain, posted_ts, publish_card, context_line
from .status import StatusReporter
from .startup import slack_configuration_error
from .turn import Turn, thread_settings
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
_thread_locks = WeakValueDictionary()
_seen_events = OrderedDict()
RECENT_EVENT_LIMIT = 4096
_events_lock = threading.Lock()
_uploads = {}


def thread_lock(key):
    """実行中や順番待ちの処理がある間だけ、同じロックを共有する。"""
    with _events_lock:
        return _thread_locks.setdefault(key, threading.RLock())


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


def post_chunks(client, channel, thread_ts, text, last_blocks=(), *, metadata=None, footer=None):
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
            if footer:
                blocks.append(context_line(footer))
        try:
            res = client.chat_postMessage(**destination, text=chunk, blocks=blocks)
        except SlackApiError as exc:
            # Slack がブロックを拒否したときだけ本文を再送する。承認ボタンは別の投稿に残す。
            if exc.response.get("error") not in {"invalid_blocks", "invalid_blocks_format"}:
                raise
            fallback = f"{chunk}\n\n{footer}" if last and footer else chunk
            res = client.chat_postMessage(**destination, text=fallback)
            if last_blocks and last:
                posted.append(posted_ts(res, channel))
                res = client.chat_postMessage(channel=channel, thread_ts=thread_ts,
                                               text="直前のコマンドを確認してください。", blocks=list(last_blocks))
        posted.append(posted_ts(res, channel))
        if last:
            return posted


def post_reply(client, channel, thread_ts, text, *, reply_id=None, metadata=None, footer=None):
    """最後の投稿と実行記録を結び付ける。通知には reply_id を渡さない。"""
    try:
        ts = post_chunks(client, channel, thread_ts, text, metadata=metadata, footer=footer)[-1]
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
    channel, ts = event["channel"], event["ts"]
    key = sessions.thread_key(channel, event.get("thread_ts") or ts)
    event_key = channel, ts
    with _events_lock:
        if event_key in _seen_events:
            return False
        _seen_events[event_key] = None
        if len(_seen_events) > RECENT_EVENT_LIMIT:
            _seen_events.popitem(last=False)
    state = threadstate.get(key)
    return all(ts not in state.get(field, {}) for field in ("turns", "replies", "deliveries"))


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
    with thread_lock(key) if pending or editing else nullcontext():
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
    with thread_lock(key):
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
    with thread_lock(key):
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
            # 別の CLI が作業中に親だけを再開すると添付や操作が重複する。
            if usage.delegated:
                break
            if attempt < continues:
                post_reply(client, channel, thread_ts, TIMEOUT_NOTICE.format(minutes=minutes))
                prompt = render("timeout", minutes=minutes)
    return TIMEOUT_GIVE_UP.format(minutes=minutes, times=attempt + 1), session, True


def _request_profile(client, channel, thread_ts, *, approving=False):
    profile = profiles.for_channel(client, channel)
    if profile is None:
        message = ("実行先を確認できず、操作はまだ始まっていません。少し待って同じ承認ボタンを押してください。"
                   if approving else "チャンネルと作業場を確認できません。時間をおいてもう一度お試しください。")
        post_reply(client, channel, thread_ts, message)
    return profile


def _cancel_approval(turn, reason):
    if turn.approval_ids:
        approvals.withdraw(turn.key, turn.approval_ids, owner=turn.owner)
        clear_approval_messages(turn.client, turn.channel, turn.key, turn.approval_ids)
    post_reply(turn.client, turn.channel, turn.thread, reason)


def _ready_to_run(turn, current, *, automatic, waited):
    """順番待ちの間に自動返信の停止、追記の取り込み、権限変更があれば実行しない。"""
    if automatic and (turn.ts not in current.get("turns", {}) or not threadstate.accepts_reply(current, turn.ts)):
        return False
    if not turn.feedback and (waited or turn.files):
        latest = _request_profile(turn.client, turn.channel, turn.thread, approving=bool(turn.approval_ids))
        if latest is None:
            return False
        if controls.scope(latest) != turn.target:
            _cancel_approval(turn, "待機中に作業場か権限が変わりました。改めて依頼してください。")
            return False
    if turn.linked and notion.connection(turn.owner) != turn.linked:
        _cancel_approval(turn, "Notion の接続が変わりました。もう一度依頼してください。")
        return False
    return True


def _begin_operation(turn, current):
    """入力がそろってから承認を消費する。修正案の編集中は以前のボタンを無効にする。"""
    if turn.approval_ids:
        if not approvals.approve(turn.key, turn.approval_ids, owner=turn.owner, button=True):
            return False
        clear_approval_messages(turn.client, turn.channel, turn.key, turn.approval_ids)
    if turn.feedback:
        draft = feedback.pending()
        if not draft or draft["thread"] != turn.key:
            return False
        previous = current.get("feedback_card") or {}
        if previous.get("branch") != draft["branch"]:
            previous = {"branch": draft["branch"]}
        threadstate.update(turn.key, feedback_card=dict(previous, editing=True))
    return True


def handle_request(client, event, prompt, model, effort=None, feedback_mode=False, resumed=False,
                   saved_scope=None, saved_files=(), *, approval=(), automatic=False, profile=None,
                   schedule_selection=None, deferred_history=None, followups=()):
    """依頼と添付を先に記録し、同じスレッドの会話を準備・実行・配信の順で処理する。"""
    channel, ts = event["channel"], event["ts"]
    thread = event.get("thread_ts") or ts
    key = sessions.thread_key(channel, thread)
    selected = threadstate.get(key)
    if automatic and not threadstate.accepts_reply(selected, ts):
        return
    profile = profile or _request_profile(client, channel, thread, approving=bool(approval))
    if profile is None or (feedback_mode and profile.external):
        return

    turn = Turn(client, event, ALLOWED_USER_IDS, profile, selected, model, effort,
                feedback_mode=feedback_mode, approval=approval, resumed=resumed, schedule_selection=schedule_selection)
    if saved_scope is not None and turn.scope != saved_scope:
        post_reply(client, channel, thread, "作業場または権限設定が変わったため、前の依頼を再開しませんでした。")
        return
    if not feedback_mode and ("model" not in selected or "effort" not in selected):
        threadstate.update(key, model=turn.model, effort=turn.profile.effort)
    if any(item.get("scope") != turn.approval_scope for item in approval):
        _cancel_approval(turn, "実行先、権限、モデルのいずれかが変わったため、承認した操作を再開しませんでした。")
        return

    turn.prepare_message(prompt, selected, automatic=automatic, saved_files=saved_files,
                         deferred_history=deferred_history, followups=followups)
    registration = nullcontext()
    if not feedback_mode:
        registration = _registered_turn(key, ts, **turn.record(automatic))
    with registration, thread_lock(key), tempfile.TemporaryDirectory() as directory:
        current = threadstate.get(key)
        if not _ready_to_run(turn, current, automatic=automatic, waited=bool(selected.get("turns"))):
            return
        turn.prepare_context(current, Path(directory), thread_brief)
        if not _begin_operation(turn, current):
            return
        status = StatusReporter(client, channel, thread)
        usage = Usage(key, turn.model, turn.profile.effort, turn.resume, task="feedback" if feedback_mode else "normal")
        outcome = _execute_turn(turn, usage, status)
        _deliver_turn(turn, outcome, usage, status)


@dataclass(frozen=True)
class _Outcome:
    text: str | None
    session: str | None
    error: bool
    requests: list


def _run_conversation(turn, usage):
    """再開できない会話を補い、実行中の追記は送信前に同じセッションへ渡す。"""
    def execute(session):
        prompt, inputs = turn.inputs(session)
        return run_turn(turn.client, turn.channel, turn.thread, prompt, session, turn.model, inputs, usage, turn.env,
                        0 if turn.feedback or inputs.transient else TIMEOUT_CONTINUES,
                        on_session=None if turn.feedback else turn.save_session)

    result, session, error = execute(turn.resume)
    if turn.provider == "claude" and error and turn.resume and "No conversation found" in result:
        log.warning("session unavailable, starting a new one reply_id=%s", usage.reply_id)
        result, session, error = execute(None)
    while session and not error and turn.take_followups(usage.reply_id, _has_followups):
        result, session, error = execute(session)
    return result, session, error


def _prepare_actions(turn, result):
    result, requests = controls.prepare_reply(turn.key, turn.latest, turn.directory, turn.tools, result,
                                              can_share=turn.can_share)
    if turn.memories.restricted:
        # メモリーの内容は別の宛先に転記しない。変更は参照した版と照合する。
        safe = [row for row in requests if row["name"] not in (
            *request_tools.ADMIN_REQUESTS, "propose_notion_change", "schedule_task")]
        if len(safe) != len(requests):
            result = "設定の変更や外部への書き込みは、メモリーの参照と分けて依頼してください。"
            requests = safe
    if any(item["name"] == "propose_experiment" for item in requests):
        experiments.withdraw_preview(turn.client, turn.key, turn.owner)
    return result, requests


def _failure_message(approved, failure):
    # CLI のエラーには引数や接続先が含まれ得る。実行済みの操作も一律に再試行させない。
    if approved:
        return "承認した操作の完了を確認できません。もう一度実行する前に、このスレッドで進み具合を確認してください。"
    if failure == "unavailable":
        return "回答を作るサービスを起動できませんでした。管理者にこの投稿を共有してください。"
    reason = "時間内に回答を作れませんでした。" if failure == "timeout" else "回答を最後まで作れませんでした。"
    return reason + "このスレッドで「どこまで進んだ？」と聞くと、続きから確認できます。"


def _execute_turn(turn, usage, status):
    """モデルを呼ぶ範囲だけ参照ツールを開く。配信の前に進捗表示を止める。"""
    status.start()
    requests = []
    try:
        if turn.memories.interactive and turn.resume:
            turn.save_session(turn.resume)
        with turn.reader(usage):
            result, session, error = _run_conversation(turn, usage)
        if not error and turn.tools and turn.owner in ALLOWED_USER_IDS:
            result, requests = _prepare_actions(turn, result)
    except Exception as exc:
        usage.failed(exc)
        log.error("execution failed reply_id=%s (%s)", usage.reply_id, type(exc).__name__)
        session, error = None, True
    finally:
        status.stop()
    if error:
        result = _failure_message(turn.approval_ids, usage.failure)
    if turn.tools.get("weekly_read"):
        usage.task = "weekly"
    usage.finish(error)
    return _Outcome(result, session, error, requests)


def _deliver_turn(turn, outcome, usage, status):
    """メモリーや宛先の変更を照合してから、通常の返信・修正案・操作の提案を配信する。"""
    client, key, ts = turn.client, turn.key, turn.ts
    channel, thread = turn.channel, turn.thread
    share_request = turn.memories.interactive and (turn.directory / "memory.json").exists()
    if share_request or outcome.requests or turn.feedback:
        # 操作や提案は送信中に止まっても自動で再実行しない。通常の返信は replies.deliver が引き取る。
        threadstate.end_turn(key, ts, reply_id=usage.reply_id)
    if ts == thread and (share_request or turn.memories.refs.get("modified")):
        with threadstate.edit(key) as state:
            state.pop("brief", None)
    if share_request:
        status.clear()
        sessions.detach(key, turn.provider)
        if turn.outbox:
            workspace.hold(turn.outbox)
        draft = next((r["arguments"] for r in outcome.requests if r["name"] == "manage_memory"), {})
        _show_memory(client, turn.event, turn.memories, **draft)
        return
    if (outcome.requests or turn.feedback) and not turn.can_share():
        status.clear()
        if turn.outbox:
            workspace.hold(turn.outbox)
        return
    if turn.memories.restricted:
        sessions.detach(key, turn.provider)
    elif outcome.session:
        if turn.feedback:
            feedback.set_session(outcome.session, turn.model, turn.profile.effort)
        else:
            turn.save_session(outcome.session, confirmed=not outcome.error)

    try:
        if turn.feedback:
            try:
                post_reply(client, channel, thread, outcome.text, **usage.reply_fields())
            finally:
                post_proposal(client, channel, thread, outcome.error)
        elif outcome.requests:
            _deliver_actions(turn, outcome, usage, status)
        else:
            reply = turn.reply(outcome.text, usage, outcome.error)
            if not replies.deliver(client, key, ts, reply, ALLOWED_USER_IDS, post_reply, upload_outbox):
                status.clear()
    except Exception:
        log.exception("failed to post reply")
        status.clear()
        if turn.outbox:
            workspace.hold(turn.outbox)
    finally:
        # 本文の投稿失敗や未送信の添付で承認ボタンが消えないようにする。
        if not turn.feedback:
            try:
                post_approval_requests(client, channel, thread, key, can_share=turn.can_share)
            except Exception:
                log.exception("failed to post approval requests")


def _deliver_actions(turn, outcome, usage, status):
    client, key, owner = turn.client, turn.key, turn.owner
    result, figure = _deliver_answer(
        client, key, outcome.text, outcome.requests, usage, status,
        owner=owner, model=turn.model, schedule_selection=turn.schedule_selection, target=turn.target, rows=turn.rows,
    )
    if owner in ALLOWED_USER_IDS and not turn.memories.restricted:
        replies.remember(key, turn.ts, turn.reply(result, usage, outcome.error))
    upload_outbox(client, turn.channel, turn.thread, turn.outbox, can_share=turn.can_share)
    if figure is not None and owner in ALLOWED_USER_IDS:
        try:
            experiments.publish_figure(client, key, owner, turn.target, figure)
        except ValueError as exc:
            post_reply(client, turn.channel, turn.thread, str(exc))


def retry_replies(client):
    """通常の依頼と同じロックを使い、応答を生成中のスレッドは次に回す。"""
    for key, ts in threadstate.due_replies(time.time()):
        lock = thread_lock(key)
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


def _deliver_answer(client, key, answer, requests, usage, status, *, owner, model, schedule_selection,
                    target, rows):
    """実際に表示した回答と、回答後に送る論文用の図の指定を返す。"""
    channel, thread = key.split(":", 1)
    shown = []

    def send_answer():
        post_reply(client, channel, thread, answer, **usage.reply_fields())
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


@app.action(re.compile(r"^(model_targets|setup_guide|experiment_details|rate_reply(?:_up|_down)?)$"))
def acknowledge_only(ack):
    """適用前のチャンネル選択と廃止したボタンには、受信確認だけ返す。"""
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

    with thread_lock(key):
        if request := controls.improvements().respond(client, body, prepare_code=prepare_code):
            event = {"channel": channel, "thread_ts": ts, "ts": ts, "user": user}
            sessions.register(key)
            handle_request(client, event, f"【Bot の修正依頼】{request}", None, feedback_mode=True)


@app.action(re.compile(r"^(experiment_(start|dismiss)|(schedule|notion)_(confirm|dismiss))$"))
def on_thread_card(ack, body, client):
    """実行の承認は同じスレッドの変更が確定してから照合する。"""
    ack()
    owner, message, action = body["user"]["id"], body["message"], body["actions"][0]
    if owner not in ALLOWED_USER_IDS or not message.get("thread_ts"):
        return
    key = sessions.thread_key(body["channel"]["id"], message["thread_ts"])
    kind, operation = action["action_id"].split("_", 1)
    if kind == "experiment":
        log.info("experiment button received action=%s", operation)
        if operation == "dismiss":
            # モデルが条件を検討中でも、表示中の案は取り消せる。カードの更新とは experiments のロックで直列化。
            return experiments.respond(client, key, owner, message["ts"], action)
    with thread_lock(key):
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


@app.action(re.compile(r"^setup_(admin|research)$"))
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
        with thread_lock(key):
            defaults = _request_profile(client, channel, thread_ts)
            if defaults is None:
                return
            selected = threadstate.get(key)
            current_model, current_effort = thread_settings(model_updates.defaults_for(channel, defaults),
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
        if not (model or effort):
            return onboarding.offer_setup(client, channel, event["user"])
        sessions.register(key)
        selected = threadstate.get(key)
        label = MODELS[selected["model"]]["label"]
        text = f"このスレッドでは {label} ({selected['effort']}) を使います。"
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
            if isinstance(exc, SlackApiError) and slack_configuration_error(exc):
                # 接続用トークンや権限の不備は再試行しても直らない。
                raise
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
