"""管理者が確認する差分と、依頼者が承認するコマンドの表示・更新。"""

import logging
import re
import secrets
from collections import defaultdict

from . import approvals, config, feedback, sessions, slack_reader, threadstate
from .config import APPROVE_ACTION, DIFF_MAX_LEN, REJECT_ACTION
from .slack_blocks import actions, labeled, plain, publish_card, same_card
from .slack_delivery import not_sent, post_chunks, post_reply, without_retries

log = logging.getLogger(__name__)


def post_proposal(client, channel, thread_ts, is_error, *, refresh=False):
    """差分と操作を同じ投稿に置く。管理者が確認できた版だけを保存できるようにする。"""
    key = sessions.thread_key(channel, thread_ts)
    pending = feedback.pending()
    if not pending or pending["thread"] != key or pending.get("commit"):
        return
    if channel != config.ADMIN_CHANNEL_ID or not slack_reader.internal_channel(client, channel):
        return
    card = threadstate.get(key).get("feedback_card") or {}
    if card.get("branch") != pending["branch"]:
        card = {}

    interrupted = card.pop("editing", False)
    if refresh:
        is_error = interrupted or card.get("incomplete", False)

    def metadata(receipt):
        return {"event_type": "research_agent_feedback", "event_payload": {"receipt": receipt}}

    if card.get("receipt"):
        # 前回の送信直後に履歴が追い付かなかった場合、同じ投稿を更新する。
        try:
            previous = slack_reader.report_message(client, channel, thread_ts, metadata(card["receipt"]))
        except Exception:
            post_reply(client, channel, thread_ts, "前回の投稿を確認できません。時間をおいて「差分を再表示」と返信してください。")
            return
        if previous:
            card["ts"] = previous["ts"]
        elif not refresh and not card.get("ts"):
            post_reply(client, channel, thread_ts, "差分の投稿を確認できません。「差分を再表示」と返信してください。")
            return
        del card["receipt"]

    def publish(text, *, diff="", review=None, retry=False):
        token = secrets.token_hex(16)
        choices = []
        if review:
            choices.append(("approve", "PR を作成" if pending["remote"] else "ブランチに保存"))
        elif retry:
            choices.append(("retry", "差分を再表示"))
        choices.append(("reject", "修正案を破棄"))
        blocks = [plain(diff)] if diff and len(diff) <= DIFF_MAX_LEN else []
        blocks.extend([plain(text), actions("feedback", token, choices)])
        # 送信前の記録には承認用の token を持たせない。履歴で差分とボタンを確認してから有効にする。
        card["receipt"] = token
        threadstate.update(key, feedback_card=dict(ts=card.get("ts"), branch=pending["branch"],
                                                   incomplete=is_error, receipt=token))
        try:
            ts = publish_card(client, channel, thread_ts, card.get("ts"), text=text, blocks=blocks,
                              metadata=metadata(token))
        except Exception as exc:
            if not_sent(exc):
                del card["receipt"]
                raise
            message = slack_reader.report_message(client, channel, thread_ts, metadata(token))
            if not message or not same_card(message, text=text, blocks=blocks):
                raise
            ts = message["ts"]
        if review:
            feedback.mark_shown(diff)
        threadstate.update(key, feedback_card=dict(ts=ts, token=token, branch=pending["branch"],
                                                   digest=review["digest"] if review else None,
                                                   incomplete=is_error, retry=retry))

    # Slack の応答が途切れても、以前の投稿から変更後の案を破棄・保存させない。
    if card.get("token") or is_error or interrupted:
        threadstate.update(key, feedback_card=dict(ts=card.get("ts"), branch=pending["branch"], incomplete=is_error))
    try:
        diff, broken = feedback.proposal()
        if is_error or broken or not diff:
            problem = "編集が途中で止まりました。" if is_error else "保存する変更はありません。"
            if broken:
                problem = labeled("構文エラー", "、".join(broken)[:1000])
            publish(problem + "\n\n修正する内容をこのスレッドに返信できます。", diff=diff)
            return
        review = feedback.pending()["review"]
        if not refresh and review["shown"] and card.get("digest") == review["digest"]:
            threadstate.update(key, feedback_card=card)
            return
        destination = pending["destination"] if pending["remote"] else "ローカルの修正用リポジトリ"
        lines = [labeled("保存先", destination), labeled("ブランチ", pending["branch"])]
        if len(diff) > DIFF_MAX_LEN:
            filename = f"changes-{review['digest'][:8]}.patch"
            uploaded = without_retries(client).files_upload_v2(
                channel=channel, thread_ts=thread_ts, content=diff, filename=filename, title=filename)
            if not uploaded.get("ok") or not uploaded.get("files"):
                raise RuntimeError("差分を添付できませんでした。")
            lines.insert(0, labeled("差分の全文", filename))
        publish("\n\n".join(lines), diff=diff, review=review)
    except Exception as exc:
        if card.get("receipt"):
            log.warning("feedback card unconfirmed (%s)", type(exc).__name__)
            post_reply(client, channel, thread_ts, "差分の投稿を確認できません。「差分を再表示」と返信してください。")
            return
        unsupported = isinstance(exc, feedback.UnsupportedChange)
        if not unsupported:
            log.exception("failed to post proposal")
        try:
            problem = str(exc) if unsupported else "差分の検査か表示に失敗しました。"
            publish(problem + "\n\n修正する内容をこのスレッドに返信できます。", retry=not (is_error or unsupported))
        except Exception:
            log.exception("failed to post recovery controls")
            post_reply(client, channel, thread_ts, "修正案を表示できませんでした。「差分を再表示」と返信してください。")


