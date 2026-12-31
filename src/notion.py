"""本人の Notion 接続で保存先を探す。定期実行には承認された保存先だけを渡す。"""

import json
import logging
import shlex
import sqlite3
import sys
import unicodedata

from . import config, profiles, slack_reader
from .notion_api import Notion, NotionError, NotionTemporaryError, NotionUnauthorized, _encode
from .notion_auth import Auth
from .setup_notion import CHECK_HINT
from .slack_blocks import labeled, plain


# ツールから指定できるのはこの4操作だけ。既存のページの更新は承認カードを通す。
_METHODS = {
    "notion_schema": {"database": "schema", "page": "parent"},
    "search_notion": {"database": "search", "page": "search_children"},
    "read_notion": {"database": "read", "page": "read_child"},
    "add_notion_page": {"database": "create", "page": "create_child"},
}


def account():
    return Auth(config.RUNTIME_DIR, config.notion_tokens())


def connection(owner):
    if owner not in config.notion_tokens() and not (config.RUNTIME_DIR / "notion" / "bindings.sqlite3").exists():
        return None
    return account().version(owner)


def supported(profile, channel):
    return profile and (profile.research or (profile.name == "default" and channel == config.ADMIN_CHANNEL_ID))


def checked_channel(client, owner, channel, *, current=None):
    if owner not in config.ALLOWED_USER_IDS:
        raise NotionError("利用者を確認できません。")
    info = slack_reader.internal_channel(client, channel)
    if not info:
        raise NotionError("このチャンネルでは Notion を利用できません。")
    profile = profiles.from_info(info)
    if not supported(profile, channel):
        raise NotionError("管理・研究チャンネルで利用できます。")
    if current and not current(profile):
        raise NotionError("予定や作業場、接続が変わったため、Notion には書き込んでいません。")
    return profile


def _ephemeral(client, owner, channel, text, blocks=None):
    client.chat_postEphemeral(user=owner, channel=channel, text=text, blocks=blocks or [plain(text)])


def _setup(client, owner, channel, *, invalid=False):
    title = "Notion がキーを受け付けませんでした" if invalid else "Notion の初回設定"
    command = shlex.join([sys.executable, "-I", "-m", "src.setup_notion", owner])
    text = (
        f"*{title}*\nこの案内はあなただけに表示されます。\n\n"
        "*1. 内部接続を作る*\n"
        "ワークスペース所有者が <https://app.notion.com/developers/connections|Notion の開発者ポータル> で "
        "Internal connection を作ります。名前は Research Agent。Read content を有効にし、ページを追加するなら Insert content も選びます。\n"
        "*2. 使うページを共有する*\n"
        "Notion で対象ページか DB の右上「•••」→「接続を追加」から、作った接続を選びます。\n"
        "*3. キーを登録する*\n"
        "開発者ポータルの Configuration → Show でキーをコピー。Bot のサーバーの端末で次のコマンドを実行し、"
        "入力を求められたら貼り付けて Enter を押します。\n"
        f"```{command}```\n"
        "*キーはサーバーの端末にだけ入力してください。* サーバーを操作できない場合は管理者に設定を依頼してください。\n"
        f"*4. 接続を確認する*\n{CHECK_HINT}"
    )
    _ephemeral(client, owner, channel, text, [
        {"type": "section", "text": {"type": "mrkdwn", "text": text, "verbatim": True}},
    ])


def _show_connection(client, owner, channel):
    """接続確認だけを本人に返す。保存先の一覧や権限選択は Slack に出さない。"""
    checked_channel(client, owner, channel)
    auth = account()
    version = auth.version(owner)
    if not version:
        return _setup(client, owner, channel)
    try:
        api = Notion(auth.access_token(owner, version=version))
        sources = api.sources()
        listing = sources if sources["items"] or sources.get("truncated") else api.parents()
        if listing["items"] or listing.get("truncated") or listing.get("next_cursor"):
            return _ephemeral(client, owner, channel, "Notion に接続済みです。管理・研究チャンネルで保存先を指定できます。"
                              "\n\n例\nNotion の「ゼミ記録」に今日の議事録を追加して")
        text = "Notion に接続済みです。共有先を確認できません。Notion の対象ページで「•••」→「接続を追加」を選んでください。"
    except NotionUnauthorized:
        return _setup(client, owner, channel, invalid=True)
    except NotionError as exc:
        text = str(exc)
    _ephemeral(client, owner, channel, f"{text}\n\n再確認するには、{CHECK_HINT}")


def _find(owner, channel, kind, query=None, cursor=None):
    if kind == "page" and query is None:
        raise NotionError("親ページの検索にはタイトルの一部を指定してください。")
    auth = account()
    version = auth.version(owner)
    api = Notion(auth.access_token(owner, version=version))
    listing = (api.parents if kind == "page" else api.sources)(cursor, query=query)
    if query and not cursor and not listing["items"] and not listing.get("truncated"):
        listing["hint"] = "保存先の名前が違う場合は kind=database で query を省き、共有済み DB の一覧から探せます。"
    # 検索中のキー交換を反映し、古い接続の結果は保存先にも応答にも使わない。
    items = account().discover(owner, channel, listing["items"], kind=kind, version=version)
    return json.dumps({**listing, "items": items}, ensure_ascii=False)


