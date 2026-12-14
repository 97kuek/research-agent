"""assistant が止まっていたあいだに届いた依頼を、起動したときに Slack の履歴から拾い直す。

Socket Mode は、接続が切れていたあいだのイベントを届け直さない。
返信済みかどうかは Slack から判断し、状態は持たない。assistant のリアクションか、それより後の assistant の投稿があれば処理済み
（失敗した依頼にもエラーの返信が付くので、二度は動かない）。
拾うのは直近 CATCHUP_HOURS 時間の投稿だけ。古い依頼を今になって動かすと、状況がずれるため。
"""

import logging
import time

from slack_sdk import WebClient

from ..settings.config import ALLOWED_USER_IDS, THREAD_MESSAGE_SUBTYPES

log = logging.getLogger(__name__)
CATCHUP_HOURS = 24
# 親の投稿がこれより前のスレッドは、返信も見ない
PARENT_DAYS = 7
PAGE = 200


def _pages(fetch, field, **params):
    while True:
        page = fetch(**params)
        yield from page[field]
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not isinstance(cursor, str) or not cursor or cursor == params.get("cursor"):
            return
        params["cursor"] = cursor


def missed(client: WebClient, assistant_id: str, now: float | None = None) -> list[tuple[str, dict]]:
    """拾い直す投稿を (種類, イベント) の一覧で、古い順に返す。種類はメンションなら "mention"、スレッドの返信なら "reply"。"""
    now = now or time.time()
    since = now - CATCHUP_HOURS * 3600
    found = []
    for channel in _channels(client):
        try:
            parents = _pages(client.conversations_history, "messages", channel=channel, oldest=str(now - PARENT_DAYS * 86400), limit=PAGE)
            for parent in parents:
                messages = [parent]
                if float(parent.get("latest_reply") or 0) >= since:
                    messages = list(_pages(client.conversations_replies, "messages", channel=channel, ts=parent["ts"], oldest=str(since), limit=PAGE))
                found += _unanswered(channel, messages, since, assistant_id)
        except Exception as error:
            log.warning("could not read the history of %s (%s)", channel, type(error).__name__)
    return sorted(found, key=lambda item: float(item[1]["ts"]))


def _channels(client):
    try:
        return [c["id"] for c in _pages(client.users_conversations, "channels", types="public_channel,private_channel", exclude_archived=True, limit=PAGE)]
    except Exception as error:
        log.warning("could not list the assistant's channels (%s)", type(error).__name__)
        return []


def _unanswered(channel, messages, since, assistant_id):
    found = []
    # 返信は時系列順。最新の自分の返信より前はすべて応答済み。
    for message in reversed(messages):
        if message.get("user") == assistant_id:
            break
        if (float(message["ts"]) < since or message.get("bot_id") or message.get("subtype") not in THREAD_MESSAGE_SUBTYPES
                or message.get("user") not in ALLOWED_USER_IDS or _acknowledged(message, assistant_id)):
            continue
        thread_ts = message.get("thread_ts")
        in_thread = thread_ts and thread_ts != message["ts"]
        if f"<@{assistant_id}>" in message.get("text", ""):
            kind = "mention"
        elif in_thread:
            kind = "reply"  # 監視中のスレッドかどうかは、受け取った側（assistant.on_thread_message）が決める
        else:
            continue
        event = {"channel": channel, "ts": message["ts"], "user": message["user"], "text": message.get("text", "")}
        if in_thread:
            event["thread_ts"] = thread_ts
        if message.get("files"):
            event["files"] = message["files"]
        found.append((kind, event))
    return found


def _acknowledged(message, assistant_id):
    return (any(assistant_id in reaction.get("users", []) for reaction in message.get("reactions", []))
            or assistant_id in message.get("reply_users", []))
