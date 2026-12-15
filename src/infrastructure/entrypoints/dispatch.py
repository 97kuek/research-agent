"""Slack の入口でターンに必要なモデル実行、保存先、通知先を組み合わせる。"""

import logging
import threading
import time
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import replace

from slack_sdk import WebClient

from ...application import review, turn
from ...application.ports import TurnServices
from ...application.request import Request
from ...application.trace import Trace, fingerprint
from ...domain.models import REPORTER_MODEL, Model
from ...domain.profile import Attachment, Profile
from ..cli import runner, toolsets
from ..settings import prompts
from ..settings.models import catalog
from ..slack import channels, messages, replies, retry
from ..slack.conversation import SlackConversation
from ..slack.plan import PlanReporter
from ..slack.status import StatusReporter
from ..storage import approvals, experiments, research, sessions, threadstate, traces, watching
from . import channel_jobs, notifications, schedule

log = logging.getLogger(__name__)


def run_turn(client: WebClient, event: dict, prompt: str, model: str, effort: str | None = None, resumed: bool = False,
        saved_attachments: Sequence[Attachment] = (), profile: Profile | None = None, *, models=None, approval: str | None = None, restored: dict | None = None) -> None:
    """依頼の投稿に受付（eyes）を付けてターンを動かし、成功したら完了（white_check_mark）に替える。

    effort は、メッセージで指定したときだけチャンネルの既定を上書きする。
    resumed は再起動で止まったターンの続きで、また止まっても、もう続けない。
    """
    channel, reaction_ts = event["channel"], event.get("reaction_ts")
    trace = Trace(event.get("received_at", time.monotonic()))
    token = retry.attempts.set(0)
    request = None
    try:
        replies.react(client.reactions_add, channel, reaction_ts, "eyes", "already_reacted")
        with ExitStack() as cleanup, messages.turn_history():
            profile = profile or channels.for_channel(client, channel)
            if effort:
                profile = replace(profile, effort=effort)
            models = models or catalog.current()
            restored = restored or {}
            target = Model(**restored["target"]) if restored.get("target") else models[model]
            reporter = Model(**restored["reporter"]) if restored.get("reporter") else models[REPORTER_MODEL]
            profile = toolsets.for_turn(profile, target, report=event.get("report", False))
            # スレッド固有の outbox 権限を足す前に比較用の版を決める。
            trace.toolset_version = fingerprint(toolsets.version_input(profile, target.backend))
            request = Request(
                channel=channel, ts=event["ts"], thread_ts=event.get("thread_ts") or event["ts"], user=event.get("user"),
                prompt=prompt, model=model, target=target, reporter=reporter, profile=profile,
                experiment_ts=restored.get("experiment_ts") or event.get("experiment_ts"),
                trace=trace, resumed=resumed, approval=approval, received_at=trace.received_at, reaction_ts=reaction_ts,
                thread_reply=event.get("thread_reply", False), report=event.get("report", False), report_key=event.get("report_key"),
                search_history=event.get("search_history", False), cancel_plan_completion=event.get("cancel_plan_completion", False),
            )
            services = TurnServices(
                jobs=channel_jobs.ChannelJobs(client, schedule.store, event.get("requested_model"), effort, schedule.active),
                sessions=sessions, threads=threadstate, watching=watching, experiments=experiments,
                confirm_report=notifications.confirm_report, pending=approvals.pending, run_model=runner.run,
                write_report=runner.write_report, review=_review, write_review=runner.write_review,
            )
            completed = turn.run(request, SlackConversation(client, event, open_experiment_thread), services, saved_attachments, cleanup)
    finally:
        try:
            traces.append(trace.finish(key=f"{channel}:{event['ts']}", resumed=resumed, approval=approval,
                                       slack_retries=retry.attempts.get(), request=request))
        except Exception as error:
            log.warning("could not record turn trace (%s)", type(error).__name__)
        finally:
            retry.attempts.reset(token)
        replies.react(client.reactions_remove, channel, reaction_ts, "eyes", "no_reaction")
    if completed:
        replies.react(client.reactions_add, channel, reaction_ts, "white_check_mark", "already_reacted")


