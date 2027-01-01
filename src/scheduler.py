"""対話とは独立したセッションで定期実行し、指定の時刻に元のスレッドへ届ける。"""

import json
import logging
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, controls, experiments, jobs, memory, model_updates, notion, profiles
from . import request_tools, research_review, sessions, skills, slack_delivery, slack_reader, weekly_report, workspace
from . import skill_execution, skill_settings
from .prompts import render
from .usage import Usage

log = logging.getLogger(__name__)


def _current(store, run, profile):
    if profile is None or controls.scope(profile) != run["scope"] or not store.current(run["run_id"]):
        return False
    return bool(run["thread"]) or (jobs.is_weekly(run) and profile.research)


def _target(client, store, run, *, delivering=False):
    """実行前・配信前に登録者、チャンネル、作業場と予定の版を再確認する。"""
    if run["owner"] not in config.ALLOWED_USER_IDS or not store.current(run["run_id"]):
        return None
    if run.get("notion"):
        try:
            profile = controls.notion_target(client, run["owner"], run["channel"], run["notion"],
                                             delivering=delivering)
        except notion.NotionTemporaryError as exc:
            # 配信直前の読み取りだけ再試行する。ページ作成やモデルの実行は繰り返さない。
            raise ConnectionError("Notion の共有状態を確認できません。") from exc
        except ValueError:
            return None
    else:
        profile = profiles.current(client, run["channel"])
    return profile if _current(store, run, profile) else None


@contextmanager
def _scheduled_tools(client, store, run, profile, env, memories=None, *, model=None, usage=None):
    owner, channel, grant = run["owner"], run["channel"], run.get("notion")
    context = {}
    if memories and memories.shared:
        context.update(scheduled_memory=True, shared_memory=True)
    if run["thread"] and profile.research:
        context["scheduled_research"] = True
        if model:
            skill_settings.configure(context, owner, model, profile.effort)
    if grant:
        binding, add = notion.grant(owner, channel, grant)
        context["notion"] = {binding.key: {"name": binding.name, "write": add, "kind": binding.kind}}
    if not context:
        yield profile
        return

    def call(name, args):
        if name in ("read_memory", "read_paper_history"):
            if _target(client, store, run) is None:
                raise ValueError("予定や権限を確認できません。")
            if name == "read_paper_history":
                return slack_reader.paper_history(client, channel, run["thread"], **args)
            return memories.read(client, **args)
        if not grant:
            raise notion.NotionError("この予定には Notion の操作が登録されていません。")
        if name == "add_notion_page" and memories and memories.restricted:
            raise notion.NotionError("共有先を限定したメモリーの参照後は、Notion に書き込めません。")
        return notion.tool(client, owner, channel, name, args, scheduled=grant,
                           current=lambda profile: _current(store, run, profile))

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        request_tools.write_context(root, context)
        with skill_execution.serve(root, context, env, call, profile=profile, usage=usage,
                                   authorized=lambda: _target(client, store, run) is not None):
            yield replace(profile, request_dir=root, prompt=profile.prompt + skills.instructions(context))


def _outbox(profile, run):
    # 対話中のファイルや前回の結果と混ぜない。
    return workspace.outbox_dir(profile.work_dir, f"job-{run['run_id']}")


def execute(client, store, run, run_turn):
    if run["id"] == jobs.REVIEW_JOB:
        store.finish(run["run_id"], research_review.execute(client, store, run, run_turn))
        return
    rid = run["run_id"]
    # モデルの呼び出しや Notion の書き込みに進む前だけ、同じ回の確認をやり直せる。
    try:
        profile = _target(client, store, run)
    except Exception as exc:
        if not slack_delivery.temporary(exc):
            raise
        retry = json.loads(run["result"] or "{}")
        now = time.time()
        slack_delivery.defer(retry, exc, now=now)
        store.complete(rid, json.dumps(retry), now, retry_start=True)
        log.warning("scheduled start deferred run_id=%s (%s)", rid, type(exc).__name__)
        return
    if profile is None:
        store.finish(rid, "access_changed")
        return
    weekly = jobs.is_weekly(run)
    if weekly:
        try:
            summary = weekly_report.materials(run, scheduled=True)
        except Exception as exc:
            log.warning("weekly aggregation failed run_id=%s (%s)", rid, type(exc).__name__)
            store.complete(rid, json.dumps({"error": True, "text": "今週の利用記録を集計できませんでした。"}), time.time())
            return
        if summary is None:
            store.finish(rid, "skipped")
            return
    model, effort = jobs.selection(run, model_updates.defaults_for(run["channel"], profile))
    profile = controls.improved(profile, run["channel"])
    outbox = _outbox(profile, run)
    profile = replace(profiles.with_outbox(profile, outbox), effort=effort, transient=True)
    due = datetime.fromtimestamp(run["due_at"], ZoneInfo(run["timezone"]))
    prompt = render("scheduled", due=due, timezone=run["timezone"], task=run["task"])
    key = f"scheduled:{rid}"
    usage = Usage(key, model, effort, task="scheduled_weekly" if weekly else "scheduled", channel=run["channel"])
    memories = memory.prepare(client, run["owner"], run["channel"], run["scope"])
    try:
        if weekly:
            prompt += "\n\n" + summary
        env = {"AGENT_THREAD": key, "AGENT_SCOPE": run["scope"]}
        # 個人の返信設定は回答をまとめる側だけに渡す。委任先とは今回の出力先を共有する。
        with _scheduled_tools(client, store, run, profile, env, memories,
                              model=model, usage=usage) as prepared:
            result, _, error = run_turn(client, run["channel"], run["thread"], prompt, None, model,
                                        memories.profile(prepared), usage, env, 0)
    except Exception as exc:
        usage.failed(exc)
        log.error("scheduled CLI failed reply_id=%s (%s)", usage.reply_id, type(exc).__name__)
        error = True
    if error:
        result = "今回の定期実行の結果をまとめられませんでした。"
        if run.get("notion", "").startswith("add:"):
            result += "重複を防ぐため、やり直す前に Notion の登録状況を確認してください。"
        else:
            result += "今回分が必要なら、このスレッドで「今回の分を確認して」と依頼してください。"
        workspace.hold(outbox)
    usage.finish(error)
    payload = {"text": result, "error": error, **usage.reply_fields()}
    if memories.refs:
        payload["memory"] = memories.refs
    store.complete(rid, json.dumps(payload, ensure_ascii=False), time.time())


