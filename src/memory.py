"""Slack の依頼者と研究フォルダを照合し、ここで使えるメモリーだけを渡す。"""

import json
import logging
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

from .prompts import render

log = logging.getLogger(__name__)
_store = None
_team = None
_lock = threading.Lock()


class RequestError(ValueError):
    """保存内容や他の依頼者の情報を含まず、モデルに伝えられる案内。"""


def check_content(*values):
    """ツールの申請ファイルにも、保存先のメモリーにも同じ検査を使う。"""
    from .slack_reader import contains_credential

    if any(contains_credential(value) for value in values if value):
        raise RequestError("認証情報を除いて、覚える内容だけを指定してください。")


def start(client):
    from . import config, memory_protection

    global _store, _team
    _team = client.auth_test()["team_id"]
    if not _team:
        raise ValueError("Slack のワークスペースが分かりません。")
    directory = config.RUNTIME_DIR / "memory"
    try:
        _store = memory_protection.open_store(config.RUNTIME_DIR, config.ENV_FILE)
    except Exception as exc:
        if directory.exists() and any(directory.iterdir()):
            raise RuntimeError("メモリーを安全に開けないため起動を停止します。") from exc
        log.warning("memory disabled (%s)", type(exc).__name__)
        return
    log.info("memory ready")


def workspace_id():
    """個人設定の保存先は Bot が接続したワークスペースで決める。"""
    return _team


def admins():
    from . import config

    return config.ADMIN_USER_IDS & config.ALLOWED_USER_IDS


def admin_channel():
    from . import config

    return config.ADMIN_CHANNEL_ID


def enabled():
    return bool(_store and _team)


def _members(client, owners, channel):
    """共有先ごとに参加者を一巡し、必要な人が全員見つかったところで止める。"""
    remaining = set(owners)
    cursor = None
    seen = set()
    while True:
        page = client.conversations_members(channel=channel, limit=200, cursor=cursor)
        remaining.difference_update(page["members"])
        if not remaining:
            return True
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor or cursor in seen:
            return False
        seen.add(cursor)


def access(client, owner, channel, *others, require=None):
    """Bot と関係者全員が参加する内部チャンネルで、その研究の現在の権限を確認する。"""
    from . import config, controls, profiles, slack_reader

    owners = {owner, *others}
    if not enabled() or not owners <= config.ALLOWED_USER_IDS:
        raise ValueError("メモリーを利用できません。")
    info = slack_reader.internal_channel(client, channel)
    if (not info or info.get("context_team_id", _team) != _team
            or info.get("is_pending_ext_shared") or not _members(client, owners, channel)):
        raise ValueError("このチャンネルのメモリーは利用できません。")
    profile = profiles.from_info(info)
    if not profile or profile.external or not (profile.research or channel == admin_channel()):
        raise ValueError("管理チャンネルか研究チャンネルで開いてください。")
    if require and not require(profile):
        raise PermissionError("このチャンネルの利用条件が変わりました。")
    return _store, _team, controls.scope(profile)


def access_for_scope(client, owner, channel, scope):
    """棚卸しの対象と現在の研究が一致するときだけ、履歴の参照や変更を許可する。"""
    store, team, current = access(client, owner, channel)
    if current != scope:
        raise ValueError("メモリーの適用範囲が変わりました。")
    return store, team


@lru_cache(maxsize=128)
def _hidden(store, team, channel):
    return store.excluded(team, channel)


def excluded(channel, ts):
    if not enabled():
        return False
    with _lock:
        return ts in _hidden(_store, _team, channel)


def exclude(channel, ts, *followups):
    with _lock:
        _store.exclude(_team, channel, ts, *followups)
        _hidden.cache_clear()


def _ref(item):
    return [item["id"], item["version"]]


def personal_request(refs):
    return bool(refs and ("settings" in refs or refs.get("modified") or refs.get("history")))


def consulted(refs):
    """設定を自動で返信に使う場合と、本文を読んで回答する場合を区別する。"""
    return personal_request(refs) or bool(refs and refs.get("shared"))


def expires_on(item):
    """失効時刻の1秒前を、利用できる最後の日付に直す。"""
    from . import config

    if item["expires"]:
        last = datetime.fromtimestamp(item["expires"] - 1, ZoneInfo(config.SCHEDULE_TIMEZONE))
        return last.date().isoformat()
    return None