def _review(request: Request, question: str, on_event) -> None:
    notes = research.Notes(request.profile, request.channel, request.user or "")
    request.review, request.proposals = review.reflect(
        notes, request.thread_ts, lambda data: runner.review(data, request.target, on_event), request.report_key, question,
    )


def start_in_background(client: WebClient, channel: str, thread_ts: str, user: str | None, prompt: str, name: str, model: str | None = None,
                        report_key: str | None = None) -> threading.Thread:
    """利用者の投稿なしで、スレッドのモデルにターンを動かす。いまの時刻を依頼の ts にする。report_key は報告する実験の識別子。"""
    key = sessions.thread_key(channel, thread_ts)
    event = {"channel": channel, "ts": f"{time.time():.6f}", "thread_ts": thread_ts, "user": user, "report": report_key is not None, "report_key": report_key}
    models = catalog.current()
    model = sessions.select_model(key, model, channels.for_channel(client, channel).model, models=models)
    worker = threading.Thread(target=run_turn, args=(client, event, prompt, model), kwargs={"models": models}, daemon=True, name=f"{name}-{key}")
    worker.start()
    return worker


def report_experiment(client: WebClient, record: dict, prompt: str) -> threading.Thread:
    """終わった実験の結果を、スレッドのモデルにまとめさせる（experiments.notify_ready から呼ぶ）。"""
    return start_in_background(client, record["channel"], record["thread_ts"], record["user"], prompt, "experiment", report_key=record["key"])


def open_experiment_thread(client: WebClient, channel: str, thread_ts: str, user: str | None, model: str, title: str, brief: str) -> None:
    """別の実験を新しいスレッドで始め、同じモデルの新しいセッションに、モデルが書いた引き継ぎを渡して続きを頼む。

    セッションは引き継がない。分岐させると、スレッドを分けるたびに前の実験のやりとりが積み重なっていくため。
    研究の文脈は作業場（AGENTS.md や計画のファイル）にあり、新しいセッションでも読める。
    """
    old_link = replies.permalink(client, channel, thread_ts)
    try:
        # 親はチャンネルに並ぶ見出しなので題だけにする。前のスレッドへのリンクを入れると引用として展開され、返信のように見える
        posted = client.chat_postMessage(channel=channel, text=f"▶︎ {title}", unfurl_links=False, unfurl_media=False)
    except Exception:
        log.exception("could not open a thread for %s in %s", title, channel)
        replies.reply(client, channel, thread_ts, "新しいスレッドを作れませんでした。続けるには、チャンネルで新しく依頼してください。")
        return
    new_ts = posted["ts"]
    new_link = replies.permalink(client, channel, new_ts)
    replies.reply(client, channel, thread_ts, f"「{title}」は新しいスレッドで続けます: {new_link}" if new_link else f"「{title}」は新しいスレッドで続けます。")
    prompt = prompts.NEW_THREAD_PROMPT.format(title=title, link=old_link or "（リンクなし）", brief=brief or "（なし）")
    start_in_background(client, channel, new_ts, user, prompt, "new-thread", model)


def refresh_plan(client: WebClient, key: str) -> None:
    """ターンの外で、段取りに添えた「待っていること」を書き換える。ターンの途中なら、終わるときに書き直すので何もしない。"""
    lock = turn.thread_lock(key)
    if not lock.acquire(blocking=False):
        return
    try:
        channel, thread_ts = key.split(":", 1)
        pending = bool(approvals.pending(key))
        PlanReporter(client, channel, thread_ts, key).finish(pending)
        StatusReporter(client, channel, thread_ts).stop(pending)
    except Exception:
        log.exception("failed to refresh the plan of %s", key)
    finally:
        lock.release()
