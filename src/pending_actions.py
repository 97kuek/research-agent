"""依頼者がこのチャンネルで回答できる確認待ちを、元の投稿に案内する。"""

import logging
import time
from datetime import datetime
from itertools import batched
from zoneinfo import ZoneInfo

from slack_sdk.errors import SlackApiError

from . import approvals, config, controls, experiments, feedback, memory_ui, model_updates
from . import profiles, review_card, slack_delivery, slack_reader, threadstate
from .slack_blocks import plain

log = logging.getLogger(__name__)


def _cards(states, owner, channel, target, scope_for, experiments_enabled):
    now = time.time()
    schedules = None
    for key, state in states.items():
        for kind in ("experiment", "notion", "schedule"):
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
                if task := values.get("task"):
                    label += "　" + task.splitlines()[0][:70]
            else:
                experiment = kind == "experiment"
                if experiment and not experiments_enabled:
                    continue
                until = values["at"] + (experiments.CARD_TTL if experiment else controls.NOTION_CARD_TTL)
                if until < now:
                    continue
                label = "実験の開始　" + values["title"] if experiment else "Notion のページ更新"
                deadline = datetime.fromtimestamp(until, ZoneInfo(config.SCHEDULE_TIMEZONE))
                label += f"（{deadline:%H:%M %Z} まで）"
            yield card["ts"], label

        if messages := state.get("approval_messages"):
            scope = scope_for(state.get("model"))
            ids = {i["id"] for i in approvals.pending(key) if i["owner"] == owner and i.get("scope") == scope}
            for message in messages:
                if message.get("owner") == owner and message["ids"] and ids.issuperset(message["ids"]):
                    yield message["ts"][-1], "コマンドの実行"


def _admin_cards(client, states, owner, channel):
    for ts, state in controls.improvements().pending_cards(channel, owner):
        if slack_reader.card_exists(client, channel, ts) is not False:
            yield ts, "Bot の修正案" if state == "proposed" else "返信や研究手順の改善"
    models = threadstate.get(model_updates.KEY)
    for group, label in (("cards", "既定モデルの変更"), ("effort_cards", "エフォートの変更")):
        for card in models.get(group, {}).values():
            if (card["details"]["admin"] == channel and card["status"] == "pending"
                    and card.get("token") and not card.get("refresh")):
                yield card["ts"], label
    draft = feedback.pending()
    if draft and draft.get("approved_by") in (None, owner):
        card = states.get(draft["thread"], {}).get("feedback_card") or {}
        if (card.get("token") and not card.get("editing") and "result" not in card
                and card["branch"] == draft["branch"]):
            yield card["ts"], "Bot の修正内容の確認"


def _link(client, channel, ts):
    try:
        result = client.chat_getPermalink(channel=channel, message_ts=ts)
        url = result["permalink"]
        if result.get("channel", channel) == channel and isinstance(url, str) and url.startswith("https://"):
            return {"type": "section", "text": {"type": "mrkdwn", "text": f"<{url}|元の投稿を開く>"}}
    except Exception as exc:
        if isinstance(exc, SlackApiError) and exc.response.get("error") in ("message_not_found", "thread_not_found"):
            return None
        log.warning("pending action link unavailable (%s)", type(exc).__name__)
    return plain("元の投稿へのリンクを取得できませんでした。")


def show(client, channel, thread, owner, target, *, scope_for, experiments_enabled):
    """一覧は本人だけに届け、操作時の照合と承認は元のボタンに任せる。"""
    def post(text, *blocks):
        slack_delivery.without_retries(client).chat_postEphemeral(
            channel=channel, thread_ts=thread, user=owner, text=text, blocks=[plain(text), *blocks])

    try:
        states = threadstate.channel_threads(channel)
        cards = dict(_cards(states, owner, channel, target, scope_for, experiments_enabled))
        review = threadstate.get("_research_review:" + channel).get("pending") or {}
        if (review.get("owner") == owner and review.get("scope") == target and review.get("shown")
                and review_card._current(profiles.current(client, channel), review)):
            cards[review["shown"]] = "研究の決まりの見直し（元のスレッドで確認）"
        shared = 0
        if channel == config.ADMIN_CHANNEL_ID and owner in config.ADMIN_USER_IDS:
            cards.update(_admin_cards(client, states, owner, channel))
            shared = memory_ui.pending_count(client, owner, channel)
        visible = [(label, link) for ts, label in cards.items() if (link := _link(client, channel, ts))]
    except Exception as exc:
        log.warning("pending actions unavailable (%s)", type(exc).__name__)
        return post("判断待ちの一覧を確認できませんでした。少し待って、もう一度お尋ねください。")

    if not visible and not shared:
        return post("このチャンネルで、今あなたの判断を待っているものはありません。")
    title = f"このチャンネルであなたの判断待ち　{len(visible) + shared}件"
    if shared:
        title += f"\nメモリーの共有が{shared}件あります。「承認待ちの共有案を見せて」で確認できます。"
    if not visible:
        return post(title)
    for page in batched(visible, 20):
        blocks = []
        for label, link in page:
            blocks.extend((plain(label), link))
        post(title, *blocks)
        title = "判断待ちの続き"
