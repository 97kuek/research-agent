"""対話とは独立したセッションで定期実行し、指定の時刻に元のスレッドへ届ける。"""

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config, controls, experiments, jobs, model_updates, profiles, rating_review, slack_delivery, workspace
from .prompts import render
from .usage import Usage

log = logging.getLogger(__name__)


def _target(client, store, run):
    """実行前・配信前に登録者、チャンネル、作業場と予定の版を再確認する。"""
    if run["owner"] not in config.ALLOWED_USER_IDS or not store.current(run["run_id"]):
        return None
    profile = profiles.current(client, run["channel"])
    if profile is None or controls.scope(profile) != run["scope"] or not store.current(run["run_id"]):
        return None
    return profile


def _outbox(profile, run):
    # 対話中のファイルや前回の結果と混ぜない。
    return workspace.outbox_dir(profile.work_dir, f"job-{run['run_id']}")


def execute(client, store, run, run_turn):
    if run["id"] == jobs.REVIEW_JOB:
        status = rating_review.execute(client, store, run, run_turn)
        store.finish(run["run_id"], status)
        return
    profile = _target(client, store, run)
    rid = run["run_id"]
    if profile is None:
        store.finish(rid, "access_changed")
        return
    profile = controls.improved(profile, run["channel"])
    profile = profiles.with_outbox(profile, _outbox(profile, run))
    settings = json.loads(profile.settings)
    settings["autoMemoryEnabled"] = False
    profile = replace(profile, settings=json.dumps(settings), effort=run["effort"], git_sync=False)
    due = datetime.fromtimestamp(run["due_at"], ZoneInfo(run["timezone"]))
    prompt = render("scheduled", due=due, timezone=run["timezone"], task=run["task"])
    key = f"scheduled:{rid}"
    usage = Usage(key, run["model"], run["effort"], None, False, scheduled=True)
    try:
        result, _, error = run_turn(client, run["channel"], run["thread"], prompt, None, run["model"],
                                    profile, usage, {"AGENT_THREAD": key, "AGENT_SCOPE": run["scope"]}, 0)
    except Exception as exc:
        usage.failed(exc)
        log.error("scheduled CLI failed reply_id=%s (%s)", usage.reply_id, type(exc).__name__)
        result, error = "今回の定期実行でエラーが起きました。モデルと作業場の設定を確認してください。", True
    payload = {"text": result, "footer": usage.finish(error), "error": error, "reply_id": usage.reply_id}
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

    try:
        while True:
            profile = _target(client, store, run)
            if profile is None:
                store.finish(rid, "access_changed")
                return
            if slack_delivery.send_chunk(client, run["channel"], run["thread"], payload, post_reply, save):
                break
    except Exception as exc:
        if isinstance(exc, (PermissionError, FileNotFoundError, NotADirectoryError)) or not slack_delivery.temporary(exc):
            raise
        slack_delivery.defer(payload, exc, now=time.time())
        save(retry=True)
        log.warning("scheduled delivery deferred run_id=%s (%s)", rid, type(exc).__name__)
        return

    # 本文を確定してから添付する。添付中の中断で本文やファイルを二重に送らない。
    if not payload["error"] and store.save_delivery(rid, None):
        upload_outbox(client, run["channel"], run["thread"], _outbox(profile, run), scheduled=True)
    store.finish(rid, "failed" if payload["error"] else "sent")


def start(client, run_turn, post_reply, upload_outbox):
    """起動時に一度だけ復旧する。CLI の完了を待つ間も準備済みの結果は配信できる。"""
    store = controls.store()
    store.recover()
    store.sync_rating_review(owner=min(config.ADMIN_USER_IDS, default=""), channel=config.ADMIN_CHANNEL_ID,
                             timezone=config.SCHEDULE_TIMEZONE, now=time.time())
    reports = ThreadPoolExecutor(max_workers=2, thread_name_prefix="experiment-report")

    def loop(claim, process, *callbacks):
        recover = True
        next_check = 0
        while True:
            run = None
            try:
                if process is deliver:
                    experiments.poll(client, run_turn, post_reply, reports.submit, recover=recover)
                    recover = False
                    if config.ADMIN_CHANNEL_ID and config.ADMIN_USER_IDS and time.monotonic() >= next_check:
                        next_check = time.monotonic() + 3600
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

    for index in range(2):
        threading.Thread(target=loop, args=(store.claim, execute, run_turn),
                         daemon=True, name=f"schedule-{index}").start()
    threading.Thread(target=loop, args=(store.take_ready, deliver, post_reply, upload_outbox),
                     daemon=True, name="schedule-delivery").start()
