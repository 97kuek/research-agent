"""Slack の入口。イベントを受けて依頼を振り分け、assistant の起動と復旧をする。

1 件の依頼の処理は turn.py、Slack への投稿は replies.py、承認の依頼の表示は approval_messages.py が受け持つ。

依頼の入口：
- メンション。モデルとエフォートを指定できるのはここだけ
- 一度メンションされたスレッドへの返信。次にメンションされるまで反応しないよう、モデルが監視を止められる（watching.py）
- 承認・却下のボタンと、承認待ちのスレッドへの「承認」「却下」の返信。承認したコマンドは 1 回だけ通る（approvals.py）
- 招待。許可したユーザーに招待されたチャンネルを、研究用に登録する（channels.register）

起動したとき：
- 再起動で止まったターンは、スレッドに知らせて、同じセッションで 1 回だけ続けさせる（resume_thread）
- 止まっていたあいだに届いた依頼は、Slack の履歴から拾い直す（catch_up、catchup.py）
- 終わった実験の報告を、スレッドのモデルに頼む監視を始める（experiments.py）
"""

import logging
import threading
import time
import unicodedata
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from slack_bolt import App
from slack_bolt.adapter.socket_mode.websocket_client import SocketModeHandler
from slack_sdk import WebClient

from ..cli import discovery
from ..cli.process import stop_leftovers
from ..domain.models import DEFAULT_CODEX_MODEL
from ..settings import prompts
from ..settings.config import (
    ALLOWED_USER_IDS,
    APPROVE_ACTION,
    APPROVE_PATTERN,
    CHANNELS_FILE,
    EFFORT_PATTERN,
    LISTENER_WORKERS,
    OPUS_PATTERN,
    REJECT_ACTION,
    REJECT_PATTERN,
    RESTART_GIVE_UP,
    RESTART_NOTICE,
    RUNTIME_DIR,
    SLACK_APP_TOKEN,
    SLACK_BOT_TOKEN,
    THREAD_MESSAGE_SUBTYPES,
    WORK_DIR,
)
from ..settings.models import catalog
from ..slack import approval_messages, catchup, channels, replies, review, watchdog
from ..slack.events import RecentEvents
from ..slack.messages import strip_user_mentions
from ..slack.retry import RateLimitRetry
from ..storage import approvals, experiments, sessions, threadstate, watching
from . import dispatch, notifications

# Bolt は App を作った時点のログレベルを引き継ぐので、App より先に設定する
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger(__name__)

app = App(token=SLACK_BOT_TOKEN, listener_executor=ThreadPoolExecutor(max_workers=LISTENER_WORKERS))
# 接続が途切れた投稿は届いている可能性がある。再送は明示的に拒否されたときに限る。
app.client.retry_handlers = [RateLimitRetry(max_retry_count=1)]
seen_events = RecentEvents(ttl=catchup.CATCHUP_HOURS * 3600)


def parse_mention(text: str, models=None) -> tuple[str | None, str | None, str]:
    """メンションの本文から (モデル, エフォート, 残りの依頼) を取り出す。指定がなければ None。"""
    prompt = strip_user_mentions(text)
    effort = None
    if m := EFFORT_PATTERN.search(prompt):
        effort, prompt = m.group(1).lower(), EFFORT_PATTERN.sub("", prompt).strip()
    words = prompt.split(maxsplit=1)
    if words:
        alias = words[0].lower()
        if alias == "gpt":
            alias = DEFAULT_CODEX_MODEL
        if alias in (models or catalog.current()):
            return alias, effort, words[1] if len(words) > 1 else ""
    if OPUS_PATTERN.search(prompt):
        return "opus", effort, OPUS_PATTERN.sub("", prompt).strip()
    return None, effort, prompt


def accept(event: dict) -> bool:
    """二重に届いたイベントと、許可していないユーザーの投稿を除く。"""
    event_key = f"{event['channel']}:{event['ts']}"
    if event.get("user") not in ALLOWED_USER_IDS:
        log.info("ignored message from %s", event.get("user"))
        return False
    return seen_events.accept(event_key)


