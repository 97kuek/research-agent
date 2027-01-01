"""Slack の操作カードで共通の本文とボタン。操作の権限は各ハンドラーで照合する。"""

from copy import copy, deepcopy

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError


def without_retries(client):
    """SDK が受領の確認前に同じ投稿を再送しないよう、送信用のクライアントだけを変更する。"""
    if isinstance(client, WebClient) and client.retry_handlers:
        client = copy(client)
        client.retry_handlers = []
    return client


def posted_ts(response, channel, *, expected=None):
    ts = response.get("ts")
    if (not ts or response.get("ok", True) is not True or response.get("channel", channel) != channel
            or expected is not None and ts != expected):
        raise ValueError("Slack の投稿先を確認できませんでした。")
    return ts


def same_card(message, *, text, blocks):
    """Slack が補う ID と絵文字設定だけを除き、本文とボタンの値を照合する。"""
    received = deepcopy(message.get("blocks", []))
    for block in received:
        block.pop("block_id", None)
        for button in block.get("elements", []):
            label = button.get("text", {})
            if isinstance(label, dict) and label.get("emoji") is True:
                del label["emoji"]
    return message.get("text") == text and received == blocks


def publish_card(client, channel, thread, ts, *, text, blocks, **post_options):
    """確認中なら同じ投稿を更新する。削除が確認できた場合だけ新しく投稿し直す。"""
    client = without_retries(client)
    if ts:
        try:
            metadata = {"metadata": post_options["metadata"]} if "metadata" in post_options else {}
            updated = client.chat_update(channel=channel, ts=ts, text=text, blocks=blocks, **metadata)
        except SlackApiError as exc:
            if exc.response.get("error") != "message_not_found":
                raise
        else:
            return posted_ts(updated, channel, expected=ts)
    posted = client.chat_postMessage(channel=channel, thread_ts=thread, text=text, blocks=blocks, **post_options)
    return posted_ts(posted, channel)


def plain(text):
    return {"type": "section", "text": {"type": "plain_text", "text": text, "emoji": False}}


def context_line(footer):
    return {"type": "context", "elements": [{"type": "plain_text", "text": footer}]}


def labeled(label, value):
    return f"{label}\n{value}"


def proposal_blocks(title, instruction, reason, previous=""):
    """変更前後は縦に並べ、承認対象の原文は Slack の書式として解釈させない。"""
    blocks = [dict(plain(title), type="header")]
    if previous:
        # 手書きの教訓も、確認前に途中で切り捨てない。
        current = labeled("これまで", previous) if instruction else previous
        blocks.extend(plain(current[i:i + 3000]) for i in range(0, len(current), 3000))
    if instruction:
        blocks.append(plain(labeled("これから", instruction) if previous else instruction))
    blocks.append(plain(labeled("理由", reason)))
    return blocks


def actions(prefix, token, choices):
    """同じカードのボタンには提案を特定する同一の値を使う。"""
    return {"type": "actions", "elements": [
        {"type": "button", "action_id": f"{prefix}_{action}", "value": token,
         "text": {"type": "plain_text", "text": label}}
        for action, label in choices
    ]}
