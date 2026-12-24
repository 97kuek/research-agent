"""Slack のスレッド投稿の取得と、メンション・リンクの整形。"""

import re
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal

from slack_sdk import WebClient

from ...domain.models import DEFAULT_CODEX_MODEL, DEFAULT_MODEL
from ...domain.verification import ENTRY_ID
from ..settings.config import EFFORTS
from ..settings.models import catalog

_EFFORT = re.compile(rf"(?:--|－－|[—–])({'|'.join(EFFORTS)})", re.IGNORECASE)
_USER_MENTION = re.compile(r"<@[A-Z0-9]+>")

# コード例はそのまま残す。Slack で開けない作業場の Markdown リンクは表示名だけを使う。
_LOCAL_LINK = re.compile(
    r"```[\s\S]*?```|`[^`\n]*`|"
    r"!?\[([^\[\]\n]+)\]\((?:file:///|(?!//)[^:/.\s()<>#]*[/.])[^()\s<>]*\)"
)


def cited_experiments(text: str) -> tuple[str, ...]:
    return tuple(ref[1] for m in _LOCAL_LINK.finditer(text) if m[1]
                 and (ref := re.search(rf"\(EXPERIMENTS\.md#({ENTRY_ID})\)$", m[0])))


def unwrap_local_links(text: str) -> str:
    return _LOCAL_LINK.sub(lambda match: match[1] or match[0], text)


def strip_user_mentions(text: str) -> str:
    return _USER_MENTION.sub("", text).strip()


def parse_mention(text: str, models=None) -> tuple[str | None, str | None, str]:
    """先頭のモデル名と推論の強さを、どちらの順でも一つずつ読む。本文に入ったら止める。"""
    prompt = strip_user_mentions(text)
    model = effort = None
    while prompt:
        word, *rest = prompt.split(maxsplit=1)
        alias = DEFAULT_CODEX_MODEL if word.lower() == "gpt" else word.lower()
        if effort is None and (match := _EFFORT.fullmatch(word)):
            effort = match[1].lower()
        elif model is None and (alias in (models or catalog.current()) or alias in {DEFAULT_MODEL, DEFAULT_CODEX_MODEL}):
            model = alias
        else:
            break
        prompt = rest[0] if rest else ""
    return model, effort, prompt


_history: ContextVar[dict | None] = ContextVar("history", default=None)


@contextmanager
def turn_history():
    """添付・未読・引き継ぎ用の履歴を同じ依頼の中だけで共用する。"""
    token = _history.set({})
    try:
        yield
    finally:
        _history.reset(token)


def thread_root(client: WebClient, channel: str, thread_ts: str) -> dict:
    """添付の確認で親投稿を取得済みなら再利用し、未取得なら親だけを読む。"""
    _, messages = (_history.get() or {}).get((channel, thread_ts), (None, None))
    if messages and messages[0].get("ts") == thread_ts:
        return messages[0]
    return client.conversations_replies(channel=channel, ts=thread_ts, limit=1)["messages"][0]


def read_thread_messages(client: WebClient, channel: str, thread_ts: str, after_ts: str | None, before_ts: str) -> list[dict]:
    cache = _history.get()
    key = (channel, thread_ts)
    if cache is not None and key in cache:
        oldest, messages = cache[key]
        if oldest is None or (after_ts and Decimal(oldest) <= Decimal(after_ts)):
            return messages
    # SlackResponse を反復すると、続きのページも SDK が取得する。
    messages = [message for page in client.conversations_replies(channel=channel, ts=thread_ts, limit=200, oldest=after_ts, latest=before_ts)
                for message in page["messages"]]
    if cache is not None:
        cache[key] = after_ts, messages
    return messages
