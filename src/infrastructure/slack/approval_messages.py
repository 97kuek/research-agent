"""ガードが止めた操作の承認の依頼を、ボタン付きでスレッドに出し、受付を表示して返信後に消す。

承認待ちの状態そのものは approvals.py が持つ。ここは Slack に見せる部分だけ。
モデルはこのメッセージを読まない（コマンドはガードの返事と【承認】の依頼で受け取る）ので、消しても文脈は変わらない。
guard.log には判定を残し、コマンド本文は保存しない。
"""

import logging
from collections.abc import Collection

from slack_sdk import WebClient

from ..settings.config import APPROVE_ACTION, REJECT_ACTION
from ..storage import approvals, threadstate

log = logging.getLogger(__name__)


def buttons(request_id: str, *, can_approve: bool, approve: str = APPROVE_ACTION, reject_action: str = REJECT_ACTION,
            description: str = "このコマンドを実行します") -> dict:
    """押したメッセージの分だけに答えられるよう、value に承認 ID を入れる。

    スマホで触っただけでコマンドが走らないよう、承認には確認を挟む。却下は何も実行しないので挟まない。
    """
    confirm = {
        "title": {"type": "plain_text", "text": "承認する？"},
        "text": {"type": "plain_text", "text": description},
        "confirm": {"type": "plain_text", "text": "実行する"},
        "deny": {"type": "plain_text", "text": "戻る"},
    }
    reject = {"type": "button", "action_id": reject_action, "text": {"type": "plain_text", "text": "却下"}, "value": request_id}
    elements = []
    if can_approve:
        elements.append({"type": "button", "action_id": approve, "text": {"type": "plain_text", "text": "承認"},
                         "style": "primary", "value": request_id, "confirm": confirm})
    elements.append(reject)
    return {"type": "actions", "elements": elements}


def post_new(client: WebClient, channel: str, thread_ts: str, key: str, *, model=None, effort=None, items: list[dict] | None = None) -> None:
    """操作ごとに全文を表示し、表示できた操作だけに承認ボタンを付ける。"""
    pending = {item["id"]: item for item in (approvals.pending(key) if items is None else items)}
    shown = threadstate.get(key).get("approval_messages", [])
    stale = {i for message in shown for i in message["ids"] if i not in pending or "full" not in message}
    if stale:
        clear(client, channel, key, stale)
    visible = {i for message in shown if not stale.intersection(message["ids"]) for i in message["ids"]}
    for request_id, item in pending.items():
        if request_id in visible:
            continue
        text, blocks, full = _review_message(item)
        result = client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text, mrkdwn=False, blocks=blocks)
        message = {"ts": [result["ts"]], "ids": [request_id], "full": full, "model": model, "effort": effort}
        threadstate.change(key, lambda state, new=message: {"approval_messages": [*state.get("approval_messages", []), new]})


def _review_message(item):
    text = f"🔐 承認待ち：{item['reason']}\n{item['command']}"
    # 通知用の text にも全文を収める。section は 3000 文字ずつに分ける。
    full = len(text) <= 39000
    if not full:
        text = "操作が長く全文を表示できません。却下して、短い操作に分けて依頼してください。"
    blocks = [
        {"type": "section", "text": {"type": "plain_text", "text": text[i:i + 3000], "emoji": False}}
        for i in range(0, len(text), 3000)
    ]
    blocks.append(buttons(item["id"], can_approve=full))
    return text, blocks, full


def displayed(key, request_id, message_ts=None, *, require_full=True):
    return any((not require_full or m.get("full")) and m["ids"] == [request_id] and (message_ts is None or message_ts in m["ts"])
               for m in threadstate.get(key).get("approval_messages", []))


def acknowledge(client: WebClient, channel: str, key: str, shown: dict, decision: str) -> None:
    """再開する依頼の保存後に、元のボタンを受付表示に替える。"""
    text = "承認を受け付けました。" if decision == "approved" else "却下を受け付けました。"
    try:
        for ts in shown["ts"]:
            client.chat_update(channel=channel, ts=ts, text=text, blocks=[])
    except Exception as error:
        log.warning("could not update the approval message (%s)", type(error).__name__)
        clear(client, channel, key, shown["ids"])


def clear(client: WebClient, channel: str, key: str, ids: Collection[str] | None = None) -> None:
    """答えが出たか取り下げた承認の依頼を消す（スマホで読むときに邪魔になるため）。ids を渡すと、その承認 ID のメッセージだけ。"""
    shown = threadstate.get(key).get("approval_messages", [])
    answered = [message for message in shown if ids is None or set(message["ids"]) & set(ids)]
    for message in answered:
        for ts in message["ts"]:
            try:
                client.chat_delete(channel=channel, ts=ts)
            except Exception as e:
                log.warning("could not delete the approval request %s: %s", ts, e)
    if answered:
        threadstate.change(key, lambda state: {"approval_messages": [m for m in state.get("approval_messages", []) if m not in answered]})