@dataclass
class Context:
    """依頼の間だけ持つ。再送用に保存するのは使った項目の ID と版まで。"""

    channel: str
    owner: str
    target: str
    interactive: bool = False
    shared: bool = False
    style: list = field(default_factory=list)
    has_context: bool = False
    refs: dict = field(default_factory=dict)
    editable: dict = field(default_factory=dict)
    sources: set = field(default_factory=set)
    followups: list = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def tools(self):
        return {"memory": self.interactive, "shared_memory": self.shared}

    @property
    def restricted(self):
        return consulted(self.refs)

    def profile(self, profile):
        if not self.style and not self.has_context and not self.shared:
            return profile
        hint = profile.turn_hint
        if self.shared:
            hint += "\n研究室の担当や手続きは read_memory でこのチャンネルの共有事項を確認できます。"
        if self.has_context:
            hint += "\n本人の背景が回答に必要なら read_memory の personal で確認できます。"
        if self.style:
            self.sources.add("reply_style")
            hint += "\n" + render("reply_style", preferences=json.dumps(self.style, ensure_ascii=False))
        settings = {**json.loads(profile.settings), "autoMemoryEnabled": False}
        return replace(profile, turn_hint=hint, settings=json.dumps(settings),
                       transient=profile.transient or not self.interactive)

    def session_scope(self, scope):
        """同じ本人・同じ設定の間だけ好みを含む会話を再開する。本文は保存しない。"""
        if not self.style and not self.has_context:
            return scope
        return [*scope, {"owner": self.owner, "team": self.refs["team"], "target": self.target,
                         "style": self.refs.get("personal", [])}]

    def read(self, client, *, scope="shared", offset=0, nightly=False):
        if not (self.interactive or self.shared):
            raise ValueError("この依頼で参照できる共有事項はありません。")
        if scope != "shared" and not (scope == "personal" and self.interactive):
            raise ValueError("この依頼で参照できる範囲を確認してください。")
        store, team, target = access(client, self.owner, self.channel)
        if target != self.target:
            raise ValueError("研究フォルダが変わりました。")
        items = (store.personal(team, self.owner, channel=self.channel, scope=target) if scope == "personal"
                 else store.shared(team, self.channel, target))
        page = items[offset:offset + 12]
        if page:
            self.sources.add("personal_memory" if scope == "personal" else "shared_memory")
        if page or scope == "personal":
            self.refs["team"] = team
            used = self.refs.setdefault("settings" if scope == "personal" else "shared", [])
            for item in page:
                if _ref(item) not in used:
                    used.append(_ref(item))
        data = {"scope": scope, "items": [{"text": x["text"], "confirmed_at": x["updated"], "expires_on": expires_on(x)}
                          for x in page]}
        for index, (row, item) in enumerate(zip(data["items"], page), offset + 1):
            if item.get("nightly"):
                row["reviewed"] = False
                if nightly and item["owner"] == self.owner and item["targets"] == {self.channel: self.target}:
                    label = f"M{index}"
                    self.editable[label] = _ref(item)
                    row["target"] = label
        if self.interactive and scope == "shared" and (self.has_context or self.style):
            data["personal_available"] = True
        if scope == "personal":
            for row, item in zip(data["items"], page):
                row["updated_at"] = row.pop("confirmed_at")
                row.update(section=item["section"], use=item["use"], basis=item["basis"],
                           audience="here" if item["targets"] else "all")
        if offset + len(page) < len(items):
            data["next_offset"] = offset + len(page)
        return json.dumps(data, ensure_ascii=False)


def prepare(client, owner, channel, target, *, interactive=False, include_style=False):
    """本人への報告には話し方だけを使う。背景の参照や編集は対話中に限る。"""
    context = Context(channel, owner, target, interactive=interactive)
    if not enabled():
        return context
    try:
        # 利用可能な設定が無い間は、通常の会話に Slack API の呼び出しを増やさない。
        try:
            entries, shared = _store.visible(_team, channel, target, owner if interactive or include_style else None)
        except (ValueError, OSError):
            if not (interactive or include_style):
                raise
            # 共有ファイルが読めなくても、本人の有効な設定だけは利用できる。
            entries, shared = _store.personal(_team, owner, channel=channel, scope=target), []
            log.warning("shared memory unavailable")
        if not interactive:
            entries = [row for row in entries if row["use"] == "style"]
        if entries and access(client, owner, channel)[2] != target:
            return context
        context.shared = bool(shared)
        for row in entries:
            context.refs["team"] = _team
            if row["use"] == "style":
                context.refs.setdefault("personal", []).append(_ref(row))
                context.style.append({"見出し": row["section"], "内容": row["text"],
                                      "根拠": "本人" if row["basis"] == "stated" else "推測",
                                      "範囲": "ここだけ" if row["targets"] else "共通"})
            else:
                context.has_context = True
    except Exception as exc:
        log.warning("memory unavailable (%s)", type(exc).__name__)
        return Context(channel, owner, target, interactive=interactive)
    return context


def check(client, owner, channel, target, refs, *, require=None):
    """回答の送信前に配信先と設定の版を再確認する。"""
    if not refs:
        return
    store, team, current = access(client, owner, channel, require=require)
    if team != refs["team"] or current != target:
        raise PermissionError("メモリーの参照先が変わりました。")
    used = refs.get("personal", []) + refs.get("settings", [])
    if refs.get("nickname"):
        used.append(refs["nickname"])
    if refs.get("shared"):
        personal, shared = store.visible(team, channel, target, owner if used else None)
        available = [_ref(x) for x in shared]
        if any(ref not in available for ref in refs["shared"]):
            raise PermissionError("共有内容が変わりました。")
    elif used:
        personal = store.personal(team, owner, channel=channel, scope=target)
    if used:
        active = {item["id"]: item["version"] for item in personal}
        if any(active.get(key) != version for key, version in used):
            raise PermissionError("本人の設定が変わりました。")
