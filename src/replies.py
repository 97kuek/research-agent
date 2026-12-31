"""通常の返信を実行から切り離し、Slack が受け取ったところから配信を続ける。"""

import hashlib
import json
import logging

from . import controls, memory, notion, profiles, research_review, slack_delivery, threadstate, workspace

log = logging.getLogger(__name__)


def members(allowed):
    return hashlib.sha256(json.dumps(sorted(allowed)).encode()).hexdigest()


def destination(client, channel, owner, linked, target, *, retry=False):
    if linked:
        profile = notion.checked_channel(client, owner, channel)
        if notion.connection(owner) != linked:
            return False
    elif retry:
        profile = profiles.current(client, channel)
    else:
        profile = profiles.for_channel(client, channel)
        if profile is None:
            # for_channel は通信障害でも None を返す。再試行時に退室と区別する。
            raise ConnectionError("返信先を確認できません。")
    return profile is not None and controls.scope(profile) == target


def deliver(client, key, ts, reply, allowed, post_reply, upload_outbox, *, retry=False):
    """呼び出し元がスレッドをロックする。実行やカードの作成は再試行しない。"""
    channel, thread = key.split(":", 1)
    owner, target = reply["owner"], reply["target"]
    outbox = workspace.outbox_dir(reply["scope"][0], f"reply-{channel}-{ts}")
    client = slack_delivery.without_retries(client)
    refs = reply.get("memory")
    nickname = ""

    def can_share():
        nonlocal nickname
        if (owner not in allowed or members(allowed) != reply["members"]
                or not destination(client, channel, owner, reply["linked"], target, retry=retry)):
            return False
        nickname = memory.check(client, owner, channel, target, refs)
        return True

    def post(*args, **options):
        if nickname and "first_ts" not in reply:
            options["nickname"] = nickname
        return post_reply(*args, **options)

    def save():
        # 配信待ちへの切替を一度の書き込みで確定する。再起動時に同じ依頼を実行させない。
        with threadstate.edit(key) as state:
            state.get("turns", {}).pop(ts, None)
            state.setdefault("replies", {})[ts] = reply

    if not retry:
        save()
    try:
        while True:
            if not can_share():
                raise PermissionError("返信先の利用条件が変わりました。")
            if reply.get("body_sent"):
                break
            if slack_delivery.send_chunk(client, channel, thread, reply, post, save):
                reply["body_sent"] = True
                save()
                break
    except Exception as exc:
        if slack_delivery.temporary(exc):
            slack_delivery.defer(reply, exc)
            save()
            log.warning("reply deferred reply_id=%s (%s)", reply["reply_id"], type(exc).__name__)
            return False
        if refs and isinstance(exc, PermissionError) and owner in allowed:
            try:
                client.chat_postEphemeral(channel=channel, user=owner,
                                          text="参照したメモリーが変わったため、前の内容を使った返信を止めました。")
            except Exception:
                log.warning("memory change notice unavailable")
        log.warning("reply stopped reply_id=%s (%s)", reply["reply_id"], type(exc).__name__)
        status = "access_changed" if isinstance(exc, (PermissionError, notion.NotionError)) else "unconfirmed"
    else:
        status = "sent"

    if status == "sent" and not reply["error"] and not (refs or {}).get("shared"):
        current = threadstate.remember(key, reply["scope"], reply["provider"], owner, reply["request"], reply["summary"],
                                       reply["files"], review=reply["review"], attachments_through=reply["through"], ts=ts)
        if current and reply["research"]:
            research_review.track(channel, owner, target, thread, request_ts=ts)

    # 添付を始める前に配信待ちを閉じる。送信途中で止まったファイルは自動で再送しない。
    with threadstate.edit(key) as state:
        del state["replies"][ts]
        if not state["replies"]:
            del state["replies"]
        # 古い返信が遅れて届いても、再起動後に後続の依頼を再実行しない。
        deliveries = state.setdefault("deliveries", {})
        deliveries[ts] = {"reply_id": reply["reply_id"], "status": status}
        if len(deliveries) > 20:
            del deliveries[next(iter(deliveries))]
    if status != "sent" or reply["error"]:
        workspace.hold(outbox)
        return status == "sent"
    upload_outbox(client, channel, thread, outbox, can_share=can_share)
    return True
