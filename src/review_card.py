"""夜間の相談は研究スレッドで共有し、教訓の変更は依頼者が決める。"""

import logging
from decimal import Decimal

from . import config, controls, memory, profiles, research_memory, sessions, slack_delivery, slack_reader, threadstate
from .slack_blocks import actions, labeled, plain, posted_ts, proposal_blocks

log = logging.getLogger(__name__)


def is_current(client, channel, profile, item):
    if (not profile or not profile.research
            or controls.scope(profile) != item["scope"] or item["owner"] not in config.ALLOWED_USER_IDS):
        return False
    try:
        if refs := item.get("memory"):
            memory.check(client, item["owner"], channel, item["scope"], refs)
        return research_memory.fingerprint(research_memory.documents(profile.work_dir)) == item["fingerprint"]
    except (ValueError, PermissionError):
        return False


def _replace(key, old, new):
    """Slack 通信中はロックを放し、並行する返信や次回の棚卸しを上書きしない。"""
    with threadstate.edit(key) as state:
        if state.get("pending") != old:
            return False
        if new:
            state["pending"] = new
        else:
            state.pop("pending", None)
        return True


def _shareable(item):
    # 参照した共有事項はこの研究の範囲で扱う。
    if item.get("memory"):
        return False
    # 変更種別の導入前に発行済みの追加案は従来の選択肢を保つ。
    return item.get("action", "add") == "add" and item.get("shareable", "action" not in item) is True


def _card(item, can_share):
    """操作する決まりとボタンをひとまとまりにし、研究方針の相談をその下に分ける。"""
    blocks, choices = [], []
    action = item.get("action", "add")
    # 手書きの教訓は変更前の行をそのまま表示する。個人情報などを含む行は提案から外す。
    if (item.get("lesson") or action == "delete") and not slack_reader.contains_private_text(item.get("before", "")):
        title, label = {
            "add": ("この研究の決まりに追加しますか？", "この研究に追加"),
            "edit": ("この研究の決まりを変更しますか？", item.get("subject", "この決まり") + "を変更"),
            "delete": ("この決まりを削除しますか？", "この決まりを削除"),
        }[action]
        blocks = proposal_blocks(title, item["lesson"], item["reason"], item.get("before"))
        choices.append(("keep", label))
        if can_share:
            choices.append(("share", "管理者に提案"))
            blocks.append(plain(labeled("管理者に提案する場合",
                                        "この研究には保存せず、案と理由、チャンネルIDを管理チャンネルに送ります。")))
        choices.append(("skip", "この案を見送る"))
        blocks.append(actions("research_review", item["token"], choices))
    if question := item.get("question"):
        if choices:
            blocks.append({"type": "divider"})
            question = labeled("研究方針の相談（スレッドで回答）", question)
        blocks.append(plain(question))
    text = "\n\n".join(b["text"]["text"] for b in blocks if "text" in b)
    return {"text": text, "blocks": blocks}, [name for name, _ in choices]


def question_for(state, owner, ts, target=None):
    """表示より先に投稿され、処理を待っていた発言には質問を添えない。"""
    # 旧版で本人にだけ送った質問は、引き続きその人に限って参照する。
    question = state.get("review_question") or state.get("review_questions", {}).get(owner)
    if question and (target is None or question["scope"] == target) and Decimal(ts) > Decimal(question["ts"]):
        return question


def retire(client, channel, item):
    """置き換えた教訓のボタンを閉じ、研究方針の相談は元のスレッドに残す。"""
    if ts := item.get("card_ts"):
        text = item.get("question") or "この案の受付は終了しました。"
        try:
            client.chat_update(channel=channel, ts=ts, text=text, blocks=[plain(text)])
        except Exception as exc:
            log.warning("以前の確認案を閉じられませんでした (%s)", type(exc).__name__)


