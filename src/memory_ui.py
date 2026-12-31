"""本人の設定は会話で更新し、共有する文は管理者だけに承認を求める。"""

import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import config, memory, slack_delivery
from .slack_blocks import actions, plain

log = logging.getLogger(__name__)
_buttons = OrderedDict()
_lock = threading.Lock()
_STALE = "内容か権限が変わったか、期限が切れました。「承認待ちの共有案を見せて」とお伝えください。"


@dataclass(frozen=True)
class _View:
    owner: str
    channel: str
    team: str
    scope: str
    thread: str
    admin: bool

    @property
    def reviewing(self):
        return self.admin and self.channel == memory.admin_channel()

    @property
    def source(self):
        return f"{self.channel}:{self.scope}"

    def post(self, client, text, *blocks):
        # 返信の好みや共有文に書かれたメンション、リンクを展開しない。
        return slack_delivery.without_retries(client).chat_postEphemeral(
            user=self.owner, channel=self.channel, thread_ts=self.thread or None,
            text=text, blocks=list(blocks) or [plain(text)])

    def buttons(self, item):
        # ボタンに本文や共有先を含めず、操作時に版と権限を再照合する。
        token = secrets.token_urlsafe(24)
        with _lock:
            now = time.monotonic()
            while _buttons and (len(_buttons) >= 2000 or next(iter(_buttons.values()))[0] < now):
                _buttons.popitem(last=False)
            _buttons[token] = (now + 1800, self, item["id"], item["version"])
        return actions("memory", token, [("approve", "承認して共有"), ("reject", "却下")])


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
    for user in {view.owner, item["owner"], item.get("requested_by", item["owner"])}:
        for channel, expected in places:
            _, team, scope = memory.access(client, user, channel)
            if (team, scope) != (view.team, expected):
                raise ValueError
    current = store.get(view.team, view.owner, item["id"], admin=view.admin)
    if not current or current["version"] != item["version"]:
        raise ValueError


def _expiry(value, current):
    if not value:
        return current
    if value == "none":
        return 0
    end = date.fromisoformat(value)
    zone = ZoneInfo(config.SCHEDULE_TIMEZONE)
    if end.isoformat() != value or end < datetime.now(zone).date():
        raise ValueError
    return int(datetime.combine(end + timedelta(days=1), datetime.min.time(), zone).timestamp())


def _until(item):
    end = memory.expires_on(item)
    return f"（{end}まで）" if end else ""


def _review(client, view, item):
    source = item["source"].split(":", 1)[0]

    def details(entry, heading):
        address = "、".join(f"<#{channel}>" for channel in entry["targets"])
        return [plain(heading + _until(entry) + "\n" + entry["text"]),
                {"type": "section", "text": {"type": "mrkdwn", "text": f"共有先\n{address}"}}]

    requester = item.get("requested_by", item["owner"])
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text":
               f"申請者　<@{requester}>\n登録元　<#{source}>"}}]
    if previous := item.get("before"):
        blocks.extend(details(previous, "これまで"))
    blocks.extend(details(item, "これから" if previous else "共有する内容"))
    return view.post(client, "共有内容を確認してください。", *blocks,
                     plain("共有先の現在と将来の参加者への回答に使います。"), view.buttons(item))


def _notify(client, item):
    # 一時通知が届かなくても、管理チャンネルで確認待ちの案を再表示できる。
    notified = set()
    for admin in memory.admins():
        try:
            view, store = _open(client, admin, memory.admin_channel())
            if view.reviewing and view.team == item["team"]:
                _check(client, view, store, item)
                _review(client, view, item)
                notified.add(admin)
        except Exception as exc:
            log.warning("共有案を管理者に表示できませんでした (%s)", type(exc).__name__)
    return notified


def _personal(view, store):
    return [i for i in store.own(view.team, view.owner)
            if i["kind"] in ("nickname", "preference")
            and (not i["targets"] or i["targets"] == {view.channel: view.scope})]


def _shared(view, store):
    """申請者は依頼元でも取り消せる。管理者は共有先と管理チャンネルの承認待ちを扱える。"""
    rows = {i["id"]: i for i in store.own(view.team, view.owner) if i["kind"] == "shared"
            and (i["source"] == view.source or i["targets"].get(view.channel) == view.scope)}
    if view.admin:
        for item in store.shared(view.team, view.channel, view.scope):
            rows[item["id"]] = item
        if view.reviewing:
            for item in store.pending(view.team):
                rows[item["id"]] = item
    return rows.values()


def _pending_items(client, view, store):
    rows = store.pending(view.team) if view.reviewing else _shared(view, store)
    for item in rows:
        if item["status"] != "pending":
            continue
        if view.reviewing:
            try:
                _check(client, view, store, item)
            except ValueError:
                continue
        yield item


def pending_count(client, owner, channel):
    """管理チャンネルで本人が今承認できる申請だけを数える。"""
    if not memory.enabled() or channel != memory.admin_channel() or owner not in memory.admins():
        return 0
    view, store = _open(client, owner, channel)
    if not view.reviewing:
        return 0
    return sum(1 for _ in _pending_items(client, view, store))


