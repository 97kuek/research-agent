"""本人の Notion 接続で保存先を探す。定期実行には承認された保存先だけを渡す。"""

import json
import shlex
import sys

from . import config, profiles, slack_reader
from .notion_api import Notion, NotionError, NotionUnauthorized
from .notion_auth import Auth
from .slack_blocks import plain


def account():
    return Auth(config.RUNTIME_DIR, config.notion_tokens())


def databases(owner, channel):
    if not (config.RUNTIME_DIR / "notion" / "bindings.sqlite3").exists():
        return {}
    return {b.key: {"name": b.name, "write": b.write, "kind": b.kind} for b in account().bindings(owner, channel)}


def connection(owner):
    if owner not in config.notion_tokens() and not (config.RUNTIME_DIR / "notion" / "bindings.sqlite3").exists():
        return None
    return account().version(owner)


def supported(profile, channel):
    return profile and ((profile.name == "research" and profile.guard)
                        or (profile.name == "default" and channel == config.ADMIN_CHANNEL_ID))


def checked_channel(client, owner, channel):
    if owner not in config.ALLOWED_USER_IDS:
        raise ValueError("利用者を確認できません。")
    info = slack_reader.member_channel(client, channel)
    if not info or info.get("is_ext_shared") is not False:
        raise ValueError("このチャンネルでは Notion を利用できません。")
    profile = profiles.from_info(info)
    if not supported(profile, channel):
        raise ValueError("管理・研究チャンネルで利用できます。")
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
        f"*{title}*　この案内はあなただけに表示されます。\n"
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
                              "\n例　Notion の「ゼミ記録」に今日の議事録を追加して")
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


def _find(owner, channel, kind, query, cursor=None):
    auth = account()
    version = auth.version(owner)
    api = Notion(auth.access_token(owner, version=version))
    listing = (api.parents if kind == "page" else api.sources)(cursor, query=query)
    # 検索中のキー交換を反映し、古い接続の結果は保存先にも応答にも使わない。
    items = account().discover(owner, channel, listing["items"], kind=kind, version=version)
    return json.dumps({**listing, "items": items}, ensure_ascii=False)


def resolve(owner, channel, key, *, write=False):
    """会話の開始後でも、権限を外した接続や再設定前のキーは使わない。"""
    auth = account()
    version = auth.version(owner)
    if version:
        for binding in auth.bindings(owner, channel):
            if binding.key == key:
                if write and not binding.write:
                    raise NotionError("この保存先には以前の閲覧限定の設定が残っています。書き込みは行っていません。")
                return Notion(auth.access_token(owner, version=version)), binding
    raise NotionError("保存先を確認できません。Notion の共有設定を確認してから再検索してください。")


def grant(owner, channel, value):
    action, _, key = value.partition(":")
    if action not in ("read", "add"):
        raise ValueError("Notion の操作を確認してください。")
    _, binding = resolve(owner, channel, key, write=action == "add")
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


def _check_write(client, owner, channel, key, current=None):
    checked_channel(client, owner, channel)
    resolve(owner, channel, key, write=True)
    if current and not current():
        raise ValueError("予定や作業場が変更されました。")


def tool(client, owner, channel, name, args, *, scheduled=None, current=None):
    if name == "manage_notion" and scheduled is None:
        menu(client, owner, channel)
        return "接続状況または初回設定を本人だけに表示しました。"
    if name == "find_notion_targets" and scheduled is None:
        checked_channel(client, owner, channel)
        return _find(owner, channel, **args)
    if name not in ("notion_schema", "search_notion", "read_notion", "add_notion_page"):
        raise ValueError("許可されていない操作です。")
    checked_channel(client, owner, channel)
    args = dict(args)
    key = args.pop("database")
    if scheduled is not None and (scheduled not in ("read:" + key, "add:" + key) or (
            name == "add_notion_page" and scheduled != "add:" + key)):
        raise ValueError("登録した予定の範囲外です。")
    api, binding = resolve(owner, channel, key, write=name == "add_notion_page")
    if name == "add_notion_page":
        if binding.kind == "page" and ("title" not in args or "properties" in args or "unique_by" in args):
            raise NotionError("親ページの下には title と任意の body を指定してください。")
        if binding.kind == "database" and ("properties" not in args or "title" in args):
            raise NotionError("DB ではタイトルを含む properties を指定してください。")
    api.before_write = lambda: _check_write(client, owner, channel, key, current)
    return json.dumps(_call(api, binding, name, args), ensure_ascii=False)


def write_preview(owner, channel, args):
    _, binding = resolve(owner, channel, args["database"], write=True)
    if binding.kind != "database":
        raise ValueError("更新できるのはデータベースの項目だけです。")
    lines = [f"Notion「{binding.name}」を更新", "対象ページ　https://www.notion.so/" + args["page"].replace("-", ""),
             json.dumps(args["properties"], ensure_ascii=False, indent=2)]
    text = "\n".join(lines)
    if len(text) > 2800:
        raise ValueError("確認カードに収まるよう、Notion の変更を小さく分けてください。")
    return text


def write(client, owner, channel, args):
    checked_channel(client, owner, channel)
    args = dict(args)
    api, binding = resolve(owner, channel, args.pop("database"), write=True)
    api.before_write = lambda: _check_write(client, owner, channel, binding.key)
    if binding.kind != "database":
        raise ValueError("この連携先では更新できません。")
    try:
        item = api.update(binding.source_id, **args)
        return "更新済み　" + item["url"]
    except NotionError as exc:
        return str(exc)
