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

from . import config, controls, experiments, isolated, jobs, memory, model_updates, notion, profiles, prompts
from . import request_tools, research_review, sessions, skills, slack_delivery, slack_reader, weekly_report, workspace
from .prompts import render
from .usage import Usage

log = logging.getLogger(__name__)


def _current(store, run, profile):
    if profile is None or controls.scope(profile) != run["scope"] or not store.current(run["run_id"]):
        return False
    if run["thread"]:
        return True
    return (jobs.is_weekly(run) and jobs.totals_only(run)
            and controls.is_admin(run["channel"], run["owner"], external=profile.external))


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
def _scheduled_tools(client, store, run, profile, env, memories=None, *, guide_reads=None):
    owner, channel, grant = run["owner"], run["channel"], run.get("notion")
    context = {}
    if memories and memories.shared:
        context.update(scheduled_memory=True, shared_memory=True)
    if run["thread"] and profile.research:
        context["scheduled_research"] = True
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
        with request_tools.serve_reader(root, context, env, call, guide_reads=guide_reads):
            yield replace(profile, request_dir=root, prompt=profile.prompt + skills.instructions(context))


def _outbox(profile, run):
    # 対話中のファイルや前回の結果と混ぜない。
    return workspace.outbox_dir(profile.work_dir, f"job-{run['run_id']}")


@prompts.track()
def execute(client, store, run):
    if run["id"] == jobs.REVIEW_JOB:
        store.finish(run["run_id"], research_review.execute(client, store, run))
        return
    rid = run["run_id"]
    weekly = jobs.is_weekly(run)
    # 週報の集計も読み取りだけ。モデルの呼び出しや Notion の書き込みに進む前だけ再試行する。
    try:
        profile = _target(client, store, run)
        if profile is None:
            store.finish(rid, "access_changed")
            return
        if weekly:
            summary = weekly_report.totals(client, store, run["due_at"], run["timezone"], scheduled=True)
    except Exception as exc:
        if not slack_delivery.temporary(exc):
            if not weekly:
                raise
            log.warning("weekly aggregation failed run_id=%s (%s)", rid, type(exc).__name__)
            store.complete(rid, json.dumps({"error": True, "text": "今週の利用記録を集計できませんでした。"}), time.time())
            return
        retry = json.loads(run["result"] or "{}")
        now = time.time()
        slack_delivery.defer(retry, exc, now=now)
        store.complete(rid, json.dumps(retry), now, retry_start=True)
        log.warning("scheduled start deferred run_id=%s (%s)", rid, type(exc).__name__)
        return
    if weekly:
        if summary is None:
            store.finish(rid, "skipped")
        else:
            store.complete(rid, json.dumps({"text": summary, "error": False}, ensure_ascii=False), time.time())
        return
    model, effort = jobs.selection(run, model_updates.defaults_for(run["channel"], profile))
    profile = controls.improved(profile, run["channel"])
    outbox = _outbox(profile, run)
    profile = replace(profiles.with_outbox(profile, outbox), effort=effort, transient=True)
    due = datetime.fromtimestamp(run["due_at"], ZoneInfo(run["timezone"]))
    prompt = render("scheduled", due=due, timezone=run["timezone"], task=run["task"])
    key = f"scheduled:{rid}"
    usage = Usage(key, model, effort, task="scheduled", channel=run["channel"])
    memories = memory.prepare(client, run["owner"], run["channel"], run["scope"])
    try:
        env = {"AGENT_THREAD": key, "AGENT_SCOPE": run["scope"]}
        with _scheduled_tools(client, store, run, profile, env, memories, guide_reads=usage.guide_reads) as prepared:
            result, _, error = isolated.run_once(prompt, memories.profile(prepared), usage, env)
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
    usage.sources.update(memories.sources)
    usage.finish(error)
    payload = {"text": result, "error": error, **usage.reply_fields()}
    if memories.refs:
        payload["memory"] = memories.refs
    store.complete(rid, json.dumps(payload, ensure_ascii=False), time.time())


def deliver(client, store, run):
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
            if slack_delivery.send_chunk(client, run["channel"], run["thread"] or None, payload, save):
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
    elif not payload["error"] and store.save_delivery(rid, None):
        slack_delivery.upload_outbox(client, run["channel"], thread, _outbox(profile, run),
                                     can_share=lambda: destination() is not None)
    store.finish(rid, "failed" if payload["error"] else "sent")


def sync_defaults(store):
    store.consolidate_weekly(config.ADMIN_CHANNEL_ID)
    store.sync_review(owner=min(config.ADMIN_USER_IDS, default=""), channel=config.ADMIN_CHANNEL_ID,
                      timezone=config.SCHEDULE_TIMEZONE, now=time.time())


def _check(check, *args):
    """別スレッドの失敗も、利用者の情報を含めずに記録する。"""
    try:
        check(*args)
    except Exception as exc:
        log.warning("%s.%s failed (%s)", check.__module__, check.__name__, type(exc).__name__)


def start(client, retry_replies, *, stop):
    """起動時に一度だけ復旧する。CLI の完了を待つ間も準備済みの結果は配信できる。"""
    store = controls.store()
    store.recover()
    sync_defaults(store)
    reports = ThreadPoolExecutor(max_workers=2, thread_name_prefix="experiment-report")
    # 期限を過ぎた週報も新しい担当者で実行する。Slack の起動は待たせない。
    initial = reports.submit(_check, weekly_report.sync, client, store, True)

    def retry():
        # 長い実験報告が並んでいても、作成済みの通常返信は先に届ける。
        while not stop.is_set():
            try:
                retry_replies(client)
            except Exception:
                log.exception("reply retry failed")
            stop.wait(5)

    def loop(claim, process):
        if process is execute:
            initial.result()
        recover = True
        next_check = 0
        while not stop.is_set():
            run = None
            try:
                if process is deliver:
                    try:
                        experiments.poll(client, reports.submit, recover=recover)
                        recover = False
                    except Exception:
                        log.exception("experiment polling failed")
                    if time.monotonic() >= next_check:
                        if next_check:
                            reports.submit(_check, weekly_report.sync, client, store)
                        next_check = time.monotonic() + 3600
                        if config.ADMIN_CHANNEL_ID and config.ADMIN_USER_IDS:
                            reports.submit(_check, model_updates.scan, client)
                if stop.is_set():
                    return
                run = claim(time.time())
                if run:
                    process(client, store, run)
                    continue
            except Exception:
                log.exception("scheduled %s failed", process.__name__)
                if run:
                    try:
                        store.finish(run["run_id"], "unconfirmed")
                    except Exception:
                        log.exception("could not record scheduled failure")
            stop.wait(2)

    workers = [
        threading.Thread(target=retry, daemon=True, name="reply-retry"),
        *(threading.Thread(target=loop, args=(store.claim, execute), daemon=True, name=f"schedule-{i}")
          for i in range(2)),
        threading.Thread(target=loop, args=(store.take_ready, deliver), daemon=True, name="schedule-delivery"),
    ]
    for worker in workers:
        worker.start()

    def drain():
        # 新しい予定を取らず、実行中の結果を次の Bot が配信できる状態まで保存する。
        for worker in workers:
            worker.join()
        reports.shutdown()

    return drain