def _pending(client, view, store):
    shown = False
    for item in _pending_items(client, view, store):
        if view.reviewing:
            _review(client, view, item)
        else:
            view.post(client, f"承認待ちの共有案です。\n{item['text']}{_until(item)}")
        shown = True
    if not shown:
        view.post(client, "ここで確認できる承認待ちの共有案はありません。")


def _settings(client, view, store, *, overview):
    """この研究で有効なものを本人だけに表示する。共有先の別チャンネル名は伏せる。"""
    personal = _personal(view, store)
    groups = {
        "呼び名（このチャンネル）": [i for i in personal if i["kind"] == "nickname"],
        "返信の好み（このチャンネル）": [i for i in personal if i["kind"] == "preference" and i["targets"]],
        "返信の好み（全研究）": [i for i in personal if not i["targets"]],
    }
    shared = store.shared(view.team, view.channel, view.scope) if overview else []
    groups["このチャンネルの共有事項"] = shared
    if not any(groups.values()):
        return view.post(client, "ここで使うメモリーはまだありません。" if overview else
                         "ここで使う呼び名と返信の好みはまだ設定されていません。")

    def send(page, *, last=False):
        blocks = []
        for title, lines in page.items():
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*{title}*"}})
            blocks.append(plain("\n".join(lines)))
        text = "\n\n".join("\n".join([title, *lines]) for title, lines in page.items())
        if last and overview:
            tip = "変更や削除は対象を添えて依頼できます。"
            if shared:
                tip += "共有事項の変更は申請者か管理者が依頼できます。"
            blocks.append({"type": "context", "elements": [{"type": "plain_text", "text": tip}]})
        return view.post(client, text, *blocks)

    # Slack の本文上限を超えるときは、次の投稿にも適用範囲を添える。
    page, size = {}, 0
    for title, entries in groups.items():
        for item in entries:
            line = f"• {item['text']}{_until(item) or '（期限なし）'}"
            if size + len(title) + len(line) + 3 > 3000:
                send(page)
                page, size = {}, 0
            if title not in page:
                size += len(title) + 2
            page.setdefault(title, []).append(line)
            size += len(line) + 1
    return send(page, last=True)


def _destinations(client, view, item, channels):
    targets = {}
    for channel in dict.fromkeys(c.strip() for c in channels.split(",")):
        if not re.fullmatch(r"[CG][A-Z0-9]+", channel):
            raise ValueError
        _, team, scope = memory.access(client, view.owner, channel)
        if view.team != team:
            raise ValueError
        if item and item["owner"] != view.owner:
            _, other_team, other_scope = memory.access(client, item["owner"], channel)
            if (other_team, other_scope) != (team, scope):
                raise ValueError
        targets[channel] = scope
    return targets


def _matches(view, store, kind, previous, *, audience, remove, pending, shared, forget):
    """モデルが指定した文と範囲を、本人が操作できる最新の項目と照合する。"""
    rows = _shared(view, store) if kind == "shared" else _personal(view, store)
    matches = [i for i in rows if i["kind"] == kind and (not previous or i["text"] == previous)]
    if pending:
        matches = [i for i in matches if i["status"] == "pending"]
    if shared:
        matches = [i for i in matches if [i["id"], i["version"]] in shared]
    if audience and (forget or len(matches) > 1):
        matches = [i for i in matches if bool(i["targets"]) == (audience == "here")]
    if remove:
        matches = [i for i in matches if remove <= i["targets"].keys()]
    return matches


def _forget(client, view, store, item, remove):
    """宛先を一部指定した場合は、他のチャンネルで有効な文を維持する。"""
    owner, kind = view.owner, item["kind"]
    if kind == "shared" and item["status"] == "active" and not remove and len(item["targets"]) > 1:
        return view.post(client, "複数のチャンネルで共有しています。共有をやめるチャンネルを指定してください。")
    if remove and remove < item["targets"].keys():
        if item["status"] == "pending":
            return view.post(client, "この案は承認待ちです。共有先を変更するか、申請全体を取り消すか教えてください。")
        remaining = {c: scope for c, scope in item["targets"].items() if c not in remove}
        store.save(view.team, owner, kind, item["text"], targets=remaining, expires=item["expires"],
                   source=item["source"], id=item["id"], version=item["version"], admin=view.admin)
        return view.post(client, "指定したチャンネルだけで共有を停止しました。")
    store.delete(view.team, owner, item["id"], item["version"], admin=view.admin)
    if kind == "shared":
        return view.post(client, "共有申請を取り消しました。" if item["status"] == "pending"
                         else "すべての共有先でこの文の使用を停止しました。")
    return view.post(client, "呼び名を削除しました。" if kind == "nickname" else "返信の好みを削除しました。")