def register_channel(client: WebClient, channel: str, thread_ts: str | None = None) -> None:
    """登録していないチャンネルなら channels.toml に足して、そのことを投稿する。"""
    try:
        if not (registered := channels.register(client, channel)):
            return
        name, work_dir, created = registered
        lines = [
            f"このチャンネルを読み取り中心の設定で登録しました。作業場は `{work_dir}` です。",
            "作業場のフォルダがなかったので作りました。" if created else "",
            "研究の前提や方針は作業場の AGENTS.md に書くと、Claude と Codex の両方が読みます。",
            f"作業場やモデルを変えるときは、`{CHANNELS_FILE.name}` の `{name}` の行を書き換えてください。",
        ]
        replies.reply(client, channel, thread_ts, "\n".join(line for line in lines if line))
    except Exception:
        log.exception("failed to register channel %s", channel)


def route(client: WebClient, event: dict, prompt: str, model: str | None, effort: str | None = None, *, models=None) -> None:
    """承認待ちのスレッドなら、承認への答えかどうかを見分ける。それ以外は通常の依頼として動かす。"""
    event = {**event, "received_at": time.monotonic()}
    channel = event["channel"]
    thread_ts = event.get("thread_ts") or event["ts"]
    # 招待の通知を受け取れなかったチャンネルも、最初の依頼で登録する
    register_channel(client, channel, thread_ts)
    models = models or catalog.current()
    key = sessions.thread_key(channel, thread_ts)
    if pending := approvals.pending(key):
        answer = unicodedata.normalize("NFKC", prompt).strip()
        approve, reject = APPROVE_PATTERN.match(answer), REJECT_PATTERN.match(answer)
        if approve or reject:
            # 承認への答えは、その操作を求めたセッションで続ける
            if model and (models[model].backend == "codex") != sessions.uses_codex(key):
                model = None
            if len(pending) != 1 or (approve and not approval_messages.displayed(key, pending[0]["id"])):
                approval_messages.post_new(client, channel, thread_ts, key)
                replies.reply(client, channel, thread_ts, "対象の操作を確認し、その投稿のボタンで選んでください。")
                return
            answer_approval(client, event, model, effort, approve=bool(approve), ids=[pending[0]["id"]], models=models)
            return
        withdrawn = approvals.withdraw(key)
        experiments.withdraw_pending(key, {item["id"] for item in withdrawn})
        approval_messages.clear(client, channel, key)
        event = {**event, "cancel_plan_completion": True}
        prompt = prompts.UNANSWERED_APPROVAL.format(prompt=prompt)
    profile = channels.for_channel(client, channel)
    model = sessions.select_model(key, model, profile.model, models=models)
    dispatch.run_turn(client, {**event, "search_history": True}, prompt, model, effort, profile=profile, models=models)


