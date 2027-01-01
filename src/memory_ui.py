"""本人の設定は会話で更新し、共有する文は管理者だけに承認を求める。"""

import json
import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import config, memory, slack_delivery, slack_reader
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

    def private(self, client, text, *blocks):
        # 共有文に書かれたメンション、リンクを展開しない。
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


def _open(client, owner, channel, thread="", *, target=None, refs=None):
    store, team, scope = memory.access(client, owner, channel)
    if (target is not None and target != scope) or (refs or {}).get("team", team) != team:
        raise memory.RequestError("研究フォルダが変わりました。もう一度依頼してください。")
    return _View(owner, channel, team, scope, thread, owner in memory.admins()), store


def _check(client, view, store, item):
    """共有する文の出所と各宛先を、依頼者と承認者の両方から確認する。"""
    source, original = item["source"].split(":", 1)
    places = {(source, original), *item["targets"].items()}
    if item.get("replaces"):
        before = store.get(view.team, view.owner, item["replaces"], admin=view.admin, shared=True)
        if not before or before["version"] != item["base_version"]:
            raise ValueError
        places.update(before["targets"].items())
        item["before"] = before
    for channel, expected in places:
        _, team, scope = memory.access(client, view.owner, channel, item["owner"],
                                       item.get("requested_by", item["owner"]))
        if (team, scope) != (view.team, expected):
            raise ValueError
    current = store.get(view.team, view.owner, item["id"], admin=view.admin, shared=True)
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
    return view.private(client, "共有内容を確認してください。", *blocks,
                        plain("共有先の現在と将来の参加者への回答に使います。"), view.buttons(item))


def _notify(client, item):
    # 一時通知が届かなくても、管理チャンネルで確認待ちの案を再表示できる。
    notified = False
    for admin in memory.admins():
        try:
            view, store = _open(client, admin, memory.admin_channel())
            if view.reviewing and view.team == item["team"]:
                _check(client, view, store, item)
                _review(client, view, item)
                notified = True
        except Exception as exc:
            log.warning("共有案を管理者に表示できませんでした (%s)", type(exc).__name__)
    return notified


def _shared(view, store):
    """申請者は依頼元でも取り消せる。管理者は共有先と管理チャンネルの承認待ちを扱える。"""
    for item in store.shared_items(view.team):
        here = item["targets"].get(view.channel) == view.scope
        if item["owner"] == view.owner and (item["source"] == view.source or here):
            yield item
        elif view.admin and here and item["status"] == "active":
            yield item
        elif view.reviewing and item["status"] == "pending":
            yield item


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
            view.private(client, f"承認待ちの共有案です。\n{item['text']}{_until(item)}")
        shown = True
    if not shown:
        return "ここで確認できる承認待ちの共有案はありません。"


def _destinations(client, view, item, channels):
    targets = {}
    for channel in dict.fromkeys(c.strip() for c in channels.split(",")):
        if not re.fullmatch(r"[CG][A-Z0-9]+", channel):
            raise ValueError
        _, team, scope = memory.access(client, view.owner, channel, item.get("owner", view.owner))
        if view.team != team:
            raise ValueError
        targets[channel] = scope
    return targets


def _match(view, store, kind, previous, *, forget, audience="", use=None, section=None, remove=None,
           pending=False, shared=None):
    """モデルが指定した文と範囲を、本人が操作できる最新の項目と照合する。"""
    previous = previous.strip()
    if not previous:
        if forget:
            raise memory.RequestError("どの文を削除しますか？ 今の文をそのまま教えてください。")
        return {}
    rows = (_shared(view, store) if kind == "shared"
            else store.personal(view.team, view.owner, channel=view.channel, scope=view.scope))
    matches = [i for i in rows if i["kind"] == kind and (not previous or i["text"] == previous)]
    if pending:
        matches = [i for i in matches if i["status"] == "pending"]
    if shared:
        matches = [i for i in matches if [i["id"], i["version"]] in shared]
    if audience and (forget or len(matches) > 1):
        matches = [i for i in matches if bool(i["targets"]) == (audience == "here")]
    if kind == "personal" and forget:
        matches = [i for i in matches if (not use or i["use"] == use) and (not section or i["section"] == section)]
    if remove:
        matches = [i for i in matches if remove <= i["targets"].keys()]
    if len(matches) > 1:
        if kind == "shared":
            raise memory.RequestError("同じ文が複数あります。承認待ちの案と共有中の文のどちらですか？")
        if forget:
            raise memory.RequestError("同じ文が複数あります。read_memory で範囲（audience）・用途（use）・見出し（section）を確認して削除対象を指定してください。")
        raise memory.RequestError("同じ文が複数あります。どの範囲の設定を変えますか？")
    if not matches and (previous or forget):
        raise memory.RequestError("対象を特定できませんでした。今の文をそのまま教えてください。")
    return matches[0] if matches else {}


