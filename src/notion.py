"""Slack の本人が選んだチャンネルと Notion の保存先だけを、対話と定期実行で共有する。"""

import json
import logging
import secrets
import shlex
import sys
import threading
import time

from . import config, profiles, slack_reader
from .notion_api import Notion, NotionError, NotionUnauthorized
from .notion_auth import Auth
from .slack_blocks import plain

log = logging.getLogger(__name__)
_options = {}
_lock = threading.Lock()


def account():
    return Auth(config.RUNTIME_DIR, config.notion_tokens())


def databases(owner, channel):
    if not (config.RUNTIME_DIR / "notion" / "bindings.sqlite3").exists():
        return {}
    return {b.key: {"name": b.name, "write": b.write, "kind": b.kind} for b in account().bindings(owner, channel)}


def research_channel(client, owner, channel):
    if owner not in config.ALLOWED_USER_IDS:
        raise ValueError("利用者を確認できません。")
    info = slack_reader.member_channel(client, channel)
    if not info or info.get("is_ext_shared") is not False:
        raise ValueError("このチャンネルでは Notion を利用できません。")
    profile = profiles.from_info(info)
    if not profile or profile.name != "research" or not profile.guard:
        raise ValueError("研究チャンネルで設定してください。")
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


def menu(client, owner, channel, cursor=None, *, kind="database"):
    """候補は本人だけに表示し、接続先と操作は Bot に短時間だけ保持する。"""
    research_channel(client, owner, channel)
    if kind not in ("database", "page"):
        raise ValueError("データベースか親ページを選んでください。")
    auth = account()
    version = auth.version(owner)
    if not version:
        return _setup(client, owner, channel)
    parent = kind == "page"
    try:
        api = Notion(auth.access_token(owner, version=version))
        listing = api.parents(cursor) if parent else api.sources(cursor)
    except NotionUnauthorized:
        return _setup(client, owner, channel, invalid=True)
    except NotionError as exc:
        text = str(exc)
        return _ephemeral(client, owner, channel, text, [
            plain(text), {"type": "actions", "elements": [_check_button(owner, channel)]},
        ])
    current = [b for b in auth.bindings(owner, channel) if b.kind == kind]
    target = "親ページ" if parent else "データベース"
    title = f"Notion に接続できました。このチャンネルで使う{target}を選んでください。"
    notice = "\n権限を変えた場合、以前の連携を使う予定は再設定してください。" if current else ""
    blocks = [plain(title + "\nこの画面は本人だけに表示されます。回答はチャンネルの参加者にも見えます。" + notice)]
    now = time.monotonic()
    choices = {}

    def option(action, source=None, value=None):
        token = secrets.token_hex(16)
        choices[token] = (now + 600, owner, channel, action, version, kind, source, value)
        return token

    def select(action, label, items):
        options = [{"text": _label(name[:75]), "value": option(action, source, value)}
                   for name, source, value in items]
        if not options:
            return
        element = {"type": "static_select", "action_id": action, "placeholder": _label(label), "options": options}
        if action == "notion_write":
            detail = "親ページの直下だけが対象です。" if parent else "既存の項目の更新はその都度確認します。"
            element["confirm"] = {
                "title": _label("今後のページ追加を許可しますか？"),
                "text": _label(f"このチャンネルでのあなたの依頼で、選んだ{target}に毎回の確認なしで"
                               f"ページを追加できます。{detail}"),
                "confirm": _label("許可する"), "deny": _label("戻る"),
            }
        blocks.append({"type": "actions", "elements": [element]})

    entries = [(row["title"][:61] + " · " + row["id"][-8:], row["id"], row["title"]) for row in listing["items"]]
    if not entries:
        blocks.append(plain(f"この一覧に{target}はありません。次の候補を確認してください。" if listing.get("next_cursor")
                            else f"{target}が見つかりません。Notion の「•••」→「接続を追加」で共有し、もう一度確認してください。"))
    select("notion_read", "閲覧のみで連携", entries)
    select("notion_write", "閲覧とページの追加を許可して連携", entries)
    navigation = []
    if not entries and not listing.get("next_cursor"):
        navigation.append({"type": "button", "action_id": "notion_more", "text": _label("再読み込み"),
                           "value": option("notion_more")})
    if listing.get("next_cursor"):
        navigation.append({"type": "button", "action_id": "notion_more", "text": _label("次の候補"),
                           "value": option("notion_more", value=listing["next_cursor"])})
    navigation.append({"type": "button", "action_id": "notion_switch",
                       "text": _label("データベースを選ぶ" if parent else "親ページを選ぶ"),
                       "value": option("notion_switch")})
    blocks.append({"type": "actions", "elements": navigation})
    select("notion_remove", f"このチャンネルの{target}連携を外す", [
        (("閲覧・追加" if b.write else "閲覧") + "　" + b.name[:50] + " · " + b.source_id[-8:], b.source_id, b.key)
        for b in current[:100]
    ])
    with _lock:
        for key in [k for k, v in _options.items() if v[0] <= now or v[1:3] == (owner, channel)]:
            del _options[key]
        _options.update(choices)
    _ephemeral(client, owner, channel, title, blocks)


