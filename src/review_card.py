"""夜間の確認事項を、次に研究者が話しかけたとき本人にだけ見せる。"""

import logging

from . import config, controls, profiles, research_memory, slack_delivery, threadstate
from .slack_blocks import actions, plain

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


def show(client, channel, thread, owner, target):
    key = "_research_review:" + channel
    item = threadstate.get(key).get("pending")
    if not item or item.get("shown") or item["owner"] != owner or item["scope"] != target:
        return
    try:
        if not _current(profiles.current(client, channel), item):
            return
        lines = [item["question"]] if item.get("question") else []
        choices = []
        action = item.get("action", "add")
        if item.get("lesson") or action == "delete":
            label = {"add": "追加", "edit": "変更", "delete": "削除"}[action]
            if action == "add":
                lines.append(f"この研究に追加する教訓　{item['lesson']}")
            else:
                lines.extend([f"この研究の教訓を{label}する案", f"変更前　{item['before']}",
                              f"変更後　{item['lesson'] or '（削除）'}"])
            lines.append(f"理由　{item['reason']}")
            choices.append(("keep", label + "する"))
            if (_shareable(item) and config.ADMIN_USER_IDS and config.ADMIN_CHANNEL_ID
                    and config.ADMIN_CHANNEL_ID == item["admin"]
                    and controls.improvements().proposal_source(client, channel)):
                choices.append(("share", "管理者に提案"))
                lines.append("提案すると、教訓と理由、提案元のチャンネル ID が管理チャンネルに届きます。")
            choices.append(("skip", "見送る"))
        text = "\n".join(lines)
        blocks = [plain(text)]
        shown = None
        if choices:
            blocks.append(actions("research_review", item["token"], choices))
            shown = dict(item, shown=thread, choices=[name for name, _ in choices])
        if not _replace(key, item, shown):
            return
        try:
            slack_delivery.without_retries(client).chat_postEphemeral(
                channel=channel, thread_ts=thread, user=owner, text=text, blocks=blocks)
        except Exception as exc:
            # 一時カードは配信履歴を照合できない。未送信と分かるときだけ次の会話で再試行する。
            if slack_delivery.not_sent(exc):
                _replace(key, shown, item)
            raise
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
            reply(delete_original=True)
        except Exception:
            log.warning("確認済みの一時カードを閉じられませんでした。")
    if notice:
        client.chat_postEphemeral(channel=channel, thread_ts=item["shown"], user=owner, text=notice)
