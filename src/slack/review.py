"""振り返りに添えた候補を、対象の一文と共有範囲を確認して採用する。"""

from ..domain.review import Review
from ..storage.research import Notes
from . import channels, replies

ACTION = "research_choice"


def _button(kind: str, token: str, label: str, sentence: str) -> dict:
    def plain(text):
        return {"type": "plain_text", "text": text}

    return {"type": "button", "action_id": ACTION, "value": f"{kind}:{token}", "text": plain(label),
            "confirm": {"title": plain(label), "text": plain(sentence), "confirm": plain("確認"), "deny": plain("戻る")}}


def describe(result: Review, tokens: dict[str, str]) -> tuple[str, tuple[dict, ...]]:
    text = "\n".join(line for line in (result.finding, result.caveat, result.next_step) if line)
    blocks = []
    for kind, label, sentence in (("rule", "このテーマの原則に追加", result.rule), ("lesson", "自分の全研究に共有", result.lesson)):
        if token := tokens.get(kind):
            blocks.append({"type": "section", "text": {"type": "plain_text", "text": sentence},
                           "accessory": _button(kind, token, label, sentence)})
    return text, tuple(blocks)


def apply_choice(client, body: dict) -> None:
    channel, user = body["channel"]["id"], body["user"]["id"]
    thread = body["message"].get("thread_ts") or body["message"]["ts"]
    kind, _, token = body["actions"][0]["value"].partition(":")
    profile = channels.for_channel(client, channel)
    if not profile.is_research:
        return
    try:
        notes = Notes(profile, channel, user)
        if kind == "withdraw" and notes.withdraw(token):
            replies.reply(client, channel, thread, "今後の依頼への共有を止めました。")
            return
        if notes.approve(token, kind, thread):
            if kind == "lesson":
                undo = _button("withdraw", token, "共有を取り消す", "今後の研究にこの教訓を渡すのを止めますか？")
                replies.reply(client, channel, thread, "承認した一文を自分の全研究で使います。", blocks=({"type": "actions", "elements": [undo]},))
            else:
                replies.reply(client, channel, thread, "このテーマの研究原則に追加しました。")
            return
        message = "本人の未処理の候補だけを採用できます。登録済みの内容や7日を過ぎた候補は採用できません。"
    except (OSError, ValueError):
        message = "研究メモを更新できませんでした。作業場を確認してください。"
    client.chat_postEphemeral(channel=channel, thread_ts=thread, user=user, text=message)