def _save(view, store, item, kind, text, targets, expires, **details):
    text = text.strip() or item.get("text", "")
    if not text:
        raise memory.RequestError("どんな内容を覚えておきますか？")
    try:
        expiry = _expiry(expires, item.get("expires", 0))
    except (ValueError, OverflowError):
        raise memory.RequestError("期限には今日以降の日付を指定してください。") from None
    if kind == "shared":
        details["source"] = item.get("source", view.source)
    return store.save(view.team, view.owner, kind, text, targets=targets, expires=expiry,
                      id=item.get("id"), version=item.get("version"), admin=view.admin, **details)


def change(context, client, ts, **args):
    """本人の投稿から得た情報だけを、投稿者と出典を固定して更新する。"""
    if not context.interactive or not ts:
        raise ValueError("本人の有効な依頼を確認できません。")
    if not context.refs.get("modified"):
        memory.exclude(context.channel, ts, *context.followups)
        context.refs.setdefault("team", memory.workspace_id())
        context.refs["modified"] = True
    source = f"{context.channel}:{context.followups[-1] if context.followups else ts}"
    result = personal(client, context.owner, context.channel, target=context.target, refs=context.refs,
                      source=source, **args)
    return json.dumps(result, ensure_ascii=False)


def personal(client, owner, channel, *, kind, target, refs, text="", previous="", action="save",
             audience="", expires="", section=None, use=None, basis=None, source=""):
    """本人に共通の情報と、本人がこのチャンネルに限定した内容を区別する。"""
    if (not target or refs is None or kind != "personal" or action not in ("save", "forget")
            or audience not in ("", "here", "all") or (text and basis not in ("stated", "inferred"))):
        raise memory.RequestError("本人の発言か推測か、適用範囲と一緒に確認してください。")
    if slack_reader.contains_credential(text) or (section and slack_reader.contains_credential(section)):
        raise memory.RequestError("認証情報を除いて、覚える内容だけを指定してください。")
    view, store = _open(client, owner, channel, target=target, refs=refs)
    if refs.get("shared"):
        raise memory.RequestError("共有事項を読んだ後は、その文だけを変更できます。")

    forget = action == "forget"
    item = _match(view, store, kind, previous, forget=forget, audience=audience, use=use, section=section)
    old = [item["id"], item["version"]] if item else None
    if old and old not in refs.get("personal", []) + refs.get("settings", []):
        raise memory.RequestError("本人の記録が変わりました。read_memory で現在の文を確認してください。")
    if ((forget or item.get("targets") and audience == "all") and basis != "stated"
            or basis == "inferred" and item.get("basis") == "stated"):
        raise memory.RequestError("本人が伝えた内容と公開範囲を優先してください。")

    if forget:
        store.delete(view.team, owner, item["id"], item["version"])
    else:
        targets = item.get("targets", {})
        if audience:
            targets = {} if audience == "all" else {channel: view.scope}
        item = _save(view, store, item, kind, text, targets, expires, section=section,
                     use=use, basis=basis, source=source or item.get("source", ""))

    # 今回更新した版だけを差し替え、別の操作による変更は配信直前にも検出する。
    refs["team"] = view.team
    for key in ("settings", "personal"):
        if key in refs:
            refs[key] = [ref for ref in refs[key] if ref[0] != item["id"]]
    result = dict(kind=kind, action=action, audience="here" if item["targets"] else "all",
                  expires_on=memory.expires_on(item))
    if not forget:
        current = [item["id"], item["version"]]
        if current not in refs.get("personal", []):
            refs["personal"] = [*refs.get("personal", []), current]
        result.update(text=item["text"], section=item["section"], use=item["use"], basis=item["basis"])
    return result


