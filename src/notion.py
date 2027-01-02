"""本人の Notion 接続で保存先を探す。定期実行には承認された保存先だけを渡す。"""

import json
import logging
import shlex
import sqlite3
import sys
import threading
import unicodedata
from collections import Counter

from . import config, profiles, slack_reader
from .notion_api import Notion, NotionError, NotionTemporaryError, NotionUnauthorized, _encode
from .notion_auth import Auth
from .slack_blocks import labeled


# ツールから指定できるのはこの4操作だけ。既存のページの更新は承認カードを通す。
_METHODS = {
    "find_notion_targets": {"database": "schema", "page": "parent"},
    "search_notion": {"database": "search", "page": "search_children"},
    "read_notion": {"database": "read", "page": "read_child"},
    "add_notion_page": {"database": "create", "page": "create_child"},
}


_account_lock = threading.Lock()
_account = None


def account(*, optional_for=None):
    """鍵が変わったときだけ接続先を初期化する。権限と鍵の照合は操作のたびに行う。"""
    global _account
    with _account_lock:
        tokens = config.notion_tokens()
        path = config.RUNTIME_DIR / "notion" / "bindings.sqlite3"
        if not path.exists():
            _account = None
            if optional_for and optional_for not in tokens:
                return None
        if _account is None or not _account.matches(path, tokens):
            _account = Auth(config.RUNTIME_DIR, tokens)
        return _account


def connection(owner):
    auth = account(optional_for=owner)
    return auth.version(owner) if auth else None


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


def _connection_status(token):
    """保存先や API の応答本文をモデルに渡さず、確認できた範囲だけを返す。"""
    if not token:
        return {"status": "not_configured"}
    try:
        api = Notion(token)
        for kind in ("database", "page"):
            listing = api.targets(kind)
            if listing["items"]:
                return {"status": "connected"}
            if listing.get("truncated") or listing.get("next_cursor"):
                return {"status": "connected", "hint": "保存先の有無は未確認です。"}
        return {"status": "connected", "shared": False,
                "hint": "対象ページの「•••」→「接続を追加」で Research Agent と共有できます。"}
    except NotionUnauthorized:
        return {"status": "invalid_key"}
    except NotionTemporaryError:
        return {"status": "temporarily_unavailable", "hint": "時間をおいて再確認できます。"}
    except NotionError:
        return {"status": "unverified", "hint": "Notion の読み取り権限と共有範囲を確認してください。"}


def _check_connection(client, owner, channel, current, *, setup=False):
    profile = checked_channel(client, owner, channel)
    version, token = account().credentials(owner)
    if version and current and not current(profile):
        raise NotionError("作業場か接続が変わりました。改めて確認してください。")
    result = _connection_status(token)
    if connection(owner) != version:
        raise NotionError("Notion の接続が変わりました。改めて確認してください。")
    if result["status"] in ("not_configured", "invalid_key"):
        result["hint"] = ("https://app.notion.com/developers/connections で内部接続の読み取り権限を確認し、"
                          "対象ページを共有します。Configuration → Show のキーはサーバーの端末で登録します。")
        if setup:
            # 実行環境のパスと本人の Slack ID は、チャンネルやモデルに渡さない。
            command = shlex.join([sys.executable, "-I", "-m", "src.setup_notion", owner])
            text = (f"Bot のサーバーで次のコマンドを実行してください。\n```{command}```\n"
                    "Notion のキーは端末で入力を求められたときだけ貼り付けてください。")
            client.chat_postEphemeral(user=owner, channel=channel, text=text)
            result["setup_sent"] = True
    return json.dumps(result, ensure_ascii=False)


def _find(owner, channel, kind, query=None, cursor=None):
    if kind == "page" and query is None:
        raise NotionError("親ページの検索にはタイトルの一部を指定してください。")
    version, token = account().credentials(owner)
    listing = Notion(token).targets(kind, cursor, query=query)
    if kind == "database" and query and not cursor and not listing["items"] and not listing.get("truncated"):
        listing = {**listing, "hint": "query を省くと共有済み DB の一覧を取得できます。"}
    # 検索中のキー交換を反映し、古い接続の結果は保存先にも応答にも使わない。
    items = account().discover(owner, channel, listing["items"], kind=kind, version=version)
    titles = Counter(item["title"] for item in items)
    if len(titles) < len(items):
        listing["hint"] = ("database は内部キーです。リンクには Notion が返した URL を使います。"
                           "同名で列や用途でも区別できなければ、使う方のリンクを本人に尋ねます。")
    for item in items:
        if titles[item["title"]] == 1:
            item.pop("database_url" if kind == "database" else "url", None)
    return json.dumps({**listing, "items": items}, ensure_ascii=False)


def _remember(owner, channel, key):
    # 履歴だけの障害で、成功済みの操作を失敗として再実行させない。
    try:
        account().remember(owner, channel, key)
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).warning("Notion の保存先の利用履歴を記録できませんでした。")


def grant(owner, channel, value, *, verify=False):
    action, _, key = value.partition(":")
    if action not in ("read", "add"):
        raise ValueError("Notion の操作を確認してください。")
    token, binding = account().authorize(owner, channel, key, write=action == "add")
    if verify:
        # 準備後に Notion 側で共有を解除された場合も、配信前に検知する。
        _call(Notion(token), binding, "find_notion_targets", {})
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
        return account().authorize(owner, channel, key, write=write)

    def before_write():
        check()
        if consume and not consume():
            raise NotionError("確認カードが変わりました。最新のカードを確認してください。")

    token, binding = check()
    api = Notion(token)
    if write:
        api.before_write = before_write
    return api, binding


def tool(client, owner, channel, name, args, *, scheduled=None, current=None):
    if name == "manage_notion" and scheduled is None:
        return _check_connection(client, owner, channel, current, **args)
    if name == "find_notion_targets" and args.keys() != {"database"}:
        if scheduled is not None or "database" in args or "kind" not in args:
            raise NotionError("保存先の検索には kind、列や親ページの確認には database だけを指定してください。")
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
    _, binding = account().authorize(owner, channel, args["database"], write=True)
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
