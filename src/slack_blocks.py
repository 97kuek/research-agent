"""Slack の操作カードで共通の本文とボタン。操作の権限は各ハンドラーで照合する。"""


def plain(text):
    return {"type": "section", "text": {"type": "plain_text", "text": text, "emoji": False}}


def actions(prefix, token, choices):
    """同じカードのボタンには提案を特定する同一の値を使う。"""
    return {"type": "actions", "elements": [
        {"type": "button", "action_id": f"{prefix}_{action}", "value": token,
         "text": {"type": "plain_text", "text": label}}
        for action, label in choices
    ]}
