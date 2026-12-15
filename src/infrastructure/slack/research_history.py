"""同じチャンネルの過去の投稿を、Slack の検索（Real-time Search API の assistant.search.context）で探す。

メンション付きの依頼の文で検索し、今のスレッドと、許可していない利用者・自動投稿を除いて、リンクを添えて依頼に渡す。
意味での検索は Slack が行う（AI 検索を有効にした有料プランなら意味検索、そうでなければキーワード検索）。
Bot Token で呼ぶには、search:read.public の権限と、メンションのイベントに入っている action_token が要る。
action_token のない依頼（メンションのない返信や、assistant が始めたターン）では検索しない。
"""

import json
import logging
import re
from collections.abc import Collection
from datetime import UTC, datetime

from slack_sdk import WebClient

from ...application.trace import Trace

log = logging.getLogger(__name__)

SEARCH_LIMIT = 20
RESULT_POSTS = 8
POST_LENGTH = 800
QUERY_LENGTH = 1000
MENTION = re.compile(r"<[@!][^>]+>")


def retrieve(client: WebClient, channel: str, current_thread: str, request_ts: str, query: str, users: Collection[str],
             action_token: str | None, *, trace: Trace | None = None) -> str:
    """関連する過去の投稿を、日付とリンク付きの JSON にして返す。見つからない・使えないときは空文字。"""
    query = MENTION.sub("", query).strip()[:QUERY_LENGTH]
    if not query or not action_token:
        log.info("Slack search skipped in %s (%s)", channel, "no query" if not query else "no action_token")
        return ""
    try:
        response = client.api_call("assistant.search.context", json={
            "query": query, "action_token": action_token, "context_channel_id": channel,
            "channel_types": ["public_channel"], "content_types": ["messages"],
            "before": int(float(request_ts)), "limit": SEARCH_LIMIT,
        })
    except Exception as error:
        if trace:
            trace.history = "failed"
        log.warning("Slack search unavailable (%s)", getattr(error, "response", {}).get("error") or type(error).__name__)
        return ""
    records = []
    hits = (response.get("results") or {}).get("messages", [])
    for message in hits:
        link = message.get("permalink") or ""
        text = MENTION.sub("", message.get("content") or "").strip()
        if (message.get("channel_id") != channel or message.get("is_author_bot")
                or message.get("author_user_id") not in users or not text or not link.startswith("https://")
                or current_thread in (message.get("message_ts"), message.get("thread_ts")) or f"thread_ts={current_thread}" in link):
            continue
        date = datetime.fromtimestamp(float(message["message_ts"]), UTC).isoformat(timespec="seconds")
        records.append({"date": date, "text": text[:POST_LENGTH], "source": link})
        if len(records) >= RESULT_POSTS:
            break
    if trace:
        trace.history = "success"
        trace.hits, trace.kept = len(hits), len(records)
    log.info("Slack search in %s: %d hits, %d kept", channel, len(hits), len(records))
    return "【過去の Slack 投稿】\n" + json.dumps(records, ensure_ascii=False) if records else ""