def select_database(client, body):
    owner, channel = body["user"]["id"], body["channel"]["id"]
    action = body["actions"][0]
    if action["action_id"] == "notion_check":
        if action.get("value") == f"{owner}:{channel}":
            return menu(client, owner, channel)
        return
    key = action.get("value") or (action.get("selected_option") or {}).get("value")
    with _lock:
        choice = _options.get(key)
        if not choice or choice[1:4] != (owner, channel, action["action_id"]):
            return
        expires, _, _, operation, version, kind, source, value = choice
        # 同じ保存先の古い選択肢は失効させる。画面の移動時は全候補を入れ替える。
        for token, item in list(_options.items()):
            if item[1:3] == (owner, channel) and (source is None or item[6] == source):
                del _options[token]
    try:
        research_channel(client, owner, channel)
        auth = account()
        if time.monotonic() >= expires or auth.version(owner) != version:
            text = "選択の期限が切れました。Notion の連携をもう一度開いてください。"
        elif operation == "notion_more":
            return menu(client, owner, channel, value, kind=kind)
        elif operation == "notion_switch":
            return menu(client, owner, channel, kind="database" if kind == "page" else "page")
        elif operation == "notion_remove":
            text = "連携を外しました。" if auth.unbind(owner, channel, value) else "連携は解除済みです。"
        else:
            write = operation == "notion_write"
            api = Notion(auth.access_token(owner, version=version))
            target = api.parent(source) if kind == "page" else api.schema(source)
            if target["id"] != source or target["title"] != value:
                raise ValueError("Notion の連携先が変わりました。")
            binding = auth.bind(owner, channel, source, value, write, version=version, kind=kind)
            text = f"✅ {binding.name}　" + ("閲覧・追加" if write else "閲覧のみ")
    except Exception as exc:
        log.warning("Notion selection failed (%s)", type(exc).__name__)
        text = "連携を確認できません。Notion の共有設定を確認してから連携を開き直してください。"
    _ephemeral(client, owner, channel, text)


def resolve(owner, channel, key, *, write=False):
    """会話の開始後でも、権限を外した接続や再設定前のキーは使わない。"""
    auth = account()
    version = auth.version(owner)
    if version:
        for binding in auth.bindings(owner, channel):
            if binding.key == key and (not write or binding.write):
                return Notion(auth.access_token(owner, version=version)), binding
    raise ValueError("このチャンネルで Notion の連携先と権限を確認してください。")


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
    research_channel(client, owner, channel)
    resolve(owner, channel, key, write=True)
    if current and not current():
        raise ValueError("予定や作業場が変更されました。")


def tool(client, owner, channel, name, args, *, scheduled=None, current=None):
    if name == "manage_notion" and scheduled is None:
        menu(client, owner, channel)
        return "設定は本人だけに表示しました。選択後、次の依頼から使えます。"
    if name not in ("notion_schema", "search_notion", "read_notion", "add_notion_page"):
        raise ValueError("許可されていない操作です。")
    research_channel(client, owner, channel)
    args = dict(args)
    key = args.pop("database")
    if scheduled is not None and (scheduled not in ("read:" + key, "add:" + key) or (
            name == "add_notion_page" and scheduled != "add:" + key)):
        raise ValueError("登録した予定の範囲外です。")
    api, binding = resolve(owner, channel, key, write=name == "add_notion_page")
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
    research_channel(client, owner, channel)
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
