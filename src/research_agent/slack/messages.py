"""Slack のスレッド投稿の取得と、利用者メンションの除去。"""

import re

from slack_sdk import WebClient

_USER_MENTION = re.compile(r"<@[A-Z0-9]+>")


def strip_user_mentions(text: str) -> str:
    return _USER_MENTION.sub("", text).strip()


def read_thread_messages(client: WebClient, channel: str, thread_ts: str) -> list[dict]:
    # SlackResponse を反復すると、続きのページも SDK が取得する。
    return [message for page in client.conversations_replies(channel=channel, ts=thread_ts, limit=200)
            for message in page["messages"]]
