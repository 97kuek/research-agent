"""Slack のチャンネル ID をプロファイル設定に対応づける。"""

import logging

from slack_sdk import WebClient

from ...domain.profile import normalize
from ..storage import profiles

log = logging.getLogger(__name__)
_channel_names = {}


def pages(fetch, field, **params):
    while True:
        page = fetch(**params)
        yield from page[field]
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not isinstance(cursor, str) or not cursor or cursor == params.get("cursor"):
            return
        params["cursor"] = cursor


def joined(client: WebClient):
    """参加中のチャンネルを現在の名前で列挙する。"""
    yield from pages(client.users_conversations, "channels", types="public_channel,private_channel", exclude_archived=True, limit=200)


def channel_names(client: WebClient, channel_id: str) -> set[str]:
    """チャンネルの名前の候補（name と name_normalized）を返す。"""
    if channel_id not in _channel_names:
        try:
            info = client.conversations_info(channel=channel_id)["channel"]
        except Exception as e:
            log.warning("could not resolve channel name for %s: %s", channel_id, e)
            return set()
        _channel_names[channel_id] = {normalize(info[k]) for k in ("name", "name_normalized") if info.get(k)}
    return _channel_names[channel_id]


def for_channel(client: WebClient, channel_id: str):
    return profiles.find(channel_names(client, channel_id), channel_id)


def register(client: WebClient, channel_id: str):
    if channel_id.startswith(("C", "G")):
        return profiles.register(channel_id, channel_names(client, channel_id))
    return None