def _remember(owner, channel, key):
    # 履歴だけの障害で、成功済みの操作を失敗として再実行させない。
    try:
        account().remember(owner, channel, key)
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).warning("Notion の保存先の利用履歴を記録できませんでした。")


def resolve(owner, channel, key, *, write=False):
    """会話の開始後でも、権限を外した接続や再設定前のキーは使わない。"""
    auth = account()
    version = auth.version(owner)
    binding = auth.binding(owner, channel, key) if version else None
    if binding is None:
        raise NotionError("保存先を確認できません。Notion の共有設定を確認してから再検索してください。")
    if write and not binding.write:
        raise NotionError("この保存先には以前の閲覧限定の設定が残っています。書き込みは行っていません。")
    return Notion(auth.access_token(owner, version=version)), binding


def grant(owner, channel, value, *, verify=False):
    action, _, key = value.partition(":")
    if action not in ("read", "add"):
        raise ValueError("Notion の操作を確認してください。")
    api, binding = resolve(owner, channel, key, write=action == "add")
    if verify:
        # 準備後に Notion 側で共有を解除された場合も、配信前に検知する。
        _call(api, binding, "notion_schema", {})
    return binding, action == "add"


def _call(api, binding, name, args):
    method = _METHODS.get(name, {}).get(binding.kind)
    if not method or (name == "add_notion_page" and not binding.write):
        raise ValueError("許可されていない操作です。")
    return getattr(api, method)(binding.source_id, **args)


def _target(client, owner, channel, key, *, current, write, consume=None):
    """参照前と、Notion 側の確認を終えて実際に書き込む直前に権限を照合する。"""
    def check():
        checked_channel(client, owner, channel, current=current)
        return resolve(owner, channel, key, write=write)

    def before_write():
        check()
        if consume and not consume():
            raise NotionError("確認カードが変わりました。最新のカードを確認してください。")

    api, binding = check()
    if write:
        api.before_write = before_write
    return api, binding


def tool(client, owner, channel, name, args, *, scheduled=None, current=None):
    if name == "manage_notion" and scheduled is None:
        _show_connection(client, owner, channel)
        return "接続状況または初回設定を本人だけに表示しました。"
    if name == "find_notion_targets" and scheduled is None:
        checked_channel(client, owner, channel, current=current)
        return _find(owner, channel, **args)
    if name not in _METHODS:
        raise ValueError("許可されていない操作です。")
    args = dict(args)
    key = args.pop("database")
    creating = name == "add_notion_page"
    if scheduled is not None and not (scheduled == "add:" + key or not creating and scheduled == "read:" + key):
        raise NotionError("登録した予定の範囲外です。")
    api, binding = _target(client, owner, channel, key, current=current, write=creating)
    if creating:
        if binding.kind == "page" and ("title" not in args or "properties" in args or "unique_by" in args):
            raise NotionError("親ページの下には title と任意の body を指定してください。")
        if binding.kind == "database" and ("properties" not in args or "title" in args):
            raise NotionError("DB ではタイトルを含む properties を指定してください。")
    result = _call(api, binding, name, args)
    if scheduled is None and (name == "read_notion" or creating and result.get("created")):
        _remember(owner, channel, key)
    return json.dumps(result, ensure_ascii=False)


def _preview_value(value):
    if isinstance(value, bool):
        return "チェックを入れる" if value else "チェックを外す"
    if isinstance(value, dict):
        period = _encode({"type": "date"}, value)["date"]
        return f"{period['start']} 〜 {period['end']}"
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        return "選択　" + "、".join(json.dumps(v, ensure_ascii=False) for v in value)
    if isinstance(value, (str, int, float)):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    raise NotionError("Notion の列に合う値を指定してください。")


def write_preview(owner, channel, args):
    _, binding = resolve(owner, channel, args["database"], write=True)
    if binding.kind != "database":
        raise ValueError("更新できるのはデータベースの項目だけです。")
    # 改行と引用符をエスケープし、列名や本文が次の項目に見えるのを防ぐ。
    name = json.dumps(binding.name, ensure_ascii=False)[1:-1]
    lines = [f"Notion「{name}」を更新",
             labeled("対象ページ", "https://www.notion.so/" + args["page"].replace("-", "")),
             "更新後の値"]
    for column, value in args["properties"].items():
        label = json.dumps(column, ensure_ascii=False)[1:-1]
        lines.append(labeled(f"• {label}", "　" + _preview_value(value)))
    text = "\n\n".join(lines)
    # 文字順を変える制御文字は止め、幅の異なる空白と複合絵文字の結合子は保つ。
    if any(not ch.isprintable() and ch not in "\n\u200c\u200d" and unicodedata.category(ch) != "Zs" for ch in text):
        raise NotionError("Notion の変更に表示できない文字が含まれています。")
    if len(text) > 2800:
        raise ValueError("確認カードに収まるよう、Notion の変更を小さく分けてください。")
    return text


def write(client, owner, channel, args, *, current, consume):
    args = dict(args)
    api, binding = _target(client, owner, channel, args.pop("database"), current=current, write=True, consume=consume)
    if binding.kind != "database":
        raise ValueError("この連携先では更新できません。")
    item = api.update(binding.source_id, **args)
    _remember(owner, channel, binding.key)
    return labeled("更新済みのページ", item["url"])
