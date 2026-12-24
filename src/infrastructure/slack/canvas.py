"""専用 Canvas に、同じチャンネルの「研究の現在地」を掲載する。"""

import logging
import re

from slack_sdk.errors import SlackApiError

from ..settings.config import RUNTIME_DIR
from ..storage.files import exclusive, write_atomic
from . import overview

log = logging.getLogger(__name__)
DIRECTORY = RUNTIME_DIR / "state" / "canvases"


def _link(client, channel, file_id):
    info = client.files_info(file=file_id)["file"]
    shared = set(info.get("channels", []) + info.get("groups", []) + info.get("ims", []))
    if linked := info.get("linked_channel_id"):
        shared.add(linked)
    url = info.get("permalink", "")
    if (info.get("id") != file_id or shared != {channel} or info.get("public_url_shared")
            or not re.fullmatch(r"https://[\w.-]+\.slack\.com/[^\s()<>]+", url)):
        raise PermissionError
    return url


def _markdown(client, channel, data):
    parts = []
    for block in overview.view(data)["blocks"]:
        if block["type"] == "image":
            try:
                url = _link(client, channel, block["slack_file"]["id"])
            except Exception as error:
                log.warning("canvas figure unavailable (%s)", type(error).__name__)
                continue
            parts.append(f"![実測図]({url})")
        else:
            # 研究メモを Slack のメンションや外部画像の埋め込みとして解釈させない。
            text = block["text"]["text"].translate(str.maketrans("@<>[]", "＠＜＞［］"))
            parts.append(("## " if block["type"] == "header" else "") + text)
    return "\n\n".join(parts)


def publish(client, channel, key, data, reload_snapshot):
    """初回だけ空の専用タブを作る。作成結果が不明なら重複させない。"""
    path = DIRECTORY / key
    try:
        with exclusive(path.with_suffix(".lock")):
            if not path.exists():
                auth = client.auth_test()
                if "canvases:write" not in auth.headers.get("x-oauth-scopes", ""):
                    return "Canvas の更新にはアプリの canvases:write 権限が必要です。"
                write_atomic(path, "pending")
                try:
                    created = client.canvases_create(title="研究の現在地", channel_id=channel)
                except SlackApiError as error:
                    # 明示的に拒否された場合だけ、設定修正後に再作成できるようにする。
                    if error.response.get("error") in {"missing_scope", "not_in_channel", "channel_not_found", "restricted_action", "not_allowed_token_type"}:
                        path.unlink()
                    raise
                write_atomic(path, created["canvas_id"])
            canvas_id = path.read_text()
            if not re.fullmatch(r"F[A-Z0-9]+", canvas_id):
                raise ValueError("Canvas 作成未確認")
            content = _markdown(client, channel, data)
            url = _link(client, channel, canvas_id)
            # 作成・画像照会中の権限変更や訂正を見逃さない。
            if data != reload_snapshot():
                raise PermissionError
            client.canvases_edit(canvas_id=canvas_id, changes=[
                {"operation": "replace", "document_content": {"type": "markdown", "markdown": content}}
            ])
            return f"[研究の現在地を Canvas で開く]({url})"
    except Exception as error:
        log.warning("research canvas update unavailable (%s)", type(error).__name__)
        return "Canvas の更新を確認できません。最新の研究状況は下のボタンで確認できます。"
