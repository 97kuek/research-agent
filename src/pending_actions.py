"""依頼者がこのチャンネルで回答できる確認待ちを、元の投稿に案内する。"""

import json
import logging
import re
import time
from datetime import datetime
from itertools import islice
from zoneinfo import ZoneInfo

from slack_sdk.errors import SlackApiError

from . import approvals, config, controls, feedback, memory_ui, model_updates
from . import review_card, slack_reader, threadstate

log = logging.getLogger(__name__)


def _cards(states, owner, channel, target, scope_for, experiments_enabled, *, replacing=()):
    now = time.time()
    schedules = None
    pending = None
    for key, state in states.items():
        for kind in ("experiment", "notion", "schedule"):
            if (key, kind) in replacing:
                continue
            card = state.get(f"{kind}_cards", {}).get(owner, {})
            values = card.get("values", {})
            if (not card.get("token") or not card.get("ts") or "result" in card
                    or values.get("scope") != target or values.get("owner", owner) != owner
                    or values.get("channel", channel) != channel):
                continue
            if kind == "schedule":
                if job_id := values.get("job_id"):
                    if schedules is None:
                        schedules = {r["id"]: r["revision"] for r in controls.store().list(owner, channel)
                                     if r["scope"] == target}
                    if job_id not in schedules or schedules[job_id] != values["revision"]:
                        continue
                if "restore_weekly" in values and values["restore_weekly"] != controls.store().deleted_weekly(
                        owner, channel, target):
                    continue
                label = "定期実行の" + controls._ACTIONS[card["action"]]
            else:
                experiment = kind == "experiment"
                if experiment and not experiments_enabled:
                    continue
                until = values["at"] + controls.CARD_TTL
                if until < now:
                    continue
                label = "実験の開始" if experiment else "Notion のページ更新"
                deadline = datetime.fromtimestamp(until, ZoneInfo(config.SCHEDULE_TIMEZONE))
                label += f"（{deadline:%m/%d %H:%M %Z} まで）"
            yield card["ts"], label

        if messages := state.get("approval_messages"):
            if pending is None:
                pending = approvals.pending_ids(states, owner)
            scope = scope_for(state.get("model"))
            ids = {i for i, target_scope in pending.get(key, {}).items() if target_scope == scope}
            for message in messages:
                if message.get("owner") == owner and message["ids"] and ids.issuperset(message["ids"]):
                    yield message["ts"][-1], "コマンドの実行"


def _admin_cards(states, owner, channel):
    models = threadstate.get(model_updates.KEY)
    for group, label in (("cards", "既定モデルの変更"), ("effort_cards", "エフォートの変更")):
        for card in models.get(group, {}).values():
            if (card["details"]["admin"] == channel and card["status"] == "pending"
                    and card.get("token") and not card.get("refresh")):
                yield card["ts"], label
    if draft := feedback.pending():
        card = states.get(draft["thread"], {}).get("feedback_card") or {}
        if (card.get("token") and not card.get("editing") and "result" not in card
                and feedback.matches_card(draft, draft["thread"], card, owner)):
            yield card["ts"], "Bot の修正内容の確認"


def _link(client, channel, ts):
    url = slack_reader.permalink(client, channel, ts)
    # 指定した投稿のリンクと、返信先を開くための情報だけを渡す。
    post = re.escape(ts.replace(".", ""))
    base, _, query = url.partition("?")
    if len(url) > 2048 or not re.fullmatch(
            rf"https://[a-zA-Z0-9-]+\.slack(?:-gov)?\.com/archives/{re.escape(channel)}/p{post}/?", base):
        raise ValueError("判断待ちの元の投稿を確認できません。")
    return url if re.fullmatch(rf"thread_ts=[0-9]+\.[0-9]+(?:&cid={re.escape(channel)})?", query) else base


def read(client, channel, owner, target, profile, *, scope_for, replacing=(), offset=0):
    """閲覧と承認を分け、依頼文や承認用トークンを含めずに現在の状況だけを返す。"""
    states = threadstate.channel_threads(channel)
    cards = dict(_cards(states, owner, channel, target, scope_for, profile.research and profile.experiments,
                        replacing=replacing))
    review = threadstate.get("_research_review:" + channel).get("pending") or {}
    if (review.get("owner") == owner and review.get("scope") == target and review.get("shown")
            and review_card._current(profile, review)):
        cards[review.get("card_ts") or review["shown"]] = "研究の決まりの見直し（元のスレッドで確認）"

    result = {"items": [], "incomplete": bool(replacing)}
    improvements = {}
    if channel == config.ADMIN_CHANNEL_ID and owner in config.ADMIN_USER_IDS:
        cards.update(_admin_cards(states, owner, channel))
        improvements = dict(controls.improvements().pending_cards(channel, owner))
        for ts, state in improvements.items():
            cards[ts] = "Bot の修正案" if state == "proposed" else "返信や研究手順の改善"
        if not offset:
            result["pending_memory_shares"] = memory_ui.pending_count(client, owner, channel)

    # ページごとに Slack への問い合わせと返却量を抑える。削除済みと照合失敗は区別する。
    end = offset + 12
    for ts, label in islice(cards.items(), offset, end):
        try:
            if ts in improvements and slack_reader.card_exists(client, channel, ts) is False:
                continue
            url = _link(client, channel, ts)
        except Exception as exc:
            if isinstance(exc, SlackApiError) and exc.response.get("error") in ("message_not_found", "thread_not_found"):
                continue
            log.warning("pending action link unavailable (%s)", type(exc).__name__)
            result["incomplete"] = True
            continue
        result["items"].append({"action": label, "url": url})
    if end < len(cards):
        result["next_offset"] = end
    return json.dumps(result, ensure_ascii=False)
