"""通常の返信を実行から切り離し、Slack が受け取ったところから配信を続ける。"""

import hashlib
import json
import logging

from . import controls, memory, notion, profiles, research_review, slack_delivery, threadstate, workspace

log = logging.getLogger(__name__)


def members(allowed):
    return hashlib.sha256(json.dumps(sorted(allowed)).encode()).hexdigest()


def destination(client, channel, owner, linked, target, *, refs=None):
    if refs:
        # メモリーの参照先と版を確かめる際に、同じチャンネルの Notion 利用可否も照合する。
        memory.check(client, owner, channel, target, refs,
                     require=lambda profile: not linked or notion.supported(profile, channel))
        return not linked or notion.connection(owner) == linked
    if linked:
        profile = notion.checked_channel(client, owner, channel)
        if notion.connection(owner) != linked:
            return False
    else:
        profile = profiles.current(client, channel)
    return profile is not None and controls.scope(profile) == target


def remember(key, ts, reply):
    """通常の返信と操作の提案で、会話の引き継ぎと棚卸しの対象をそろえる。"""
    owner, latest = reply["owner"], reply.get("latest", ts)
    current = threadstate.remember(key, reply["scope"], reply["provider"], owner, reply["request"], reply["summary"],
                                   reply["files"], review=reply["review"], attachments_through=reply["through"],
                                   ts=latest, after=reply.get("after"))
    if current and reply["research"]:
        channel, thread = key.split(":", 1)
        research_review.track(channel, owner, reply["target"], thread, request_ts=latest)


def _save(key, ts, reply):
    # 配信待ちへの切替を一度の書き込みで確定する。再起動時に同じ依頼を実行させない。
    with threadstate.edit(key) as state:
        state.get("turns", {}).pop(ts, None)
        state.setdefault("replies", {})[ts] = reply


def _same_audience(reply, allowed):
    return reply["owner"] in allowed and members(allowed) == reply["members"]


def can_share(client, channel, reply, allowed):
    return _same_audience(reply, allowed) and destination(
        client, channel, reply["owner"], reply["linked"], reply["target"], refs=reply.get("memory"))


def deliver(client, key, ts, reply, allowed, *, retry=False):
    """呼び出し元がスレッドをロックする。実行やカードの作成は再試行しない。"""
    status = send_body(client, key, ts, reply, allowed, retry=retry)
    return finish(client, key, ts, reply, allowed, status)


def send_body(client, key, ts, reply, allowed, *, retry=False):
    """本文だけを配信待ちに記録し、送達を確認する。カードの送信中も記録を残す。"""
    channel, thread = key.split(":", 1)
    client = slack_delivery.without_retries(client)
    owner, refs = reply["owner"], reply.get("memory")

    def save():
        _save(key, ts, reply)

    if not retry:
        save()
    try:
        # 本文送信後に中断した場合も、会話や添付を引き継ぐ前に宛先を照合する。
        if reply.get("body_sent"):
            return "sent" if can_share(client, channel, reply, allowed) else "access_changed"
        while True:
            # 送信済みの個人設定は、設定の削除後も投稿 ID を照合して棚卸しから除く。
            # 受領待ちの間は履歴を読むだけ。次の本文や添付の送信前には再び権限を確認する。
            confirming = (reply.get("receipt") and memory.personal_request(refs)
                          and memory.enabled() and refs.get("team") == memory.workspace_id())
            if not confirming and not can_share(client, channel, reply, allowed):
                raise PermissionError("返信先の利用条件が変わりました。")
            if slack_delivery.send_chunk(client, channel, thread, reply, save):
                reply["body_sent"] = True
                save()
                return "sent"
    except Exception as exc:
        if slack_delivery.temporary(exc):
            slack_delivery.defer(reply, exc)
            save()
            log.warning("reply deferred reply_id=%s (%s)", reply["reply_id"], type(exc).__name__)
            return "deferred"
        if refs and isinstance(exc, PermissionError) and owner in allowed:
            try:
                client.chat_postEphemeral(channel=channel, user=owner,
                                          text="参照したメモリーが変わったため、前の内容を使った返信を止めました。")
            except Exception:
                log.warning("memory change notice unavailable")
        log.warning("reply stopped reply_id=%s (%s)", reply["reply_id"], type(exc).__name__)
        return "access_changed" if isinstance(exc, (PermissionError, notion.NotionError)) else "unconfirmed"


def finish(client, key, ts, reply, allowed, status):
    """確認した本文とカードを一つの会話として残す。配信待ちにはカードの表示内容だけを足す。"""
    cards = reply.get("card_summary", "")
    if status == "deferred":
        if cards:
            _save(key, ts, reply)
        return False

    channel, thread = key.split(":", 1)
    outbox = workspace.outbox_dir(reply["scope"][0], f"reply-{channel}-{ts}")
    if not _same_audience(reply, allowed):
        status = "access_changed"
    if not reply["error"] and not memory.consulted(reply.get("memory")) and status != "access_changed":
        summary = reply["summary"] if status == "sent" else ""
        if summary or cards:
            remember(key, ts, {**reply, "summary": "\n".join(filter(None, (summary, cards)))})

    # 添付を始める前に配信待ちを閉じる。送信途中で止まったファイルは自動で再送しない。
    with threadstate.edit(key) as state:
        del state["replies"][ts]
        if not state["replies"]:
            del state["replies"]
        # 古い返信が遅れて届いても、再起動後に後続の依頼を再実行しない。
        threadstate.record_delivery(state, ts, reply["reply_id"], status)
    if status != "sent" or reply["error"]:
        workspace.hold(outbox)
        return status == "sent"
    slack_delivery.upload_outbox(client, channel, thread, outbox,
                                 can_share=lambda: can_share(client, channel, reply, allowed))
    return True