def _forget(view, store, item, remove):
    """宛先を一部指定した場合は、他のチャンネルで有効な文を維持する。"""
    if item["status"] == "active" and not remove and len(item["targets"]) > 1:
        return "複数のチャンネルで共有しています。共有をやめるチャンネルを指定してください。"
    if remove and remove < item["targets"].keys():
        if item["status"] == "pending":
            return "この案は承認待ちです。共有先を変更するか、申請全体を取り消すか教えてください。"
        remaining = {c: scope for c, scope in item["targets"].items() if c not in remove}
        _save(view, store, item, "shared", item["text"], remaining, "")
        return "指定したチャンネルだけで共有を停止しました。"
    store.delete(view.team, view.owner, item["id"], item["version"], admin=view.admin, shared=True)
    return ("共有申請を取り消しました。" if item["status"] == "pending"
            else "すべての共有先でこの文の使用を停止しました。")


def _share(client, view, store, *, kind, refs, text="", previous="", action="save",
           audience="", channels="", expires=""):
    pending = kind == "pending"
    forget = action == "forget"
    if (kind not in ("pending", "share") or action not in ("save", "forget")
            or audience or pending and channels):
        raise ValueError
    if pending and not forget:
        return _pending(client, view, store)
    shared = refs.get("shared")
    if (refs.get("settings") or refs.get("modified")) and not forget:
        return "共有する文は、本人の設定の確認と分けて依頼してください。"
    if shared and (pending or not previous.strip() or (channels and not forget)):
        return "メモリーは変更していません。共有事項を読んだ後は、その文だけを変更できます。"

    remove = {c.strip() for c in channels.split(",")} if channels and forget else set()
    item = _match(view, store, "shared", previous, forget=forget, remove=remove, pending=pending, shared=shared)
    if item and not (forget and item["owner"] == view.owner):
        _check(client, view, store, item)
    if forget:
        return _forget(view, store, item, remove)
    if not memory.admins() or not memory.admin_channel():
        return "共有には管理者と管理チャンネルの設定が必要です。"
    targets = (_destinations(client, view, item, channels) if channels
               else item.get("targets", {view.channel: view.scope}))
    saved = _save(view, store, item, "shared", text, targets, expires)
    if saved["status"] != "pending":
        return "指定した共有先でこの文を使います。"
    if not _notify(client, saved):
        return "共有案を保存しました。管理者への通知に失敗したため、管理チャンネルで承認待ちの案を確認してください。"
    return "管理者の承認後に共有します。"


def show(client, owner, channel, *, kind, thread="", ts="", target=None, refs=None, **options):
    """未承認の本文とボタンは本人だけに見せ、操作の結果は依頼元のスレッドへ返す。"""
    try:
        # 親投稿だけのスレッドでは一時返信が見えないので、非公開の内容はチャンネル画面に出す。
        view, store = _open(client, owner, channel, "" if thread == ts else thread, target=target, refs=refs)
        message = _share(client, view, store, kind=kind, refs=refs or {}, **options)
    except memory.RequestError as exc:
        message = str(exc)
    if message:
        return slack_delivery.without_retries(client).chat_postMessage(
            channel=channel, thread_ts=thread or ts or None, text=message)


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
        item = store.get(view.team, view.owner, key, admin=True, shared=True)
        if not item or item["version"] != version or item["status"] != "pending":
            raise ValueError
        _check(client, view, store, item)
        approve = action == "memory_approve"
        store.decide(view.team, view.owner, key, version, approve)
        message = "承認しました。指定したチャンネルで共有します。" if approve else "共有案を却下しました。"
    except Exception as exc:
        log.warning("共有案を処理できませんでした (%s)", type(exc).__name__)
        message = _STALE
    view.private(client, message)


def register(app):
    app.action(re.compile(r"^memory_(approve|reject)$"))(on_action)
