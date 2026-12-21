"""Slack のチャンネル ID をプロファイル設定に対応づける。"""

import logging

from slack_sdk import WebClient

from ...domain.profile import Profile, normalize, select_entry
from ..settings.config import ALLOWED_USER_IDS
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


def authorized(channel: str, user: str | None) -> bool:
    return bool(user and user in ALLOWED_USER_IDS and channel.startswith(("C", "G")))


def names(info: dict) -> set[str]:
    return {normalize(info[k]) for k in ("name", "name_normalized") if info.get(k)}


def current_names(client: WebClient, channel: str) -> set[str]:
    """送信先や権限を確かめるときは、参加中のチャンネルの現在名だけを使う。"""
    info = client.conversations_info(channel=channel)["channel"]
    if info.get("is_archived") or info.get("is_member") is not True:
        return set()
    return names(info)


def current_entry(client: WebClient, channel: str) -> dict | None:
    if current := current_names(client, channel):
        return select_entry(current, profiles.entries())
    return None


def current_profile(client, channel: str, owner: str) -> Profile:
    if not authorized(channel, owner):
        raise PermissionError
    entry = current_entry(client, channel)
    if not entry or not entry.get("work_dir"):
        raise PermissionError
    return profiles.load(entry["profile"], entry)


def channel_names(client: WebClient, channel_id: str) -> set[str]:
    """チャンネルの名前の候補（name と name_normalized）を返す。"""
    if channel_id not in _channel_names:
        try:
            current = current_names(client, channel_id)
        except Exception as e:
            log.warning("could not resolve channel name for %s: %s", channel_id, e)
            return set()
        if not current:
            return set()
        _channel_names[channel_id] = current
    return _channel_names[channel_id]


def refresh(client: WebClient, channel_id: str):
    """承認や再開の直前に現在の参加状態と設定を取り直す。"""
    if not (current := current_names(client, channel_id)):
        raise PermissionError
    _channel_names[channel_id] = current
    return for_channel(client, channel_id)


def for_channel(client: WebClient, channel_id: str):
    return profiles.find(channel_names(client, channel_id))


def register(client: WebClient, channel_id: str):
    if channel_id.startswith(("C", "G")):
        return profiles.register(channel_id, channel_names(client, channel_id))
    return None