def show(client, owner, channel, *, kind, thread="", ts="", text="", previous="", action="save",
         audience="", channels="", expires="", target="", refs=None):
    """親投稿だけのスレッドには Slack が一時返信を表示しないため、本人のチャンネル画面に出す。"""
    view, store = _open(client, owner, channel, "" if thread == ts else thread)
    if (target and target != view.scope) or (refs and refs["team"] != view.team):
        return view.post(client, "研究フォルダが変わりました。もう一度依頼してください。")
    if kind in ("personal", "overview"):
        return _settings(client, view, store, overview=kind == "overview")
    pending = kind == "pending"
    if pending and action != "forget":
        return _pending(client, view, store)
    shared = (refs or {}).get("shared")
    if shared and (kind != "share" or not previous.strip() or (channels and action != "forget")):
        return view.post(client, "メモリーは変更していません。共有事項を読んだ後は、その文だけを変更できます。")
    if pending:
        kind = "share"
    if kind == "nickname" and audience == "here":
        audience = ""
    if (kind not in ("nickname", "preference", "share") or action not in ("save", "forget")
            or audience and (kind != "preference" or audience not in ("here", "all"))
            or channels and kind != "share"):
        raise ValueError

    kind = "shared" if kind == "share" else kind
    previous = previous.strip()
    item = {}
    remove = {c.strip() for c in channels.split(",")} if channels and action == "forget" else set()
    if action == "forget" and not previous and kind != "nickname":
        return view.post(client, "どの文を削除しますか？ 今の文をそのまま教えてください。")
    if previous or kind == "nickname":
        matches = _matches(view, store, kind, previous, audience=audience, remove=remove,
                           pending=pending, shared=shared, forget=action == "forget")
        if len(matches) > 1:
            if kind == "shared":
                return view.post(client, "同じ文が複数あります。承認待ちの案と共有中の文のどちらですか？")
            return view.post(client, "同じ文が複数あります。どの範囲の設定を変えますか？")
        if matches:
            item = matches[0]
            if kind == "shared" and not (action == "forget" and item["owner"] == owner):
                _check(client, view, store, item)
        elif previous or action == "forget":
            return view.post(client, "対象を特定できませんでした。今の文をそのまま教えてください。")

    if refs is not None and kind == "nickname":
        current = [item["id"], item["version"]] if item else None
        if current != refs.get("nickname"):
            return view.post(client, "呼び名が変わりました。今の設定をもう一度確認してください。")
    if refs is not None and kind == "preference" and item:
        if [item["id"], item["version"]] not in refs.get("personal", []):
            return view.post(client, "返信の好みが変わりました。今の設定をもう一度確認してください。")
    if action == "forget":
        return _forget(client, view, store, item, remove)

    text = text.strip() or item.get("text", "")
    if not text:
        return view.post(client, "どんな内容を覚えておきますか？")
    try:
        expiry = _expiry(expires, item.get("expires", 0))
    except (ValueError, OverflowError):
        return view.post(client, "期限には今日以降の日付を指定してください。")
    targets = item.get("targets", {channel: view.scope})
    if kind == "shared":
        if not memory.admins() or not memory.admin_channel():
            return view.post(client, "共有には管理者と管理チャンネルの設定が必要です。")
        if channels:
            targets = _destinations(client, view, item, channels)
    elif audience:
        targets = {} if audience == "all" else {channel: view.scope}
    saved = store.save(view.team, owner, kind, text, targets=targets, expires=expiry,
                       source=item.get("source", view.source) if kind == "shared" else "",
                       id=item.get("id"), version=item.get("version"), admin=view.admin)
    if saved["status"] == "pending":
        notified = _notify(client, saved)
        if not notified:
            return view.post(client, "共有案を保存しました。管理者への通知に失敗したため、管理チャンネルで承認待ちの案を確認してください。")
        if view.reviewing and owner in notified:
            return
        return view.post(client, "管理者の承認後に共有します。")
    if kind == "shared":
        return view.post(client, "指定した共有先でこの文を使います。")
    if kind == "nickname":
        return view.post(client, f"このチャンネルでは「{text}」と呼びます。{_until(saved)}")
    scope = "このチャンネル" if targets else "すべての研究"
    return view.post(client, f"{scope}であなたへの返信に使います。\n{text}{_until(saved)}")


def on_action(ack, body, client):
    ack()
    button = body["actions"][0]
    token, action = button["value"], button["action_id"]
    with _lock:
        record = _buttons.get(token)
        if not record:
            return
        expires, view, key, version = record
        if (action not in ("memory_approve", "memory_reject") or body["user"]["id"] != view.owner
                or (body.get("team") or {}).get("id") != view.team or body["channel"]["id"] != view.channel):
            return
        del _buttons[token]
    try:
        current, store = _open(client, view.owner, view.channel, view.thread)
        if current != view or not current.reviewing or time.monotonic() > expires:
            raise ValueError
        item = store.get(view.team, view.owner, key, admin=True)
        if not item or item["version"] != version or item["status"] != "pending":
            raise ValueError
        _check(client, view, store, item)
        approve = action == "memory_approve"
        store.decide(view.team, view.owner, key, version, approve)
        message = "承認しました。指定したチャンネルで共有します。" if approve else "共有案を却下しました。"
    except Exception as exc:
        log.warning("共有案を処理できませんでした (%s)", type(exc).__name__)
        message = _STALE
    view.post(client, message)


def register(app):
    app.action(re.compile(r"^memory_(approve|reject)$"))(on_action)