def show_saved_feedback(client, key, pending):
    """提出済みの可能性があるため、再試行と受付の終了を明示的に選んでもらう。"""
    channel, thread_ts = key.split(":", 1)
    previous = threadstate.get(key).get("feedback_card") or {}
    token = secrets.token_hex(16)
    text = (f"PR の作成を確認できません。\n\n保存済みのブランチ\n{pending['branch']}\n\n"
            "承認した管理者が次の操作を選べます。依頼を閉じてもブランチと作成済みの PR は残ります。")
    choices = (("approve", "PR 作成を再試行"), ("close", "ブランチを残して依頼を閉じる"))
    try:
        ts = publish_card(client, channel, thread_ts, previous.get("ts"), text=text,
                          blocks=[plain(text), actions("feedback", token, choices)])
    except Exception:
        post_reply(client, channel, thread_ts, "保存済みの依頼を表示できません。「差分を再表示」と返信してください。")
        return
    threadstate.update(key, feedback_card=dict(ts=ts, token=token, branch=pending["branch"],
                                               digest=pending["review"]["digest"], commit=pending["commit"]))


def show_feedback_result(client, key, card):
    channel, thread_ts = key.split(":", 1)
    try:
        publish_card(client, channel, thread_ts, card["ts"], **card["result"])
    except Exception:
        post_reply(client, channel, thread_ts, "処理は完了しました。同じボタンで結果の表示だけを再試行できます。")
    else:
        threadstate.update(key, feedback_card=None)


def finish_feedback(client, key, card, action, user):
    channel, thread_ts = key.split(":", 1)
    blocks = []
    try:
        if action == "feedback_approve":
            saved = feedback.approve(owner=user)
            if saved.get("url"):
                status = {"open": "確認待ち", "merged": "マージ済み", "closed": "未マージで終了"}
                text = f"<{saved['url']}|PR #{saved['number']}> {status[saved['status']]}"
            else:
                text = labeled("ローカルに保存済み", f"`{saved['branch']}`")
            if (diff := saved.get("diff")) and len(diff) <= DIFF_MAX_LEN:
                blocks = [plain(diff), {"type": "section", "text": {"type": "mrkdwn", "text": text}}]
        elif action == "feedback_close":
            feedback.close_saved(card["commit"], user)
            text = f"依頼を閉じました。保存済みのブランチと作成済みの PR は残ります。\n\nブランチ\n{card['branch']}"
        else:
            feedback.discard(reviewed=bool(card["digest"]))
            text = "修正案を破棄しました。"
    except Exception:
        log.exception("failed to finish feedback")
        pending = feedback.pending() or {}
        if pending.get("branch") == card["branch"] and pending.get("commit") and pending["remote"]:
            return show_saved_feedback(client, key, pending)
        post_reply(client, channel, thread_ts, "処理の完了を確認できません。保存先を確認し、変更があれば「差分を再表示」と返信してください。")
        return
    card.update(owner=user, result=dict(text=text, blocks=blocks))
    threadstate.update(key, feedback_card=card)
    show_feedback_result(client, key, card)


