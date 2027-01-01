"""週報は管理先に全研究の合計を1通だけ配信。研究ごとの詳細は依頼時にその場で返す。"""

import json
import logging
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config, controls, profiles, threadstate, usage_report
from .prompts import render
from .usage import model_name, model_label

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
    if not profile or not controls.is_admin(channel, owner, external=profile.external):
        return False
    return store.ensure_weekly(owner=owner, channel=channel, scope=controls.scope(profile),
                               timezone=config.SCHEDULE_TIMEZONE, now=time.time())


def sync(client, store):
    """招待時に保存できなかった記録を補い、管理先だけに週報を登録する。"""
    if threadstate.get(_INVITERS):
        with threadstate.edit(_INVITERS) as inviters:
            for channel, state in inviters.items():
                store.remember_inviter(channel, state["owner"], state["scope"])
            inviters.clear()
    admin = config.ADMIN_CHANNEL_ID
    admins = config.ADMIN_USER_IDS & config.ALLOWED_USER_IDS
    if not admin or not admins:
        return
    sources = store.weekly_sources()
    # 旧版の手動設定には招待記録がない。最初の移行時だけ棚卸しの登録者で補う。
    for channel, state in threadstate.review_targets().items():
        if channel not in sources and channel != admin and state.get("owner") in config.ALLOWED_USER_IDS:
            store.remember_inviter(channel, state["owner"], state["scope"])
    if sources.get(admin, {}).get("registered"):
        return
    try:
        register(store, admin, min(admins), profiles.current(client, admin))
    except Exception as exc:
        log.warning("週報の登録を保留しました (%s)", type(exc).__name__)


def _experiments(channel, scope, start, end):
    finished = {}
    for key, item in threadstate.experiments(channel).items():
        if (key.startswith(channel + ":") and item.get("id") and item.get("code") is not None
                and start <= (item.get("ended") or 0) < end
                and controls.readable_experiment(item, channel, config.ALLOWED_USER_IDS, scope)):
            finished[item["id"]] = (key, item)
    return finished.values()


def totals(client, store, end, timezone, *, scheduled=False):
    """管理先には数値と既知のモデル名だけを返す。研究名・リンク・改善の本文は組み立てない。"""
    start = end - 7 * 86400
    targets = store.weekly_sources()
    targets.update(threadstate.review_targets(include_experiments_for=config.ALLOWED_USER_IDS))
    channels = set()
    count = succeeded = 0
    for channel, state in targets.items():
        if state.get("owner") not in config.ALLOWED_USER_IDS:
            continue
        scope = state["scope"]
        profile = profiles.current(client, channel)
        if not profile or not profile.research or controls.scope(profile) != scope:
            continue
        channels.add(channel)
        for _, item in _experiments(channel, scope, start, end):
            count += 1
            succeeded += item["code"] == 0
    models = usage_report.weekly_models(threadstate.THREADS_FILE.parent, channels, start, end) if channels else []
    changes = controls.improvements().applied_count(channels, start, end)
    if scheduled and not count and models == [] and not changes:
        return None
    dates = [datetime.fromtimestamp(t, ZoneInfo(timezone)).strftime("%m/%d %H:%M") for t in (start, end)]
    lines = ["*Research Agent 利用レポート*", " 〜 ".join(dates), "",
             f"終了した実験　{count}件（成功 {succeeded}件、失敗 {count - succeeded}件）",
             f"反映した改善　{changes}件", "", "*モデル別の利用回数*"]
    if models:
        lines.extend(f"・{model_label(model)}　{n}回" for model, n in models)
    else:
        lines.append("集計できませんでした。" if models is None else "0回")
    return "\n".join(lines)


def on_demand(store, owner, channel, scope):
    """研究の招待者が、次回の配信や実行履歴を動かさずに詳細を読む。"""
    if (owner not in config.ALLOWED_USER_IDS or channel == config.ADMIN_CHANNEL_ID
            or store.weekly_owner(channel, scope) != owner):
        raise ValueError("この研究の週報を確認できません。")
    end = time.time()
    start = end - 7 * 86400
    zone = ZoneInfo(config.SCHEDULE_TIMEZONE)
    experiments = [dict(thread_key=key, 実験名=item["title"], 成功=item["code"] == 0, リンク=item.get("permalink"))
                   for key, item in _experiments(channel, scope, start, end)]
    count = len(experiments)
    succeeded = sum(item["成功"] for item in experiments)
    models = usage_report.weekly_models(threadstate.THREADS_FILE.parent, channel, start, end)
    changes = controls.improvements().applied_since(channel, start, end)
    data = {
        "期間": [datetime.fromtimestamp(t, zone).isoformat(timespec="minutes") for t in (start, end)],
        "終了した実験": dict(合計=count, 成功=succeeded, 失敗=count - succeeded),
        "実験": experiments,
        "使用したモデル": ([dict(モデル=model_name(model), 回数=n) for model, n in models]
                     if models is not None else "対象期間の利用記録を確認できませんでした。"),
        "今週反映した改善": changes,
    }
    summary = render("weekly_data", data=json.dumps(data, ensure_ascii=False))
    return "\n\n".join((render("weekly_now", task=render("weekly_task")), render("weekly_format").strip(), summary))
