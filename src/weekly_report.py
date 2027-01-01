"""研究ごとに最初の予定を一度だけ作り、実行時に同じ研究の集計を渡す。"""

import json
import logging
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config, controls, jobs, profiles, threadstate, usage_report
from .prompts import render
from .usage import model_name

log = logging.getLogger(__name__)
_INVITERS = "_weekly_inviters"


def remember_inviter(channel, owner, scope):
    """予定 DB が使えない間だけ、従来の保管場所に招待者を退避する。"""
    if channel in threadstate.get(_INVITERS):
        return False
    try:
        return controls.store().remember_inviter(channel, owner, scope)
    except (OSError, sqlite3.Error):
        with threadstate.edit(_INVITERS) as inviters:
            inviters.setdefault(channel, {"owner": owner, "scope": scope})
        return True


def register(store, channel, owner, profile):
    if owner not in config.ALLOWED_USER_IDS or not profile or not profile.research:
        return False
    return store.ensure_weekly(owner=owner, channel=channel, scope=controls.scope(profile),
                               timezone=config.SCHEDULE_TIMEZONE, now=time.time())


def sync(client, store):
    """既存の研究と、招待時に登録できなかった研究を補う。停止・削除した予定には触れない。"""
    if threadstate.get(_INVITERS):
        with threadstate.edit(_INVITERS) as inviters:
            for channel, state in inviters.items():
                store.remember_inviter(channel, state["owner"], state["scope"])
            inviters.clear()
    # 招待者の記録がない旧版の研究だけ、従来の棚卸し対象から週報を作る。
    targets = threadstate.review_targets()
    targets.update(store.weekly_inviters())
    for channel in targets.keys() - store.weekly_defaults():
        try:
            state = targets[channel]
            profile = profiles.current(client, channel)
            if profile and controls.scope(profile) == state["scope"]:
                register(store, channel, state["owner"], profile)
        except Exception as exc:
            log.warning("週報の登録を保留しました (%s)", type(exc).__name__)


def on_demand(store, owner, channel, scope):
    """依頼者自身の週報を、次回の配信や実行履歴を動かさずに読み直す。"""
    for job in store.list(owner, channel, ""):
        if jobs.is_weekly(job) and job["scope"] == scope:
            break
    else:
        if store.deleted_weekly(owner, channel, scope) is None:
            raise ValueError("この研究の週報を確認できません。")
        job = dict(channel=channel, scope=scope, **jobs.weekly_settings(config.SCHEDULE_TIMEZONE))
    return render("weekly_now", task=job["task"]) + "\n\n" + materials({**job, "due_at": time.time()})


def materials(run, *, scheduled=False):
    """配信を基準とする直近7日間。活動のない週は初期設定の定期配信だけを休む。"""
    channel = run["channel"]
    end = min(run["due_at"], time.time())
    start = end - 7 * 86400
    zone = ZoneInfo(run["timezone"])
    experiments = {}
    for key, item in threadstate.experiments(channel).items():
        if (key.startswith(channel + ":") and item.get("id") and item.get("code") is not None
                and start <= (item.get("ended") or 0) < end
                and controls.readable_experiment(item, channel, config.ALLOWED_USER_IDS, run["scope"])):
            experiments[item["id"]] = dict(thread_key=key, 実験名=item["title"], 成功=item["code"] == 0,
                                            リンク=item.get("permalink"))
    count = len(experiments)
    succeeded = sum(item["成功"] for item in experiments.values())
    models = usage_report.weekly_models(threadstate.THREADS_FILE.parent, channel, start, end)
    changes = controls.improvements().applied_since(channel, start, end)
    defaults = jobs.weekly_settings(config.SCHEDULE_TIMEZONE)
    if (scheduled and not experiments and models == [] and not changes
            and jobs.same_schedule(run, dict(defaults, model=None, effort=None))):
        return None
    data = {
        "期間": [datetime.fromtimestamp(t, zone).isoformat(timespec="minutes") for t in (start, end)],
        "終了した実験": dict(合計=count, 成功=succeeded, 失敗=count - succeeded),
        "実験": list(experiments.values()),
        "使用したモデル": ([dict(モデル=model_name(model), 回数=n) for model, n in models]
                     if models is not None else "対象期間の利用記録を確認できませんでした。"),
        "今週反映した改善": changes,
    }
    summary = render("weekly_data", data=json.dumps(data, ensure_ascii=False))
    if run["task"] == defaults["task"]:
        return render("weekly_format").strip() + "\n\n" + summary
    return summary
