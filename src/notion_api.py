"""Notion のデータソースか親ページを1件ずつ扱う。接続先と API パスは Bot が決める。"""

import http.client
import json
import math
import re
import threading
from contextlib import closing
from datetime import date
from urllib.parse import urlencode, urlsplit
from uuid import UUID

_VERSION = "2026-12-01"
_MAX_RESPONSE = 2 * 1024 * 1024
_TEXT = {"title", "rich_text", "url"}
_TYPES = _TEXT | {"number", "checkbox", "select", "multi_select", "date"}
_REGULAR = {"workspace", "page_id", "block_id"}
# 同じ Bot の対話と定期実行が、同じ未登録の論文を同時に見つけても追加は1件。
_create_lock = threading.Lock()


class NotionError(ValueError):
    """相手のエラー本文や認証情報を含まない案内。"""


class NotionUnauthorized(NotionError):
    """Notion が明示的に認証を拒否した。"""


class NotionTemporaryError(NotionError):
    """通信障害や利用制限で共有状況を確認できない。書き込みは自動再試行しない。"""


def _id(value):
    if isinstance(value, str) and len(value) in (32, 36):
        try:
            uid = UUID(value)
            if value.lower() in (str(uid), uid.hex):
                return str(uid)
        except ValueError:
            pass
    raise NotionError("Notion の ID を確認してください。")


def _text(parts):
    return "".join(part.get("plain_text", "") for part in parts)


def _removed(row):
    return row.get("in_trash") or row.get("is_archived")


def _source(row, expected=None):
    uid = _id(row.get("id"))
    if row.get("object") != "data_source" or _removed(row) or expected and uid != expected:
        raise NotionError("選択した Notion データベースを確認できません。")
    info = {"id": uid, "title": _text(row.get("title") or []).strip()[:120] or f"無題（{uid[:8]}）"}
    # データソースの ID と、利用者が開ける親データベースの ID は別。
    parent = row.get("parent") or {}
    if parent.get("type") == "database_id":
        info["database_url"] = _link(_id(parent.get("database_id")))["url"]
    return info


def _columns(row):
    columns = row.get("properties")
    if not isinstance(columns, dict):
        raise NotionError("Notion の列を確認できません。")
    fields = {k: v for k, v in columns.items() if v["type"] in _TYPES}
    title = next((k for k, v in fields.items() if v["type"] == "title"), None)
    if not title:
        raise NotionError("Notion のタイトル列を確認できません。")
    return title, fields


def _schema(fields):
    return {
        "properties": {k: v["type"] for k, v in fields.items()},
        "options": {k: [o["name"] for o in v[v["type"]]["options"]]
                    for k, v in fields.items() if v["type"] in ("select", "multi_select")},
    }


def _link(uid):
    return {"id": uid, "url": "https://www.notion.so/" + UUID(uid).hex}


def _page(row, source=None, expected=None, *, kind="data_source_id"):
    parent = row.get("parent", {})
    uid = _id(row.get("id"))
    if (row.get("object") != "page" or expected and uid != expected
            or (source is None and parent.get("type") not in _REGULAR)
            or (source is not None and (parent.get("type") != kind or _id(parent.get(kind)) != source))):
        raise NotionError("このページは指定した Notion の範囲で確認できません。")
    if _removed(row):
        location = "ゴミ箱" if row.get("in_trash") else "アーカイブ"
        raise NotionError(f"該当するページが{location}にあります。必要なら Notion で復元してください。")
    return _link(uid)


def _cursor(value):
    if value is None:
        return {}
    if not isinstance(value, str) or not value.isprintable() or not 1 <= len(value) <= 1024:
        raise NotionError("Notion の続きの位置を確認してください。")
    return {"start_cursor": value}


def _listing(data, items, truncated=False):
    cursor = data.get("next_cursor")
    if data.get("has_more") or (data.get("request_status") or {}).get("type") == "incomplete":
        truncated = True
    _cursor(cursor)
    return {"items": items, "next_cursor": cursor, "truncated": bool(cursor or truncated)}


def _duplicates_checked(data):
    if (data.get("request_status") or {}).get("type") == "incomplete":
        raise NotionError("Notion の重複確認が完了しませんでした。")
    return data.get("has_more") is False and not data.get("next_cursor")


