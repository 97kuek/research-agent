"""本人の Notion 接続で保存先を探す。定期実行には承認された保存先だけを渡す。"""

import json
import logging
import shlex
import sqlite3
import sys

from . import config, profiles, slack_reader
from .notion_api import Notion, NotionError, NotionTemporaryError, NotionUnauthorized
from .notion_auth import Auth
from .slack_blocks import labeled, plain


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


def _label(text):
    return {"type": "plain_text", "text": text, "emoji": False}


def _check_button(owner, channel):
    return {"type": "button", "action_id": "notion_check", "text": _label("接続を確認"),
            "value": f"{owner}:{channel}"}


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
        "*キーは Slack に貼らないでください。* サーバーを操作できない場合は管理者に設定を依頼してください。"
    )
    _ephemeral(client, owner, channel, text, [
        {"type": "section", "text": {"type": "mrkdwn", "text": text, "verbatim": True}},
        {"type": "actions", "elements": [_check_button(owner, channel)]},
    ])


def menu(client, owner, channel):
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
    _ephemeral(client, owner, channel, text, [
        plain(text), {"type": "actions", "elements": [_check_button(owner, channel)]},
    ])


def check_connection(client, body):
    owner, channel = body["user"]["id"], body["channel"]["id"]
    action = body["actions"][0]
    if action["action_id"] == "notion_check" and action.get("value") == f"{owner}:{channel}":
        menu(client, owner, channel)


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
    source = binding.source_id
    if binding.kind == "page":
        if name == "notion_schema":
            return api.parent(source)
        if name == "search_notion":
            return api.search_children(source, **args)
        if name == "read_notion":
            return api.read_child(source, **args)
        if name == "add_notion_page" and binding.write:
            return api.create_child(source, **args)
        raise ValueError("許可されていない操作です。")
    if name == "notion_schema":
        return api.schema(source)
    if name == "search_notion":
        return api.search(source, **args)
    if name == "read_notion":
        return api.read(source, **args)
    if name == "add_notion_page" and binding.write:
        return api.create(source, **args)
    raise ValueError("許可されていない操作です。")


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
        menu(client, owner, channel)
        return "接続状況または初回設定を本人だけに表示しました。"
    if name == "find_notion_targets" and scheduled is None:
        checked_channel(client, owner, channel, current=current)
        return _find(owner, channel, **args)
    if name not in ("notion_schema", "search_notion", "read_notion", "add_notion_page"):
        raise ValueError("許可されていない操作です。")
    args = dict(args)
    key = args.pop("database")
    if scheduled is not None and (scheduled not in ("read:" + key, "add:" + key) or (
            name == "add_notion_page" and scheduled != "add:" + key)):
        raise NotionError("登録した予定の範囲外です。")
    api, binding = _target(client, owner, channel, key, current=current, write=name == "add_notion_page")
    if name == "add_notion_page":
        if binding.kind == "page" and ("title" not in args or "properties" in args or "unique_by" in args):
            raise NotionError("親ページの下には title と任意の body を指定してください。")
        if binding.kind == "database" and ("properties" not in args or "title" in args):
            raise NotionError("DB ではタイトルを含む properties を指定してください。")
    result = _call(api, binding, name, args)
    if scheduled is None and (name == "read_notion" or name == "add_notion_page" and result.get("created")):
        _remember(owner, channel, key)
    return json.dumps(result, ensure_ascii=False)


def write_preview(owner, channel, args):
    _, binding = resolve(owner, channel, args["database"], write=True)
    if binding.kind != "database":
        raise ValueError("更新できるのはデータベースの項目だけです。")
    lines = [f"Notion「{binding.name}」を更新",
             labeled("対象ページ", "https://www.notion.so/" + args["page"].replace("-", "")),
             labeled("更新後の値", json.dumps(args["properties"], ensure_ascii=False, indent=2))]
    text = "\n\n".join(lines)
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
