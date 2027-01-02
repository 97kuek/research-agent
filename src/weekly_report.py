"""週報は管理先に全研究の合計を1通だけ配信。研究ごとの詳細は依頼時にその場で返す。"""

import json
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from slack_sdk.errors import SlackApiError

from . import config, controls, nightly_changes, profiles, threadstate, usage_report
from .prompts import render
from .usage import model_name, model_label

_INVITERS = "_weekly_inviters"
_WEEK = 7 * 86400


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


def register(store, channel, owner, profile, *, previous=None):
    if not profile or not controls.is_admin(channel, owner, external=profile.external):
        return False
    return store.ensure_weekly(owner=owner, channel=channel, scope=controls.scope(profile),
                               timezone=config.SCHEDULE_TIMEZONE, now=time.time(), previous=previous)


def sync(client, store, refresh=False):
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
    sources = store.weekly_sources(None if refresh else admin)
    current = sources.get(admin, {})
    owner = current.get("owner")
    if not refresh and current.get("registered") and owner in admins:
        return
    # 旧版の手動設定には招待記録がない。起動時や管理先の登録時に棚卸しの登録者で補う。
    if not refresh:
        sources = store.weekly_sources()
    for channel, state in threadstate.review_targets().items():
        if channel not in sources and channel != admin and state.get("owner") in config.ALLOWED_USER_IDS:
            store.remember_inviter(channel, state["owner"], state["scope"])
    register(store, admin, owner if owner in admins else min(admins), profiles.current(client, admin), previous=current)


def _experiments(channel, scope, start, end):
    finished = {}
    for key, item in threadstate.experiments(channel).items():
        if (key.startswith(channel + ":") and item.get("id") and item.get("code") is not None
                and start <= (item.get("ended") or 0) < end
                and controls.readable_experiment(item, channel, config.ALLOWED_USER_IDS, scope)):
            finished[item["id"]] = (key, item)
    return finished.values()


def _models(channels, start, end, activity):
    counts, incomplete = usage_report.weekly_models(threadstate.THREADS_FILE.parent, channels, start, end,
                                                    active=bool(activity))
    if not incomplete:
        return counts, ""
    return counts, "一部の記録が欠けているため、集計できた分です。" if counts else "利用記録を集計できませんでした。"


def totals(client, store, end, timezone, *, scheduled=False):
    """管理先には数値と既知のモデル名だけを返す。研究名・リンク・改善の本文は組み立てない。"""
    start = end - _WEEK
    # 最後に話した人が利用を終えても、招待者の有効な研究は引き続き集計する。
    targets = {}
    for sources in (store.weekly_sources(), threadstate.review_targets(include_experiments_for=config.ALLOWED_USER_IDS)):
        for channel, state in sources.items():
            if state.get("owner") in config.ALLOWED_USER_IDS:
                targets.setdefault(channel, set()).add(state["scope"])
    channels = {}
    count = succeeded = 0
    partial = False
    for channel, scopes in targets.items():
        try:
            profile = profiles.current(client, channel)
        except SlackApiError as exc:
            if exc.response.get("error") not in ("channel_not_found", "not_in_channel"):
                raise
            partial = True
            continue
        if not profile or not profile.research or (scope := controls.scope(profile)) not in scopes:
            if channel != config.ADMIN_CHANNEL_ID:
                partial = True
            continue
        channels[channel] = scope
        for _, item in _experiments(channel, scope, start, end):
            count += 1
            succeeded += item["code"] == 0
    changes = controls.improvements().applied_count(channels, start, end)
    models, note = _models(channels.keys(), start, end, count or changes)
    nightly = nightly_changes.weekly(channels, start, end)
    if scheduled and not (count or models or changes or note or nightly):
        return None
    dates = [datetime.fromtimestamp(t, ZoneInfo(timezone)).strftime("%m/%d %H:%M") for t in (start, end)]
    lines = ["*Research Agent 利用レポート*", " 〜 ".join(dates), "",
             f"終了した実験　{count}件（成功 {succeeded}件、失敗 {count - succeeded}件）",
             f"反映した改善　{changes}件", "", "*モデル別の利用回数*"]
    if partial:
        lines.insert(2, "参照できた研究だけを集計しました。")
    if note or not models:
        lines.append(note or "0回")
    lines.extend(f"・{model_label(model)}　{n}回" for model, n in models)
    lines.extend(nightly)
    return "\n".join(lines)


def on_demand(store, owner, channel, scope):
    """研究の招待者が、次回の配信や実行履歴を動かさずに詳細を読む。"""
    if (owner not in config.ALLOWED_USER_IDS or channel == config.ADMIN_CHANNEL_ID
            or store.weekly_owner(channel, scope) != owner):
        raise ValueError("この研究の週報を確認できません。")
    end = time.time()
    start = end - _WEEK
    zone = ZoneInfo(config.SCHEDULE_TIMEZONE)
    experiments = [dict(thread_key=key, 実験名=item["title"], 成功=item["code"] == 0, リンク=item.get("permalink"))
                   for key, item in _experiments(channel, scope, start, end)]
    count = len(experiments)
    succeeded = sum(item["成功"] for item in experiments)
    changes = controls.improvements().applied_since(channel, start, end)
    models, note = _models(channel, start, end, count or changes)
    data = {
        "期間": [datetime.fromtimestamp(t, zone).isoformat(timespec="minutes") for t in (start, end)],
        "終了した実験": dict(合計=count, 成功=succeeded, 失敗=count - succeeded),
        "実験": experiments,
        "使用したモデル": [dict(モデル=model_name(model), 回数=n) for model, n in models],
        "今週反映した改善": changes,
    }
    if note:
        data["利用記録"] = note
    summary = render("weekly_data", data=json.dumps(data, ensure_ascii=False))
    return "\n\n".join((render("weekly_now", task=render("weekly_task")), render("weekly_format").strip(), summary))