def _plain(prop):
    kind = prop["type"]
    value = prop.get(kind)
    if value is None:
        return None
    if kind in ("title", "rich_text"):
        return _text(value)
    if kind == "select":
        return value["name"]
    if kind == "multi_select":
        return [option["name"] for option in value]
    if kind == "date":
        if value.get("end") is not None:
            return {"start": value["start"], "end": value["end"]}
        return value["start"]
    return value


def _title(fields):
    return next((_plain(p) for p in fields.values() if p["type"] == "title"), "") or ""


def _parent(row, expected=None):
    return {**_page(row, expected=expected), "title": _title(row["properties"])[:120] or "無題"}


def _query(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 240:
        raise NotionError("Notion の検索語を指定してください。")
    return value.strip()


def _search_size(query):
    # 一覧は1回で返る。本文検索は行ごとに API を呼ぶため少数ずつ調べる。
    return 25 if query is None else 5


def _rich(value):
    return [{"type": "text", "text": {"content": value}}]


def _markdown(body):
    if not isinstance(body, str) or len(body) > 8000:
        raise NotionError("Notion の本文は8,000文字以内で指定してください。")
    if not body:
        return {}
    # Notion の XML タグは別ページや同期ブロックも変更できるため、通常の Markdown だけを受け付ける。
    if re.search(r"<[a-zA-Z/!?][^>]*>|!\[|\[\^|^\s*\[[^\n]+\]:", body, re.MULTILINE):
        raise NotionError("本文には見出し、箇条書き、表、通常のリンクを使ってください。")
    for link in re.findall(r"\]\(([^)\n]*)", body):
        if not re.fullmatch(r"https?://[^\s<>]+", link):
            raise NotionError("本文のリンクには HTTP または HTTPS の URL を指定してください。")
    return {"markdown": body, "markdown_version": "v2"}


def _encode(field, value):
    kind = field.get("type")
    if kind in _TEXT and isinstance(value, str) and value.strip() and len(value) <= 2000:
        if kind != "url":
            return {kind: _rich(value)}
        try:
            url = urlsplit(value)
            if url.scheme in ("http", "https") and url.hostname and not url.username and not url.password:
                return {"url": value}
        except ValueError:
            pass
    if kind == "checkbox" and type(value) is bool:
        return {kind: value}
    if kind == "number" and type(value) in (int, float) and abs(value) < 1e308 and math.isfinite(value):
        return {kind: value}
    if kind == "date":
        try:
            if isinstance(value, str):
                return {"date": {"start": date.fromisoformat(value).isoformat()}}
            if isinstance(value, dict) and value.keys() == {"start", "end"}:
                start = date.fromisoformat(value["start"])
                end = date.fromisoformat(value["end"])
                period = {"start": start.isoformat(), "end": end.isoformat()}
                if start <= end and period == value:
                    return {"date": period}
        except (TypeError, ValueError):
            pass
        raise NotionError("日付は YYYY-MM-DD 形式で指定し、期間の終了日は開始日以降にしてください。")
    if kind in ("select", "multi_select"):
        # 名前を直接書くと Notion が新しい選択肢を追加するため、既存の ID で指定する。
        ids = {opt["name"]: opt["id"] for opt in field[kind]["options"]}
        values = [value] if kind == "select" else value
        if isinstance(values, list) and 1 <= len(values) <= 100 and all(isinstance(v, str) and v in ids for v in values):
            selected = [{"id": ids[v]} for v in values]
            return {kind: selected[0] if kind == "select" else selected}
    raise NotionError("Notion の列名、型、選択肢を確認してください。")


def _properties(fields, values):
    if not isinstance(values, dict) or not values or len(values) > 100:
        raise NotionError("Notion に記入する列を指定してください。")
    return {key: _encode(fields.get(key, {}), value) for key, value in values.items()}


class Notion:
    def __init__(self, token):
        if not isinstance(token, str) or not token or not token.isascii() or not token.isprintable():
            raise NotionError("Notion への接続を確認してください。")
        self._token = token
        self.before_write = None

    def _request(self, method, path, body=None):
        if self.before_write and (method == "PATCH" or (method == "POST" and path == "pages")):
            self.before_write()
        headers = {"Authorization": f"Bearer {self._token}", "Notion-Version": _VERSION,
                   "Content-Type": "application/json"}
        uncertain = "Notion の応答を確認できませんでした。操作結果を Notion で確認してください。"
        try:
            content = json.dumps(body, allow_nan=False).encode() if body is not None else None
            with closing(http.client.HTTPSConnection("api.notion.com", timeout=8)) as conn:
                conn.request(method, "/v1/" + path, body=content, headers=headers)
                response = conn.getresponse()
                if response.status == 401:
                    raise NotionUnauthorized("Notion の接続を再確認してください。")
                if response.status in (403, 404):
                    raise NotionError("Notion の共有範囲と権限を確認してください。")
                if response.status in (429, 529):
                    raise NotionTemporaryError("Notion の利用制限中です。時間をおいて確認してください。")
                if response.status == 408 or 500 <= response.status < 600:
                    raise NotionTemporaryError(uncertain)
                if 200 <= response.status < 300:
                    raw = response.read(_MAX_RESPONSE + 1)
                    if len(raw) <= _MAX_RESPONSE and isinstance(data := json.loads(raw), dict):
                        return data
        except NotionError:
            raise
        except (OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError):
            raise NotionTemporaryError(uncertain) from None
        except (ValueError, RecursionError):
            pass
        # 書き込みの成否が不明なら、同じ書き込みを自動では繰り返さない。
        raise NotionError(uncertain)

    def targets(self, kind, cursor=None, *, query=None):
        """共有されたデータベースか親ページを探す。DB の各行は親ページ候補から外す。"""
        if kind not in ("database", "page"):
            raise NotionError("Notion の保存先を確認してください。")
        obj = "data_source" if kind == "database" else "page"
        body = {"filter": {"property": "object", "value": obj}, "page_size": 25, **_cursor(cursor)}
        if query is not None:
            body["query"] = _query(query)
        data = self._request("POST", "search", body)
        active = (row for row in data["results"] if not _removed(row))
        if kind == "database":
            items = [_source(row) for row in active]
        else:
            items = [_parent(row) for row in active if row.get("parent", {}).get("type") in _REGULAR]
        listing = _listing(data, items)
        # 題名で1件に絞れたら検索応答の列を再利用する。一覧や同名候補には全列を付けない。
        if (kind == "database" and query and not cursor and not listing["truncated"]
                and items and len(data["results"]) == 1):
            try:
                title, fields = _columns(data["results"][0])
                schema = {"title_property": title, **_schema(fields)}
                # 保存先を選ぶだけの検索で、大量の選択肢までモデルに渡さない。
                if len(json.dumps(schema["options"], ensure_ascii=False).encode()) > 16 * 1024:
                    del schema["options"]
                    schema["hint"] = ("選択肢が多いため一覧を省略しました。必要なときは "
                                      "find_notion_targets に database だけを指定してください。")
                items[0]["schema"] = schema
            except (KeyError, TypeError, NotionError):
                # 検索応答に列や選択肢が揃わないときは、キーで個別に確認できる。
                pass
        return listing

    def parent(self, page):
        page = _id(page)
        return _parent(self._request("GET", f"pages/{page}"), page)

    def _children(self, source, cursor, size):
        params = urlencode({"page_size": size, **_cursor(cursor)})
        data = self._request("GET", f"blocks/{source}/children?{params}")
        pages = []
        for block in data["results"]:
            if block.get("type") != "child_page" or _removed(block):
                continue
            parent = block.get("parent", {})
            if (block.get("object") != "block" or parent.get("type") != "page_id"
                    or _id(parent.get("page_id")) != source):
                raise NotionError("子ページの所属を確認できません。")
            pages.append({**_link(_id(block["id"])), "title": block["child_page"]["title"]})
        return data, pages

    def _fields(self, source):
        row = self._request("GET", f"data_sources/{source}")
        info = _source(row, source)
        title, fields = _columns(row)
        return {**info, "title_property": title}, fields

    def schema(self, source):
        info, fields = self._fields(_id(source))
        return info | _schema(fields)

    def _body(self, page):
        data = self._request("GET", f"pages/{page}/markdown")
        if data.get("object") != "page_markdown" or _id(data.get("id")) != page:
            raise NotionError("Notion の本文を確認できません。")
        text = data["markdown"]
        return text, bool(data.get("truncated") or data.get("unknown_block_ids") or "<unknown " in text)

    def search(self, source, query=None, cursor=None):
        """一覧は行の情報だけを使い、キーワード検索のときだけ本文を取得する。"""
        source = _id(source)
        data = self._request("POST", f"data_sources/{source}/query", {
            "result_type": "page", "page_size": _search_size(query), **_cursor(cursor),
            "sorts": [{"timestamp": "last_edited_time", "direction": "descending"}],
        })
        pages = []
        for row in data["results"]:
            props = row["properties"]
            dates = {key: _plain(field) for key, field in props.items() if field["type"] == "date"}
            pages.append({**_page(row, source), "title": _title(props), "dates": dates})
        return self._matches(query, data, pages)

    def search_children(self, source, query=None, cursor=None):
        """選択した親ページの直下にある子ページのみを対象にする。"""
        source = self.parent(source)["id"]
        data, pages = self._children(source, cursor, _search_size(query))
        return self._matches(query, data, pages)

    def _matches(self, query, data, pages):
        if query is not None:
            query = _query(query).casefold()
        items, truncated = [], False
        for page in pages:
            title = page["title"]
            if query is not None:
                text, partial = self._body(page["id"])
                truncated |= partial
                index = text.casefold().find(query)
                if index < 0 and query not in title.casefold():
                    continue
                start = max(0, index - 100)
                page["snippet"] = text[start:start + 400]
            truncated |= len(title) > 240
            items.append({**page, "title": title[:240]})
        return _listing(data, items, truncated)

    def read(self, source, page):
        return self._content(_id(source), _id(page), kind="data_source_id")

    def read_child(self, source, page):
        """指定先の親ページ自身または直下の子ページを読む。孫やリンク先をたどらない。"""
        source, page = _id(source), _id(page)
        parent = self.parent(source)["id"] if page != source else None
        return self._content(parent, page, kind="page_id")

    def _content(self, parent, page, *, kind):
        row = self._request("GET", f"pages/{page}")
        item = _page(row, parent, page, kind=kind)
        text, partial = self._body(page)
        title = _title(row["properties"])
        properties = {}
        budget = 16000
        for key, field in row["properties"].items():
            if field["type"] not in _TYPES:
                continue
            value = _plain(field)
            size = len(key) + len(json.dumps(value, ensure_ascii=False))
            if size > budget:
                partial = True
                continue
            budget -= size
            properties[key] = value
        return {**item, "title": title[:240], "properties": properties, "text": text[:16000],
                "truncated": partial or len(text) > 16000 or len(title) > 240}

    def create(self, source, properties, body="", *, unique_by=None):
        """指定列の完全一致で重複を調べる。既存のページは更新しない。"""
        source = _id(source)
        info, fields = self._fields(source)
        props = _properties(fields, properties)
        unique = info["title_property"] if unique_by is None else unique_by
        if (info["title_property"] not in props or not isinstance(unique, str) or unique not in props
                or fields[unique]["type"] not in _TEXT):
            raise NotionError("タイトルと重複確認用の列に文字列か URL を指定してください。")
        payload = {"parent": {"type": "data_source_id", "data_source_id": source}, "properties": props,
                   **_markdown(body)}
        with _create_lock:
            data = self._request("POST", f"data_sources/{source}/query", {
                "page_size": 1, "result_type": "page", "archive_status": "all",
                "filter": {"property": unique, fields[unique]["type"]: {"equals": properties[unique]}},
            })
            if data["results"]:
                return {**_page(data["results"][0], source), "created": False}
            if not _duplicates_checked(data):
                raise NotionError("Notion の重複確認が完了しませんでした。")
            return {**_page(self._request("POST", "pages", payload), source), "created": True}

    def create_child(self, source, title, body=""):
        """親ページ直下で同名のページを確認できたら、重複させずそのリンクを返す。"""
        source = _id(source)
        props = _encode({"type": "title"}, title)
        payload = {"parent": {"type": "page_id", "page_id": source}, "properties": {"title": props},
                   **_markdown(body)}
        with _create_lock:
            self.parent(source)
            cursor = None
            for _ in range(5):
                data, pages = self._children(source, cursor, 100)
                for item in pages:
                    if item["title"].strip().casefold() == title.strip().casefold():
                        return {"id": item["id"], "url": item["url"], "created": False}
                cursor = data.get("next_cursor")
                if _duplicates_checked(data):
                    row = self._request("POST", "pages", payload)
                    return {**_page(row, source, kind="page_id"), "created": True}
                if not cursor:
                    break
            raise NotionError("親ページ直下で同名ページの有無を確認できませんでした。")

    def update(self, source, page, properties):
        """指定先に属するページの確認済みの列だけを更新する。"""
        source, page = _id(source), _id(page)
        _, fields = self._fields(source)
        props = _properties(fields, properties)
        _page(self._request("GET", f"pages/{page}"), source, page)
        return _page(self._request("PATCH", f"pages/{page}", {"properties": props}), source, page)
