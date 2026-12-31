"""個人メモと研究室の共有事項を、本人だけの Slack 画面から管理する。"""

import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import config, memory, slack_delivery
from .slack_blocks import actions, plain

log = logging.getLogger(__name__)
_LABEL = {"note": "自分だけのメモ", "nickname": "呼び名", "preference": "返信の好み", "shared": "研究室の共有事項"}
_PAGE = 6  # 変更前後を含む共有案でも、操作ボタンと合わせて Slack の50ブロック以内。
_buttons = OrderedDict()
_lock = threading.Lock()
_STALE = "内容か権限が変わったか、画面の有効期限が切れました。「何を覚えてる？」で開き直してください。"


@dataclass(frozen=True)
class _View:
    owner: str
    channel: str
    team: str
    scope: str
    thread: str
    admin: bool

    def post(self, client, *blocks):
        return slack_delivery.without_retries(client).chat_postEphemeral(
            user=self.owner, channel=self.channel, thread_ts=self.thread or None,
            text="メモリー（本人用）", blocks=list(blocks))

    def token(self, choices, item=None, page=0):
        # Slack には本文や共有先を含めず、既存の項目は使用時に版と権限を再照合する。
        if item and item.get("id"):
            item = {k: item[k] for k in ("id", "version", "replacement") if k in item}
        token = secrets.token_urlsafe(24)
        with _lock:
            now = time.monotonic()
            while _buttons and (len(_buttons) >= 2000 or next(iter(_buttons.values()))[0] < now):
                _buttons.popitem(last=False)
            _buttons[token] = (now + 1800, self, choices, item, page)
        return token

    def buttons(self, choices, item=None, page=0):
        return actions("memory", self.token([key for key, _ in choices], item, page), choices)


def _open(client, owner, channel, thread=""):
    store, team, scope = memory.access(client, owner, channel)
    return _View(owner, channel, team, scope, thread, owner in memory.admins()), store


def _check(client, view, store, item):
    """共有する文の出所と各宛先を、依頼者と承認者の両方から確認する。"""
    source, original = item["source"].split(":", 1)
    places = {(source, original), *item["targets"].items()}
    if item.get("replaces"):
        before = store.get(view.team, view.owner, item["replaces"], admin=view.admin)
        if not before or before["version"] != item["base_version"]:
            raise ValueError
        places.update(before["targets"].items())
        item["before"] = before
    for user in {view.owner, item["owner"]}:
        for channel, expected in places:
            _, team, scope = memory.access(client, user, channel)
            if (team, scope) != (view.team, expected):
                raise ValueError
    # 複数の共有先を照会する間に、申請者が内容の変更や取り消しを行うことがある。
    current = store.get(view.team, view.owner, item["id"], admin=view.admin)
    if not current or current["version"] != item["version"]:
        raise ValueError


def _date(expires):
    return (datetime.fromtimestamp(expires - 1, ZoneInfo(config.SCHEDULE_TIMEZONE)).date().isoformat()
            if expires else "")


def _describe(item):
    label = _LABEL[item["kind"]]
    if item["kind"] in ("nickname", "preference"):
        label += "（このチャンネル）" if item["targets"] else "（全研究）"
    if item["status"] == "suggested":
        label += "の提案（未保存）"
    elif item["status"] == "pending":
        label += "（承認待ち）"
    if item.get("expires"):
        label += "　" + _date(item["expires"]) + "まで"
    return label


def _review(view, item):
    # Slack のリンク書式に入れるのは、参加確認済みの ID だけ。共有文は plain_text を使う。
    source = item["source"].split(":", 1)[0]

    def details(entry, heading):
        address = "、".join(f"<#{channel}>" for channel in entry["targets"])
        return [plain(heading + _describe(entry) + "\n" + entry["text"]),
                {"type": "section", "text": {"type": "mrkdwn", "text": f"共有先\n{address}"}}]

    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text":
               f"依頼者　<@{item['owner']}>\n依頼元　<#{source}>"}}]
    if previous := item.get("before"):
        blocks.extend(details(previous, "これまで\n"))
    return [*blocks, *details(item, "これから\n" if previous else ""),
            plain("共有先の現在と将来の参加者への回答に使います。"),
            view.buttons([("approve", "この内容で共有"), ("reject", "却下")], item)]


def _notify(client, item):
    # 一時通知が届かなくても、管理チャンネルのメモリー一覧から再確認できる。
    for admin in memory.admins():
        try:
            view, store = _open(client, admin, memory.admin_channel())
            if view.team == item["team"]:
                _check(client, view, store, item)
                view.post(client, *_review(view, item))
        except Exception as exc:
            log.warning("共有案を管理者に表示できませんでした (%s)", type(exc).__name__)