def show(client, channel, thread, owner, target):
    key = "_research_review:" + channel
    item = threadstate.get(key).get("pending")
    if not item or item.get("shown") or item["owner"] != owner or item["scope"] != target:
        return
    try:
        if not is_current(client, channel, profiles.current(client, channel), item):
            return
        can_share = (item.get("lesson") and _shareable(item) and config.ADMIN_USER_IDS
                     and config.ADMIN_CHANNEL_ID and config.ADMIN_CHANNEL_ID == item["admin"]
                     and controls.improvements().proposal_source(client, channel))
        card, choices = _card(item, can_share)
        shown = dict(item, shown=thread, choices=choices, card_ts=None) if choices else None
        if not _replace(key, item, shown):
            return
        if not card["blocks"]:
            return
        try:
            response = slack_delivery.without_retries(client).chat_postMessage(
                channel=channel, thread_ts=thread, mrkdwn=False, unfurl_links=False, unfurl_media=False, **card)
        except Exception as exc:
            # Slack が受け取った可能性があれば、次の会話で同じ案を二重に投稿しない。
            if slack_delivery.not_sent(exc):
                _replace(key, shown, item)
            raise
        ts = posted_ts(response, channel)
        if not isinstance(ts, str) or not Decimal(ts).is_finite():
            raise ValueError("相談の投稿時刻を確認できませんでした。")
        if shown:
            posted = dict(shown, card_ts=ts)
            if not _replace(key, shown, posted):
                # 投稿中に次の棚卸しが完了した場合は、ここで古い案を閉じる。
                retire(client, channel, posted)
        if item.get("question"):
            with threadstate.edit(sessions.thread_key(channel, thread)) as state:
                state["review_question"] = dict(scope=target, ts=ts, question=item["question"], shared=True)
    except Exception as exc:
        log.warning("夜間の確認案を表示できませんでした (%s)", type(exc).__name__)


def respond(client, body, reply=None):
    owner, channel = body["user"]["id"], body["channel"]["id"]
    action = body["actions"][0]
    choice = action["action_id"].removeprefix("research_review_")
    key = "_research_review:" + channel
    item = threadstate.get(key).get("pending")
    if owner not in config.ALLOWED_USER_IDS:
        return
    if not item or action.get("value") != item["token"]:
        if reply:
            reply(text="この案の受付は終了しました。", replace_original=False)
        return
    if (not item.get("shown") or item["owner"] != owner or choice not in item["choices"]
            or choice == "share" and not _shareable(item)):
        return
    shared = "card_ts" in item
    message = body.get("message", {})
    if shared and (message.get("thread_ts") != item["shown"]
                   or item["card_ts"] and message.get("ts") != item["card_ts"]):
        return

    def announce(text):
        if shared:
            slack_delivery.without_retries(client).chat_postMessage(channel=channel, thread_ts=item["shown"], text=text)
        elif reply:
            reply(text=text, replace_original=False)

    try:
        profile = profiles.current(client, channel)
        current = is_current(client, channel, profile, item)
    except Exception as exc:
        log.warning("教訓の反映先を確認できませんでした (%s)", type(exc).__name__)
        announce("研究フォルダを確認できませんでした。もう一度ボタンを押してください。")
        return
    if not current:
        if reply:
            reply(text="研究資料か権限が変わったため、この案は反映していません。", replace_original=True)
        return
    if not _replace(key, item, None):
        return
    notice = ""
    retry = False
    if choice == "keep":
        try:
            research_memory.apply_lesson(profile.work_dir, item["fingerprint"], item.get("action", "add"),
                                         item.get("before", ""), item["lesson"])
        except (OSError, ValueError):
            retry, notice = True, "研究の記録を確認できず、教訓を保存できませんでした。"
    elif choice == "share":
        def check(info):
            if (config.ADMIN_CHANNEL_ID != item["admin"] or not config.ADMIN_USER_IDS
                    or not is_current(client, channel, profiles.from_info(info), item)):
                return "access_changed"

        status, message = controls.improvements().submit(
            client, channel=channel, thread=item["shown"], owner=owner,
            reason=item["reason"], instruction=item["lesson"], kind="instruction", before_submit=check)
        if status not in ("sent", "duplicate"):
            retry = status != "unconfirmed"
            notice = message or "共有先または研究の設定が変わったため、提案を保留しました。"
    if retry:
        _replace(key, None, item)
    elif reply:
        try:
            # 教訓を決めても、研究方針の相談は元の投稿と同じ範囲に残す。
            if question := item.get("question"):
                visibility = {"response_type": "in_channel"} if shared else {}
                reply(text=question, blocks=[plain(question)], replace_original=True, **visibility)
            else:
                reply(delete_original=True)
        except Exception:
            log.warning("確認済みのカードを閉じられませんでした。")
    if notice:
        announce(notice)