def answer_approval(client: WebClient, event: dict, model: str | None, effort: str | None, approve: bool, ids: list[str] | None = None, *, models=None) -> None:
    """承認待ちの操作を閉じ、元のセッションを続ける。承認なら、同じコマンドが 1 回だけ通るようになる。

    ids は答える承認 ID（ボタンは、押したメッセージの分だけ）。なければ、このスレッドの承認待ち全部（返信での答え）。
    もう答えが出ていたら、何もしない（ボタンの 2 度押しなど）。
    """
    key = sessions.thread_key(event["channel"], event.get("thread_ts") or event["ts"])
    if approve and (not ids or len(ids) != 1 or not approval_messages.displayed(key, ids[0])):
        return
    profile = channels.for_channel(client, event["channel"])
    models = models or catalog.current()
    model = sessions.select_model(key, model, profile.model, models=models)
    approval_messages.clear(client, event["channel"], key, ids)
    if not approve:
        if withdrawn := approvals.withdraw(key, ids):
            experiments.withdraw_pending(key, {item["id"] for item in withdrawn})
            dispatch.run_turn(client, {**event, "cancel_plan_completion": True}, prompts.REJECTED, model, effort, profile=profile, models=models, approval="rejected")
        return
    if not (items := approvals.approve(key, ids)):
        return
    waited = int((time.time() - min(item["at"] for item in items)) // 60)
    commands = "\n".join(f"```\n{item['command']}\n```" for item in items)
    prompt = prompts.APPROVED.format(time=time.strftime("%H:%M"), waited=waited, commands=commands)
    origin = experiments.approval_origin(key, items[0]["id"])
    if origin:
        event = {**event, "experiment_ts": origin}
    dispatch.run_turn(client, event, prompt, model, effort, profile=profile, models=models, approval="approved")


def on_approval_button(client: WebClient, body: dict, approve: bool) -> None:
    """返信で答えたときと同じように進める。CLI を動かすあいだ Slack を待たせないよう、別スレッドで進める。"""
    user = body["user"]["id"]
    if user not in ALLOWED_USER_IDS:
        log.info("ignored an approval button from %s", user)
        return
    action, message = body["actions"][0], body["message"]
    event = {"channel": body["channel"]["id"], "ts": action["action_ts"], "thread_ts": message.get("thread_ts") or message["ts"], "user": user}
    ids = action["value"].split(",")
    key = sessions.thread_key(event["channel"], event["thread_ts"])
    if len(ids) != 1 or (approve and not approval_messages.displayed(key, ids[0], message["ts"])):
        approval_messages.post_new(client, event["channel"], event["thread_ts"], key)
        return
    args = (client, event, None, None, approve, ids)
    threading.Thread(target=answer_approval, args=args, daemon=True).start()


@app.action(review.ACTION)
def on_research_choice(ack: Callable[[], None], body: dict, client: WebClient) -> None:
    ack()
    if body["user"]["id"] in ALLOWED_USER_IDS:
        review.apply_choice(client, body)


@app.action(APPROVE_ACTION)
def on_approve(ack: Callable[[], None], body: dict, client: WebClient) -> None:
    ack()
    on_approval_button(client, body, True)


@app.action(REJECT_ACTION)
def on_reject(ack: Callable[[], None], body: dict, client: WebClient) -> None:
    ack()
    on_approval_button(client, body, False)


def on_mention(event: dict, client: WebClient) -> None:
    if not accept(event):
        return
    thread_ts = event.get("thread_ts") or event["ts"]
    watching.mention(sessions.thread_key(event["channel"], thread_ts), event["ts"])
    models = catalog.current()
    model, effort, prompt = parse_mention(event.get("text", ""), models)
    if not prompt and not event.get("files"):
        client.chat_postMessage(channel=event["channel"], thread_ts=thread_ts, text="何をしましょう？")
        return
    route(client, {**event, "reaction_ts": event["ts"]}, prompt, model, effort, models=models)


@app.event("member_joined_channel")
def on_member_joined(event: dict, client: WebClient, context) -> None:
    if event.get("user") != context.bot_user_id or event.get("inviter") not in ALLOWED_USER_IDS:
        return
    threading.Thread(target=register_channel, args=(client, event["channel"]), daemon=True).start()


def on_thread_message(event: dict, client: WebClient, context) -> None:
    """一度メンションされたスレッドでは、監視を止めていなければ、同じ実行先で返信に応じる。"""
    thread_ts = event.get("thread_ts")
    if not thread_ts or event.get("subtype") not in THREAD_MESSAGE_SUBTYPES or event.get("bot_id"):
        return
    # メンション付きの返信は on_mention が処理する
    if f"<@{context.bot_user_id}>" in event.get("text", ""):
        return
    key = sessions.thread_key(event["channel"], thread_ts)
    if not sessions.is_registered(key) or watching.paused(key, event["ts"]):
        return
    if not accept(event):
        return
    prompt = event.get("text", "").strip()
    if prompt or event.get("files"):
        route(client, {**event, "reaction_ts": event["ts"], "thread_reply": True}, prompt, None)


# 履歴の再生でも同じ関数を直接呼び出す。
app.event("app_mention")(on_mention)
app.event("message")(on_thread_message)


def resume_thread(key: str, turns: dict[str, dict]) -> None:
    """再起動で終わらなかったターン（threadstate.record_turn の記録）を、スレッドに知らせてから順に続けさせる。

    続けるのは 1 回だけ。続きの実行がまた止まったら、知らせるだけにする。承認はガードが今までどおり止める。
    """
    channel, thread_ts = key.split(":", 1)
    client = app.client
    fresh = {ts: record for ts, record in turns.items() if not record.get("resumed")}
    log.info("resuming %d of %d unfinished turns in %s", len(fresh), len(turns), key)
    lines = ([RESTART_GIVE_UP] if len(fresh) < len(turns) else []) + ([RESTART_NOTICE] if fresh else [])
    try:
        replies.reply(client, channel, thread_ts, "\n".join(lines))
    except Exception:
        log.exception("failed to post the restart notice to %s", key)
    if not fresh:
        # 続けないので、進行中のままの段取りを「返事を待ってる」に戻す
        dispatch.refresh_plan(client, key)
    for record in turns.values():
        if record.get("resumed"):
            replies.react(client.reactions_remove, channel, record.get("reaction_ts"), "eyes", "no_reaction")
    for ts, record in fresh.items():
        event = {
            "channel": channel, "ts": ts, "thread_ts": thread_ts, "user": record.get("user"),
            "reaction_ts": record.get("reaction_ts"), "cancel_plan_completion": record.get("cancel_plan_completion", False),
            "thread_reply": record.get("thread_reply", False), "report": record.get("report", False),
        }
        prompt = prompts.RESTART_PROMPT.format(now=time.strftime("%m/%d %H:%M"), prompt=record["prompt"])
        try:
            files = tuple((Path(path), mime) for path, mime in record.get("attachments", ()))
            dispatch.run_turn(client, event, prompt, record["model"], record.get("effort"), resumed=True, saved_attachments=files, restored=record)
        except Exception:
            log.exception("failed to resume the turn %s in %s", ts, key)


def catch_up(client: WebClient) -> None:
    """止まっていたあいだに届いた依頼を、届いたときと同じ経路で処理する。同じスレッドの依頼は古い順に 1 件ずつ。"""
    try:
        assistant_id = client.auth_test()["user_id"]
        found = catchup.missed(client, assistant_id)
        handled = experiments.handled_requests() if found else set()
    except Exception:
        log.exception("could not catch up on missed requests")
        return
    context = SimpleNamespace(bot_user_id=assistant_id)
    threads = {}
    for kind, event in found:
        channel, thread_ts = event["channel"], event.get("thread_ts") or event["ts"]
        if f"{channel}:{thread_ts}:{event['ts']}" in handled:
            seen_events.accept(f"{channel}:{event['ts']}")
            continue
        threads.setdefault((channel, thread_ts), []).append((kind, event))

    def replay(events):
        for kind, event in events:
            log.info("catching up on a missed %s in %s:%s", kind, event["channel"], event["ts"])
            try:
                if kind == "mention":
                    on_mention(event, client)
                else:
                    on_thread_message(event, client, context)
            except Exception:
                log.exception("failed to handle a missed request")

    for (channel, thread_ts), events in threads.items():
        threading.Thread(target=replay, args=(events,), daemon=True, name=f"catch-up-{channel}:{thread_ts}").start()


def main() -> None:
    catalog.current()
    discovery.start()
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    log.info("starting: work_dir=%s allowed_users=%s", WORK_DIR, sorted(ALLOWED_USER_IDS))
    # 新しいターンが動き出す前に、前の assistant の後始末をする（新しいターンの CLI と記録を巻き込まないため）
    stop_leftovers()
    unfinished = threadstate.take_unfinished_turns(experiments.recover)
    notifications.start(app.client, dispatch.report_experiment)
    for key, turns in unfinished.items():
        # 履歴からの再配送も防いでから、開始済みの実験と報告を監視側に任せる。
        channel = key.split(":", 1)[0]
        for ts, record in turns.items():
            seen_events.accept(f"{channel}:{ts}")
            if record.get("monitor_only"):
                replies.react(app.client.reactions_remove, channel, record.get("reaction_ts"), "eyes", "no_reaction")
        turns = {ts: record for ts, record in turns.items() if not record.get("report_key") and not record.get("monitor_only")}
        if not turns:
            continue
        threading.Thread(target=resume_thread, args=(key, turns), daemon=True, name=f"resume-{key}").start()
    threading.Thread(target=catch_up, args=(app.client,), daemon=True, name="catch-up").start()
    # 標準の Socket Mode クライアントは BrokenPipeError でつなぎ直しを繰り返したまま戻らなかったので、websocket-client 版を使う
    handler = SocketModeHandler(app, SLACK_APP_TOKEN)
    watchdog.attach(handler.client)
    handler.start()