def _rows(client, view, store):
    target = {view.channel: view.scope}
    mine = store.own(view.team, view.owner)
    rows = [i for i in mine if i["kind"] != "shared" and (not i["targets"] or i["targets"] == target)]
    rows += store.shared(view.team, view.channel, view.scope)
    if view.admin and view.channel == memory.admin_channel():
        for item in store.pending(view.team):
            try:
                _check(client, view, store, item)
            except ValueError:
                continue
            rows.append(item)
    else:
        rows += [i for i in mine if i["status"] == "pending" and i["source"] == f"{view.channel}:{view.scope}"]
    return rows


def _row(view, item):
    if item["status"] == "pending" and view.admin and view.channel == memory.admin_channel():
        return _review(view, item)
    blocks = [plain(_describe(item) + "\n" + item["text"])]
    if item["status"] == "suggested":
        choices = [("save", "このチャンネルで使う"), ("edit", "変更して保存"), ("forget", "見送る")]
    elif item["kind"] == "shared":
        if item["owner"] != view.owner and not view.admin:
            return blocks
        stop = "申請を取り消す" if item["status"] == "pending" else "すべての共有を停止"
        choices = [("edit", "内容・共有先を変更"), ("forget", stop)]
    else:
        choices = [("edit", "変更"), ("forget", "忘れる")]
    block = view.buttons(choices, item)
    if item["kind"] == "shared" and item["status"] == "active":
        block["elements"][-1]["confirm"] = {
            "title": _text("すべての共有先から削除しますか？"),
            "text": _text("一部だけ外す場合は「内容・共有先を変更」を選んでください。"),
            "confirm": _text("すべて停止"), "deny": _text("戻る")}
    return blocks + [block]


