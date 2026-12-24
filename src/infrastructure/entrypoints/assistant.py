"""Slack の入口。イベントを受けて依頼を振り分け、assistant の起動と復旧をする。

1 件の依頼の処理は turn.py、Slack への投稿は replies.py、承認の依頼の表示は approval_messages.py が受け持つ。

依頼の入口：
- メンション。モデルとエフォートを指定できるのはここだけ
- 一度メンションされたスレッドへの返信。次にメンションされるまで反応しないよう、モデルが監視を止められる（watching.py）
- 承認・却下のボタン。承認したコマンドは 1 回だけ通る（approvals.py）
- 招待。許可したユーザーに招待されたチャンネルに専用の作業場を用意する（channels.register）

起動したとき：
- 再起動で止まったターンは、スレッドに知らせて、同じセッションで 1 回だけ続けさせる（resume_thread）
- 止まっていたあいだに届いた依頼は、Slack の履歴から拾い直す（catch_up、catchup.py）
- 終わった実験の報告を、スレッドのモデルに頼む監視を始める（experiments.py）
"""

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from slack_bolt import App
from slack_bolt.adapter.socket_mode.websocket_client import SocketModeHandler
from slack_sdk import WebClient

from ..cli import discovery
from ..cli.process import stop_leftovers
from ..settings import prompts
from ..settings.config import (
    ALLOWED_USER_IDS,
    APPROVE_ACTION,
    CHANNELS_FILE,
    LISTENER_WORKERS,
    REJECT_ACTION,
    RESTART_GIVE_UP,
    RESTART_NOTICE,
    RUNTIME_DIR,
    SLACK_APP_TOKEN,
    SLACK_BOT_TOKEN,
    THREAD_MESSAGE_SUBTYPES,
    WORK_DIR,
)
from ..settings.models import catalog
from ..slack import approval_messages, catchup, channels, dashboard, handoff, overview, replies, review, watchdog
from ..slack.events import RecentEvents
from ..slack.messages import parse_mention
from ..slack.retry import RateLimitRetry
from ..storage import approvals, experiments, layout, profiles, sessions, threadstate, watching
from . import builtin_jobs, dispatch, feedback, monitor, notifications, operations, schedule

# Bolt は App を作った時点のログレベルを引き継ぐので、App より先に設定する
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger(__name__)

app = App(token=SLACK_BOT_TOKEN, listener_executor=ThreadPoolExecutor(max_workers=LISTENER_WORKERS))
# 接続が途切れた投稿は届いている可能性がある。再送は明示的に拒否されたときに限る。
app.client.retry_handlers = [RateLimitRetry(max_retry_count=1)]
seen_events = RecentEvents(ttl=catchup.CATCHUP_HOURS * 3600)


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
        status = "作成しました" if created else "登録しました"
        replies.reply(client, channel, thread_ts,
                      f"このチャンネルの作業場 `{work_dir}` を{status}。許可された利用者は調査や実験を依頼できます。\n"
                      "AGENTS.md（原則）、EXPERIMENTS.md（実験記録）、RESEARCH.md（方針）を用意しました。\n"
                      f"作業場やモデルは `{CHANNELS_FILE.name}` の `{name}` で変更できます。")
    except Exception:
        log.exception("failed to register channel %s", channel)


def route(client: WebClient, event: dict, prompt: str, model: str | None, effort: str | None = None, *,
          models=None, active_backend: str | None = None) -> None:
    """承認と分けて会話を進める。"""
    event = {**event, "received_at": time.monotonic()}
    channel = event["channel"]
    thread_ts = event.get("thread_ts") or event["ts"]
    models = models or catalog.current()
    key = sessions.thread_key(channel, thread_ts)
    if pending := approvals.pending(key):
        # 本文では許可も取り下げもしない。配送に失敗したボタンがあれば再掲する。
        approval_messages.post_new(client, channel, thread_ts, key, items=pending)
        prompt = prompts.UNANSWERED_APPROVAL.format(prompt=prompt)
    try:
        try:
            profile = channels.for_channel(client, channel)
        except profiles.UnknownChannel:
            # 招待通知を取りこぼした初回だけ登録し、並行登録も含めて設定を読み直す。
            register_channel(client, channel, thread_ts)
            profile = channels.for_channel(client, channel)
    except (ValueError, OSError):
        log.exception("could not load workspace for %s", channel)
        replies.reply(client, channel, thread_ts, "作業場を確認できません。管理者に research-agent doctor での確認を依頼してください。")
        return
    if model and model not in models:
        replies.reply(client, channel, thread_ts, "指定されたモデルは設定されていません。利用できるモデルは " + "、".join(models) + " です。")
        return
    requested_model = model
    try:
        if active_backend is not None:
            model = sessions.choose_model(models, active_backend, None, profile.model)
        else:
            model = sessions.select_model(key, model, profile.model, models=models)
    except ValueError:
        replies.reply(client, channel, thread_ts, "モデル設定を確認できません。管理者に research-agent doctor での確認を依頼してください。")
        return
    dispatch.run_turn(client, {**event, "requested_model": requested_model}, prompt, model, effort, profile=profile, models=models)


