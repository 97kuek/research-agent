"""対話とは独立したセッションで定期実行し、指定の時刻に元のスレッドへ届ける。"""

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config, controls, experiments, model_updates, profiles, workspace
from .prompts import render
from .usage import Usage

log = logging.getLogger(__name__)


def _target(client, store, run):
    """実行前・配信前に登録者、チャンネル、作業場と予定の版を再確認する。"""
    if run["owner"] not in config.ALLOWED_USER_IDS or not store.current(run["run_id"]):
        return None
    channel = run["channel"]
    info = client.conversations_info(channel=channel)["channel"]
    if info["id"] != channel or info.get("is_archived") or not info.get("is_member"):
        return None
    profile = profiles.from_info(info)
    if controls.scope(profile) != run["scope"] or not store.current(run["run_id"]):
        return None
    return profile


def _outbox(profile, run):
    # 対話中のファイルや前回の結果と混ぜない。
    return workspace.outbox_dir(profile.work_dir, f"job-{run['run_id']}")


def execute(client, store, run, run_turn):
    profile = _target(client, store, run)
    rid = run["run_id"]
    if profile is None:
        store.finish(rid, "access_changed")
        return
    profile = controls.improved(profile, run["channel"])
    outbox = _outbox(profile, run)
    profile = profiles.allow_edit(profile, outbox)
    settings = json.loads(profile.settings)
    settings["autoMemoryEnabled"] = False
    profile = replace(profile, settings=json.dumps(settings), effort=run["effort"], git_sync=False,
                      prompt=profile.prompt + "\n\n" + render("outbox", dir=outbox))
    due = datetime.fromtimestamp(run["due_at"], ZoneInfo(run["timezone"]))
    prompt = render("scheduled", due=due, timezone=run["timezone"], task=run["task"])
    key = f"scheduled:{rid}"
    usage = Usage(key, run["model"], run["effort"], None, False, scheduled=True)
    try:
        result, _, error = run_turn(client, run["channel"], run["thread"], prompt, None, run["model"],
                                    profile, usage.on_event, {"AGENT_THREAD": key, "AGENT_SCOPE": run["scope"]}, 0)
    except Exception as exc:
        log.error("scheduled CLI failed (%s)", type(exc).__name__)
        result, error = "今回の定期実行でエラーが起きました。モデルと作業場の設定を確認してください。", True
    payload = {"text": result, "footer": usage.finish(error), "error": error, "reply_id": usage.reply_id}
    store.complete(rid, json.dumps(payload, ensure_ascii=False), time.time())


def deliver(client, store, run, post_reply, upload_outbox):
    profile = _target(client, store, run)
    rid = run["run_id"]
    if profile is None:
        store.finish(rid, "access_changed")
        return
    payload = json.loads(run["result"])
    post_reply(client, run["channel"], run["thread"], payload["text"], footer=payload["footer"],
               reply_id=payload.get("reply_id"))
    if not payload["error"] and store.current(rid):
        upload_outbox(client, run["channel"], run["thread"], _outbox(profile, run), scheduled=True)
    store.finish(rid, "failed" if payload["error"] else "sent")


def start(client, run_turn, post_reply, upload_outbox):
    """起動時に一度だけ復旧する。CLI の完了を待つ間も準備済みの結果は配信できる。"""
    store = controls.store()
    store.recover()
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