def approval_buttons(ids):
    """承認の依頼に付けるボタン。押したメッセージの分だけに答えられるよう、value に承認 ID を入れる。

    スマホで触っただけでコマンドが走らないよう、承認には確認を挟む。却下は何も実行しないので挟まない。
    """
    value = ",".join(ids)
    target = f"全{len(ids)}件" if len(ids) > 1 else "この操作"
    confirm = {
        "title": {"type": "plain_text", "text": "実行の確認"},
        "text": {"type": "plain_text", "text": f"{target}を実行しますか？"},
        "confirm": {"type": "plain_text", "text": "実行する"},
        "deny": {"type": "plain_text", "text": "戻る"},
    }
    return [{
        "type": "actions",
        "elements": [
            {"type": "button", "action_id": APPROVE_ACTION, "text": {"type": "plain_text", "text": target + "を承認"},
             "style": "primary", "value": value, "confirm": confirm},
            {"type": "button", "action_id": REJECT_ACTION, "text": {"type": "plain_text", "text": target + "を却下"},
             "value": value},
        ],
    }]


def post_approval_requests(client, channel, thread_ts, key, *, can_share=None):
    """取り下げた操作のカードを消し、残りのコマンド全文を依頼者ごとに掲示する。"""
    # Slack への投稿が全部成功したときだけ、メッセージとその承認 ID を一緒に記録する。
    pending = {item["id"]: item for item in approvals.pending(key)}
    requests = threadstate.get(key).get("approval_messages", [])
    withdrawn = {i for request in requests for i in request["ids"] if i not in pending}
    shown = {i for request in requests if not withdrawn.intersection(request["ids"]) for i in request["ids"]}
    if withdrawn:
        clear_approval_messages(client, channel, key, withdrawn)
    # 送信を再試行するときも、別の人の操作を同じボタンにまとめない。
    groups = defaultdict(list)
    for i, item in pending.items():
        if i not in shown and item["owner"] in config.ALLOWED_USER_IDS:
            groups[item["owner"]].append(item)
    if groups and can_share is not None and not can_share():
        return
    for owner, items in groups.items():
        lines = [
            f"🔐 承認待ち\n{re.sub(r'（[^）]*）', '', item['reason'].split('。')[0])}\n```\n{item['command']}\n```"
            for item in items
        ]
        ids = [item["id"] for item in items]
        posted = post_chunks(client, channel, thread_ts, "\n".join(lines), approval_buttons(ids))
        card = {"ts": posted, "ids": ids, "owner": owner}
        with threadstate.edit(key) as state:
            state.setdefault("approval_messages", []).append(card)


def clear_approval_messages(client, channel, key, ids):
    """回答済み・取り下げ済みのカードを先に無効にしてから Slack で消す。"""
    with threadstate.edit(key) as state:
        requests = state.get("approval_messages", [])
        answered = [request for request in requests if set(request["ids"]).intersection(ids)]
        state["approval_messages"] = [request for request in requests if request not in answered]
    for request in answered:
        for ts in request["ts"]:
            try:
                client.chat_delete(channel=channel, ts=ts)
            except Exception as e:
                log.warning("could not delete the approval request %s: %s", ts, e)