def answer_approval(client: WebClient, event: dict, model: str | None, effort: str | None, approve: bool, ids: list[str] | None = None, *, models=None) -> None:
    """承認待ちの操作を閉じ、元のセッションを続ける。承認なら、同じコマンドが 1 回だけ通るようになる。

    ボタンを表示した時点の実行先で、選んだ操作だけを扱う。
    もう答えが出ていたら、何もしない（ボタンの 2 度押しなど）。
    """
    key = sessions.thread_key(event["channel"], event.get("thread_ts") or event["ts"])
    if not ids or len(ids) != 1 or not approval_messages.displayed(key, ids[0], require_full=approve):
        return
    shown = next((item for item in threadstate.get(key).get("approval_messages", []) if item["ids"] == ids), None)
    item = next((p for p in approvals.pending(key) if p["id"] in ids), None)
    if not shown or not item or event.get("user") not in ALLOWED_USER_IDS:
        return
    if not item.get("owner") or not item.get("workspace"):
        approvals.withdraw(key, ids)
        experiments.withdraw_pending(key, set(ids))
        approval_messages.clear(client, event["channel"], key, ids)
        replies.reply(client, event["channel"], event["thread_ts"], "旧版の承認依頼は本人を確認できません。操作をもう一度依頼してください。")
        return
    if item["owner"] != event["user"]:
        return
    model = shown.get("model") or model
    effort = shown.get("effort") or effort
    profile = channels.refresh(client, event["channel"])
    if item["workspace"] != str(profile.work_dir.resolve()):
        approvals.withdraw(key, ids)
        experiments.withdraw_pending(key, set(ids))
        approval_messages.clear(client, event["channel"], key, ids)
        replies.reply(client, event["channel"], event["thread_ts"], "作業場が変わったため、操作を取り消しました。改めて依頼してください。")
        return
    models = models or catalog.current()
    model = sessions.select_model(key, model, profile.model, models=models)
    items = approvals.approve(key, ids) if approve else approvals.withdraw(key, ids)
    if not items:
        return
    # 同時に届いた操作のうち、決定を記録できた側だけが表示を更新する。
    event = {**event, "approval_message": shown}
    try:
        if approve:
            waited = int((time.time() - items[0]["at"]) // 60)
            commands = f"```\n{items[0]['command']}\n```"
            prompt = prompts.APPROVED.format(time=time.strftime("%H:%M"), waited=waited, commands=commands)
            if origin := experiments.approval_origin(key, items[0]["id"], items[0].get("experiment_dir")):
                event["experiment_ts"] = origin
        else:
            experiments.withdraw_pending(key, set(ids))
            prompt = prompts.REJECTED
        dispatch.run_turn(client, event, prompt, model, effort, profile=profile, models=models, approval="approved" if approve else "rejected")
    finally:
        approval_messages.clear(client, event["channel"], key, ids)


def on_approval_button(client: WebClient, body: dict, approve: bool) -> None:
    """CLI を動かすあいだ Slack を待たせないよう、別スレッドで進める。"""
    user = body["user"]["id"]
    if user not in ALLOWED_USER_IDS:
        log.info("ignored an approval button from %s", user)
        return
    action, message = body["actions"][0], body["message"]
    event = {"channel": body["channel"]["id"], "ts": action["action_ts"], "thread_ts": message.get("thread_ts") or message["ts"], "user": user}
    ids = action["value"].split(",")
    key = sessions.thread_key(event["channel"], event["thread_ts"])
    if len(ids) != 1 or not approval_messages.displayed(key, ids[0], message["ts"], require_full=approve):
        approval_messages.post_new(client, event["channel"], event["thread_ts"], key)
        return
    args = (client, event, None, None, approve, ids)
    threading.Thread(target=answer_approval, args=args, daemon=True).start()


@app.action(overview.EVIDENCE)
@app.action(overview.LATEST)
@app.action(overview.DETAILS)
@app.action(dashboard.WEEK)
@app.action(dashboard.LATEST)
def on_dashboard_button(ack: Callable[[], None], body: dict, client: WebClient) -> None:
    ack()
    operations.open_dashboard(client, schedule.store, body)


@app.action("builtin_approve")
@app.action("builtin_reject")
def on_builtin_button(ack: Callable[[], None], body: dict, client: WebClient) -> None:
    ack()
    builtin_jobs.decide(client, body)


@app.action(feedback.DRAFT)
def on_feedback_link(ack: Callable[[], None]) -> None:
    ack()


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
    active = sessions.registered_backend(key)
    if not active or watching.paused(key, event["ts"]):
        return
    if not accept(event):
        return
    prompt = event.get("text", "").strip()
    if prompt or event.get("files"):
        route(client, {**event, "reaction_ts": event["ts"], "thread_reply": True}, prompt, None, active_backend=active)


# 履歴の再生でも同じ関数を直接呼び出す。
app.event("app_mention")(on_mention)
app.event("message")(on_thread_message)


def resume_thread(key: str, turns: dict[str, dict]) -> None:
    """再起動で終わらなかったターン（threadstate.record_turn の記録）を、スレッドに知らせてから順に続けさせる。

    続けるのは 1 回だけ。続きの実行がまた止まったら、知らせるだけにする。承認はガードが今までどおり止める。
    """
    channel, thread_ts = key.split(":", 1)
    client = app.client
    profile = channels.refresh(client, channel)
    for ts, record in list(turns.items()):
        if (record.get("user") not in ALLOWED_USER_IDS or record.get("workspace") != str(profile.work_dir.resolve())
                or record.get("profile") != profile.name or record.get("approval")):
            threadstate.end_turn(key, ts)
            del turns[ts]
    if not turns:
        log.warning("skipped resuming a turn after authorization check")
        return
    sending = {ts for ts, record in turns.items() if record.get("sending")}
    fresh = {ts: record for ts, record in turns.items() if not record.get("resumed") and ts not in sending}
    log.info("resuming %d of %d unfinished turns in %s", len(fresh), len(turns), key)
    lines = ["返信の途中で停止しました。重複を避けるため再送しません。本文と添付が届いているか確認してください。"] if sending else []
    if len(fresh) + len(sending) < len(turns):
        lines.append(RESTART_GIVE_UP)
    if fresh:
        lines.append(RESTART_NOTICE)
    try:
        replies.reply(client, channel, thread_ts, "\n".join(lines))
    except Exception:
        log.exception("failed to post the restart notice to %s", key)
    if not fresh:
        dispatch.refresh_plan(client, key, failed=True)
    for ts, record in turns.items():
        if record.get("resumed") or ts in sending:
            threadstate.end_turn(key, ts)
            replies.react(client.reactions_remove, channel, record.get("reaction_ts"), "eyes", "no_reaction")
    for ts, record in fresh.items():
        event = {
            "channel": channel, "ts": ts, "thread_ts": thread_ts, "user": record.get("user"),
            "reaction_ts": record.get("reaction_ts"),
            "thread_reply": record.get("thread_reply", False), "report": record.get("report", False),
        }
        prompt = prompts.RESTART_PROMPT.format(now=time.strftime("%m/%d %H:%M"), prompt=record["prompt"])
        try:
            files = tuple((Path(path), mime) for path, mime in record.get("attachments", ()))
            dispatch.run_turn(client, event, prompt, record["model"], record.get("effort"), resumed=True, saved_attachments=files, restored=record, profile=profile)
        except Exception:
            log.exception("failed to resume the turn %s in %s", ts, key)


def catch_up(client: WebClient) -> None:
    """止まっていたあいだに届いた依頼を、届いたときと同じ経路で処理する。同じスレッドの依頼は古い順に 1 件ずつ。"""
    try:
        assistant_id, _ = handoff.identity(client)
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
    layout.prepare(RUNTIME_DIR)
    catalog.current()
    profiles.prepare_workspaces()
    discovery.start()
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    log.info("starting: work_dir=%s allowed_users=%s", WORK_DIR, sorted(ALLOWED_USER_IDS))
    # 新しいターンが動き出す前に、前の assistant の後始末をする（新しいターンの CLI と記録を巻き込まないため）
    stop_leftovers()
    unfinished = threadstate.take_unfinished_turns(experiments.recover)
    notifications.start(app.client, dispatch.report_experiment)
    schedule.start(app.client)
    for key, turns in unfinished.items():
        # 履歴からの再配送も防いでから、開始済みの実験と報告を監視側に任せる。
        channel = key.split(":", 1)[0]
        for ts, record in turns.items():
            seen_events.accept(f"{channel}:{ts}")
            if record.get("registration_pending"):
                continue
            if record.get("monitor_only") or record.get("report_key"):
                threadstate.end_turn(key, ts)
            if record.get("monitor_only"):
                replies.react(app.client.reactions_remove, channel, record.get("reaction_ts"), "eyes", "no_reaction")
        turns = {ts: record for ts, record in turns.items()
                 if not (record.get("registration_pending") or record.get("report_key") or record.get("monitor_only"))}
        if not turns:
            continue
        threading.Thread(target=resume_thread, args=(key, turns), daemon=True, name=f"resume-{key}").start()
    threading.Thread(target=catch_up, args=(app.client,), daemon=True, name="catch-up").start()
    # 標準の Socket Mode クライアントは BrokenPipeError でつなぎ直しを繰り返したまま戻らなかったので、websocket-client 版を使う
    handler = SocketModeHandler(app, SLACK_APP_TOKEN)
    watchdog.attach(handler.client)
    monitor.start(app.client, schedule.store, handler.client)
    handler.start()
