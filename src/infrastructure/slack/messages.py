"""Slack のスレッド投稿の取得と、利用者メンションの除去。"""

import re
from contextlib import contextmanager
from contextvars import ContextVar

from slack_sdk import WebClient

_USER_MENTION = re.compile(r"<@[A-Z0-9]+>")


def strip_user_mentions(text: str) -> str:
    return _USER_MENTION.sub("", text).strip()


_history: ContextVar[dict | None] = ContextVar("history", default=None)


@contextmanager
def turn_history():
    """添付・未読・引き継ぎ用の履歴を同じ依頼の中だけで共用する。"""
    token = _history.set({})
    try:
        yield
    finally:
        _history.reset(token)


def read_thread_messages(client: WebClient, channel: str, thread_ts: str) -> list[dict]:
    cache = _history.get()
    key = (channel, thread_ts)
    if cache is not None and key in cache:
        return cache[key]
    # SlackResponse を反復すると、続きのページも SDK が取得する。
    messages = [message for page in client.conversations_replies(channel=channel, ts=thread_ts, limit=200)
                for message in page["messages"]]
    if cache is not None:
        cache[key] = messages
    return messages
