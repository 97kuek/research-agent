"""Slack の操作カードで共通の本文とボタン。操作の権限は各ハンドラーで照合する。"""

from slack_sdk.errors import SlackApiError


def posted_ts(response, channel, *, expected=None):
    ts = response.get("ts")
    if (not ts or response.get("ok", True) is not True or response.get("channel", channel) != channel
            or expected is not None and ts != expected):
        raise ValueError("Slack の投稿先を確認できませんでした。")
    return ts


def publish_card(client, channel, thread, ts, *, text, blocks):
    """確認中なら同じ投稿を更新する。削除が確認できた場合だけ新しく投稿し直す。"""
    if ts:
        try:
            updated = client.chat_update(channel=channel, ts=ts, text=text, blocks=blocks)
        except SlackApiError as exc:
            if exc.response.get("error") != "message_not_found":
                raise
        else:
            return posted_ts(updated, channel, expected=ts)
    posted = client.chat_postMessage(channel=channel, thread_ts=thread, text=text, blocks=blocks)
    return posted_ts(posted, channel)


def plain(text):
    return {"type": "section", "text": {"type": "plain_text", "text": text, "emoji": False}}


def actions(prefix, token, choices):
    """同じカードのボタンには提案を特定する同一の値を使う。"""
    return {"type": "actions", "elements": [
        {"type": "button", "action_id": f"{prefix}_{action}", "value": token,
         "text": {"type": "plain_text", "text": label}}
        for action, label in choices
    ]}