def _list(client, view, store, page=0, query=""):
    if query:
        rows = [i for i in store.own(view.team, view.owner)
                if i["kind"] == "note" and query.casefold() in i["text"].casefold()]
    else:
        rows = _rows(client, view, store)
    page = min(page, max(0, (len(rows) - 1) // _PAGE))
    title = f"「{query}」を含む自分だけのメモ" if query else "メモリー"
    blocks = [dict(plain(title), type="header")]
    for item in rows[page * _PAGE:(page + 1) * _PAGE]:
        blocks.extend(_row(view, item))
    if not rows:
        blocks.append(plain("該当するメモはありません。" if query else "ここで使えるメモリーはまだありません。"))
    if page:
        blocks.append(view.buttons([("page", "前へ")], {"query": query}, page=page - 1))
    if len(rows) > (page + 1) * _PAGE:
        blocks.append(view.buttons([("page", "次へ")], {"query": query}, page=page + 1))
    if query:
        return view.post(client, *blocks, view.buttons([("page", "一覧を開く")]))
    blocks += [plain("追加するものを選んでください。入力画面は本人だけに表示されます。"),
               view.buttons(list(_LABEL.items())), view.buttons([("markdown", "MEMORY.md を見る")], page=page)]
    view.post(client, *blocks)


def suggest(client, owner, channel, *, thread=""):
    """保存を勧めるのは次の会話で一度。後から一覧で判断できる。"""
    view, store = _open(client, owner, channel, thread)
    for item in store.own(view.team, owner):
        if (item["status"] == "suggested" and not item.get("seen")
                and item["targets"] == {channel: view.scope}):
            if view.post(client, *_row(view, item)).get("ok"):
                store.mark_seen(view.team, owner, item["id"], item["version"])
            break


def show(client, owner, channel, *, kind="list", text="", query="", thread="", ts=""):
    """親投稿だけのスレッドには Slack が一時返信を表示しないため、本人のチャンネル画面に出す。"""
    view, store = _open(client, owner, channel, "" if thread == ts else thread)
    kind = {"share": "shared", "private": "note", "suggestion": "preference"}.get(kind, kind)
    if kind not in _LABEL:
        return _list(client, view, store, query=query.strip())
    if len(text.strip()) > (60 if kind == "nickname" else 1000):
        text = ""
    draft = {"kind": kind, "text": text.strip(), "status": "draft",
             "targets": {channel: view.scope} if kind != "note" else {}}
    if kind == "nickname":
        for current in store.own(view.team, owner):
            if current["kind"] == kind and current["targets"] == draft["targets"]:
                if not draft["text"] or draft["text"] == current["text"]:
                    return view.post(client, *_row(view, current))
                draft.update(id=current["id"], version=current["version"], replacement=draft["text"])
    title = _describe(draft) + ("\n" + draft["text"] if draft["text"] else "")
    note = {"note": "個人用の入力欄で保存できます。元の投稿は参加者にも見えます。",
            "nickname": "このチャンネルであなたへの返信に使います。参加者にも見えます。",
            "shared": "公開する一文と共有先を確認してください。",
            "preference": "あなたの依頼にだけ使います。全研究への適用は変更画面で選べます。"}
    choices = [("edit", "入力・確認する")]
    if draft["text"] and kind in ("nickname", "preference"):
        choices.insert(0, ("save", "ここで使う"))
    return view.post(client, plain(title), plain(note[kind]), view.buttons(choices, draft))


def _text(value):
    return {"type": "plain_text", "text": value}


def _field(key, label, element, *, optional=False):
    return {"type": "input", "block_id": key, "optional": optional, "label": _text(label),
            "element": dict(element, action_id=key)}


def _editor(view, item):
    kind = item["kind"]
    editor = {"type": "plain_text_input", "max_length": 60 if kind == "nickname" else 1000,
              "multiline": kind == "note"}
    if item.get("text"):
        editor["initial_value"] = item["text"]
    fields = [_field("text", _LABEL[kind], editor)]
    submit = "保存する"
    if kind == "shared":
        submit = "この内容で共有" if view.admin else "管理者に申請"
        fields += [_field("channels", "共有するチャンネル", {
            "type": "multi_conversations_select", "initial_conversations": list(item.get("targets") or [view.channel]),
            "filter": {"include": ["public", "private"], "exclude_external_shared_channels": True}}),
            plain("管理者が確認した一文を、共有先の現在と将来の参加者への返信に使います。")]
        if item.get("status") == "active" and not view.admin:
            submit = "変更を確定"
            fields.append(plain("共有先を減らすだけならすぐに反映します。それ以外の変更は管理者に申請します。"))
    elif kind == "preference":
        options = [{"text": _text(label), "value": key}
                   for key, label in (("here", "このチャンネル"), ("all", "すべての研究"))]
        fields.append(_field("scope", "あなたの依頼に使う範囲", {
            "type": "radio_buttons", "options": options, "initial_option": options[0 if item.get("targets") else 1]}))
    elif kind == "nickname":
        fields.append(plain("このチャンネルであなただけに使う呼び名です。参加者にも見えます。"))
    else:
        fields.append(plain("本人用の画面だけで使います。チャンネルへの回答には含めません。"))
    picker = {"type": "datepicker"}
    if item.get("expires"):
        picker["initial_date"] = _date(item["expires"])
    fields.append(_field("expires", f"有効期限（{config.SCHEDULE_TIMEZONE}）", picker, optional=True))
    return {"type": "modal", "title": _text("メモリー"), "callback_id": "memory_submit",
            "private_metadata": view.token(["submit"], item), "submit": _text(submit), "blocks": fields}


def _save(client, view, store, item, values):
    kind = item["kind"]
    values = values or {}
    text = values["text"]["text"]["value"] if values else item["text"]
    expiry = values.get("expires", {}).get("expires", {}).get("selected_date")
    expires = 0 if values else item.get("expires", 0)
    if expiry:
        end = datetime.strptime(expiry, "%Y-%m-%d").replace(tzinfo=ZoneInfo(config.SCHEDULE_TIMEZONE))
        expires = int((end + timedelta(days=1)).timestamp())
    source = item.get("source", "")
    targets = {view.channel: view.scope}
    if kind == "shared":
        if not view.admin and not (memory.admins() and memory.admin_channel()):
            raise ValueError
        source = source or f"{view.channel}:{view.scope}"
        targets = {}
        for channel in set(values["channels"]["channels"]["selected_conversations"]):
            _, team, scope = memory.access(client, view.owner, channel)
            if team != view.team:
                raise ValueError
            if item.get("owner", view.owner) != view.owner:
                _, other_team, other_scope = memory.access(client, item["owner"], channel)
                if (other_team, other_scope) != (team, scope):
                    raise ValueError
            targets[channel] = scope
    elif kind == "note" or (kind == "preference" and values
                            and values["scope"]["scope"]["selected_option"]["value"] == "all"):
        targets = {}
    saved = store.save(view.team, view.owner, kind, text, targets=targets, source=source, expires=expires,
                       id=item.get("id"), version=item.get("version"), admin=view.admin)
    if saved["status"] == "pending":
        _notify(client, saved)
        return "管理者の確認待ちです。承認後に共有します。"
    if kind == "shared":
        return "選んだチャンネルで共有しています。"
    if kind == "note":
        return "本人だけのメモに保存しました。"
    return "このチャンネルで使います。" if targets else "すべての研究であなたの依頼に使います。"


def _resolve(client, view, data, *, deleting=False):
    current, store = _open(client, view.owner, view.channel, view.thread)
    if current != view:
        raise ValueError
    if data and "id" in data:
        item = store.get(view.team, view.owner, data["id"], admin=view.admin)
        if not item or item["version"] != data["version"]:
            raise ValueError
        if item["kind"] == "shared" and not (deleting and item["owner"] == view.owner):
            _check(client, view, store, item)
        if data.get("replacement"):
            item["text"] = data["replacement"]
        return store, item
    return store, data


def _modal(client, body, view, data, page, action):
    # trigger_id の期限は3秒。本文を出す前の Slack 参加状況の確認は、空の画面を開いた後に行う。
    modal = {"type": "modal", "title": _text("メモリー"), "blocks": [plain("確認中…")]}
    opened = client.views_open(trigger_id=body["trigger_id"], view=modal)
    try:
        store, item = _resolve(client, view, data)
        if action == "markdown":
            rows = _rows(client, view, store)
            heading = "# MEMORY.md" + (f"　{page + 1}ページ目" if len(rows) > _PAGE else "")
            modal["blocks"] = [plain(heading)] + [
                plain("## " + _describe(i) + "\n\n" + i["text"]) for i in rows[page * _PAGE:(page + 1) * _PAGE]]
            modal["blocks"].append(plain("研究の方針は AGENTS.md、測定値は実験ノートにあります。"))
        else:
            if action in _LABEL:
                item = {"kind": action, "targets": {view.channel: view.scope}}
            modal = _editor(view, item)
    except Exception as exc:
        log.warning("メモリーの入力画面を準備できませんでした (%s)", type(exc).__name__)
        modal["blocks"] = [plain(_STALE)]
    client.views_update(view_id=opened["view"]["id"], view=modal)


def _handle(client, body, token, action, values=None):
    with _lock:
        record = _buttons.get(token)
        if not record:
            return
        expires, view, choices, data, page = record
        if (action not in choices or body["user"]["id"] != view.owner
                or (body.get("team") or {}).get("id") != view.team
                or action != "submit" and body["channel"]["id"] != view.channel):
            return
        if action in ("submit", "save", "approve", "reject", "forget") or (action == "edit" and not data.get("id")):
            del _buttons[token]
    try:
        if time.monotonic() > expires:
            raise ValueError
        if action in _LABEL or action in ("edit", "markdown"):
            return _modal(client, body, view, data, page, action)
        store, item = _resolve(client, view, data, deleting=action == "forget")
        if action == "page":
            return _list(client, view, store, page, (item or {}).get("query", ""))
        if action in ("approve", "reject"):
            if not view.admin or view.channel != memory.admin_channel():
                raise ValueError
            store.decide(view.team, view.owner, item["id"], item["version"], action == "approve")
            message = "選んだチャンネルで共有しています。" if action == "approve" else "共有案を却下しました。"
        elif action == "forget":
            store.delete(view.team, view.owner, item["id"], item["version"], admin=view.admin)
            message = {"pending": "申請を取り消しました。", "suggested": "この案を見送りました。"}.get(
                item["status"], "削除しました。過去の Slack 投稿は残ります。")
        else:
            message = _save(client, view, store, item, values)
    except Exception as exc:
        log.warning("メモリーの操作を完了できませんでした (%s)", type(exc).__name__)
        message = _STALE
    view.post(client, plain(message))


def on_action(ack, body, client):
    ack()
    action = body["actions"][0]
    _handle(client, body, action["value"], action["action_id"].removeprefix("memory_"))


def on_submit(ack, body, client):
    view = body["view"]
    values = view["state"]["values"]
    if not (values["text"]["text"].get("value") or "").strip():
        return ack(response_action="errors", errors={"text": "内容を入力してください。"})
    expiry = values.get("expires", {}).get("expires", {}).get("selected_date")
    if expiry and expiry < datetime.now(ZoneInfo(config.SCHEDULE_TIMEZONE)).date().isoformat():
        return ack(response_action="errors", errors={"expires": "今日以降の日付を選んでください。"})
    ack()
    _handle(client, body, view["private_metadata"], "submit", values)


def register(app):
    app.action(re.compile(r"^memory_"))(on_action)
    app.view("memory_submit")(on_submit)