def deliver(client, store, run, post_reply, upload_outbox):
    """本文の配信だけを再開する。モデルを再実行せず、送信済みの部分を繰り返さない。"""
    rid = run["run_id"]
    payload = json.loads(run["result"])
    client = slack_delivery.without_retries(client)

    def save(*, retry=False):
        payload.setdefault("receipt", None)
        if not store.save_delivery(rid, json.dumps(payload, ensure_ascii=False), retry=retry):
            raise ValueError("定期実行の設定が変わりました。")

    def destination():
        """本文の各投稿と添付の直前に、同じ配信先とメモリーの版を確かめる。"""
        profile = _target(client, store, run, delivering=True)
        if profile is not None:
            try:
                memory.check(client, run["owner"], run["channel"], run["scope"], payload.get("memory"))
            except (PermissionError, ValueError):
                return None
        return profile

    try:
        while True:
            profile = destination()
            if profile is None:
                store.finish(rid, "access_changed")
                return
            if slack_delivery.send_chunk(client, run["channel"], run["thread"] or None, payload, post_reply, save):
                break
    except Exception as exc:
        if not slack_delivery.temporary(exc):
            raise
        slack_delivery.defer(payload, exc, now=time.time())
        save(retry=True)
        log.warning("scheduled delivery deferred run_id=%s (%s)", rid, type(exc).__name__)
        return

    thread = run["thread"] or payload["first_ts"]
    if not run["thread"]:
        sessions.register_posted(sessions.thread_key(run["channel"], thread))
    # 本文を確定してから添付する。添付中の中断で本文やファイルを二重に送らない。
    if not payload["error"] and store.save_delivery(rid, None):
        upload_outbox(client, run["channel"], thread, _outbox(profile, run),
                      can_share=lambda: destination() is not None)
    store.finish(rid, "failed" if payload["error"] else "sent")


def sync_review(store):
    store.sync_review(owner=min(config.ADMIN_USER_IDS, default=""), channel=config.ADMIN_CHANNEL_ID,
                      timezone=config.SCHEDULE_TIMEZONE, now=time.time())


def start(client, run_turn, post_reply, upload_outbox, retry_replies):
    """起動時に一度だけ復旧する。CLI の完了を待つ間も準備済みの結果は配信できる。"""
    store = controls.store()
    store.recover()
    sync_review(store)
    reports = ThreadPoolExecutor(max_workers=2, thread_name_prefix="experiment-report")

    def retry():
        # 長い実験報告が並んでいても、作成済みの通常返信は先に届ける。
        while True:
            try:
                retry_replies(client)
            except Exception:
                log.exception("reply retry failed")
            time.sleep(5)

    def loop(claim, process, *callbacks):
        recover = True
        next_check = 0
        while True:
            run = None
            try:
                if process is deliver:
                    try:
                        experiments.poll(client, run_turn, post_reply, reports.submit, recover=recover)
                        recover = False
                    except Exception:
                        log.exception("experiment polling failed")
                    if time.monotonic() >= next_check:
                        next_check = time.monotonic() + 3600
                        reports.submit(weekly_report.sync, client, store)
                        if config.ADMIN_CHANNEL_ID and config.ADMIN_USER_IDS:
                            reports.submit(model_updates.scan, client)
                run = claim(time.time())
                if run:
                    process(client, store, run, *callbacks)
                    continue
            except Exception:
                log.exception("scheduled %s failed", process.__name__)
                if run:
                    try:
                        store.finish(run["run_id"], "unconfirmed")
                    except Exception:
                        log.exception("could not record scheduled failure")
            time.sleep(2)

    threading.Thread(target=retry, daemon=True, name="reply-retry").start()
    for index in range(2):
        threading.Thread(target=loop, args=(store.claim, execute, run_turn),
                         daemon=True, name=f"schedule-{index}").start()
    threading.Thread(target=loop, args=(store.take_ready, deliver, post_reply, upload_outbox),
                     daemon=True, name="schedule-delivery").start()
