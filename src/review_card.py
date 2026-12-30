"""夜間の確認事項を、次に研究者が話しかけたとき本人にだけ見せる。"""

import logging
from decimal import Decimal

from . import config, controls, profiles, research_memory, sessions, slack_delivery, threadstate
from .slack_blocks import actions, labeled, plain, proposal_blocks

log = logging.getLogger(__name__)


def _current(profile, item):
    if (not profile or profile.name != "research" or not profile.guard or profile.external
            or controls.scope(profile) != item["scope"] or item["owner"] not in config.ALLOWED_USER_IDS):
        return False
    try:
        return research_memory.fingerprint(research_memory.documents(profile.work_dir)) == item["fingerprint"]
    except ValueError:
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
    # 変更種別の導入前に発行済みの追加案は従来の選択肢を保つ。
    return item.get("action", "add") == "add" and item.get("shareable", "action" not in item) is True


def _card(item, can_share):
    """操作する決まりとボタンをひとまとまりにし、研究方針の相談をその下に分ける。"""
    blocks, choices = [], []
    action = item.get("action", "add")
    if item.get("lesson") or action == "delete":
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
    question = state.get("review_questions", {}).get(owner)
    if question and (target is None or question["scope"] == target) and Decimal(ts) > Decimal(question["ts"]):
        return question


def show(client, channel, thread, owner, target):
    key = "_research_review:" + channel
    item = threadstate.get(key).get("pending")
    if not item or item.get("shown") or item["owner"] != owner or item["scope"] != target:
        return
    try:
        if not _current(profiles.current(client, channel), item):
            return
        can_share = (item.get("lesson") and _shareable(item) and config.ADMIN_USER_IDS
                     and config.ADMIN_CHANNEL_ID and config.ADMIN_CHANNEL_ID == item["admin"]
                     and controls.improvements().proposal_source(client, channel))
        card, choices = _card(item, can_share)
        shown = dict(item, shown=thread, choices=choices) if choices else None
        if not _replace(key, item, shown):
            return
        try:
            response = slack_delivery.without_retries(client).chat_postEphemeral(
                channel=channel, thread_ts=thread, user=owner, **card)
        except Exception as exc:
            # 一時カードは配信履歴を照合できない。未送信と分かるときだけ次の会話で再試行する。
            if slack_delivery.not_sent(exc):
                _replace(key, shown, item)
            raise
        # 一時メッセージはスレッドの履歴から読み直せない。教訓のボタンとは別に質問を残す。
        if item.get("question") and response.get("ok") is True:
            ts = response["message_ts"]
            if not isinstance(ts, str) or not Decimal(ts).is_finite():
                raise ValueError("質問の表示時刻を確認できませんでした。")
            with threadstate.edit(sessions.thread_key(channel, thread)) as state:
                state.setdefault("review_questions", {})[owner] = {
                    "scope": target, "ts": ts, "question": item["question"],
                }
    except Exception as exc:
        log.warning("夜間の確認案を表示できませんでした (%s)", type(exc).__name__)


def respond(client, body, reply=None):
    owner, channel = body["user"]["id"], body["channel"]["id"]
    action = body["actions"][0]
    choice = action["action_id"].removeprefix("research_review_")
    key = "_research_review:" + channel
    item = threadstate.get(key).get("pending")
    if (not item or not item.get("shown") or item["owner"] != owner or owner not in config.ALLOWED_USER_IDS
            or action.get("value") != item["token"] or choice not in item["choices"]
            or choice == "share" and not _shareable(item)):
        return
    try:
        profile = profiles.current(client, channel)
    except Exception as exc:
        log.warning("教訓の反映先を確認できませんでした (%s)", type(exc).__name__)
        if reply:
            reply(text="研究フォルダを確認できませんでした。もう一度ボタンを押してください。",
                  response_type="ephemeral", replace_original=False)
        return
    if not _current(profile, item):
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
                    or not _current(profiles.from_info(info), item)):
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
            # ボタンで決めるのは教訓だけ。研究の方針についての質問は本人の手元に残す。
            if question := item.get("question"):
                reply(text=question, blocks=[plain(question)], replace_original=True, response_type="ephemeral")
            else:
                reply(delete_original=True)
        except Exception:
            log.warning("確認済みの一時カードを閉じられませんでした。")
    if notice:
        client.chat_postEphemeral(channel=channel, thread_ts=item["shown"], user=owner, text=notice)
