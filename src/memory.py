"""Slack の依頼者と研究フォルダを照合し、ここで使えるメモリーだけを渡す。"""

import json
import logging
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)
_store = None
_team = None
_lock = threading.Lock()


class RequestError(ValueError):
    """保存内容や他の依頼者の情報を含まず、モデルに伝えられる案内。"""


def start(client):
    from . import config, memory_protection

    global _store, _team
    directory = config.RUNTIME_DIR / "memory"
    try:
        _store = memory_protection.open_store(config.RUNTIME_DIR, config.ENV_FILE)
    except Exception as exc:
        if directory.exists() and any(directory.iterdir()):
            raise RuntimeError("メモリーを安全に開けないため起動を停止します。") from exc
        log.warning("memory disabled (%s)", type(exc).__name__)
        return
    _team = client.auth_test()["team_id"]
    if not _team:
        raise ValueError("Slack のワークスペースが分かりません。")
    log.info("memory ready")


def admins():
    from . import config

    return config.ADMIN_USER_IDS & config.ALLOWED_USER_IDS


def admin_channel():
    from . import config

    return config.ADMIN_CHANNEL_ID


def enabled():
    return bool(_store and _team)


def _member(client, owner, channel):
    cursor = None
    seen = set()
    while True:
        page = client.conversations_members(channel=channel, limit=200, cursor=cursor)
        if owner in page["members"]:
            return True
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor or cursor in seen:
            return False
        seen.add(cursor)


def access(client, owner, channel):
    """Bot と本人の両方が参加する内部チャンネルで、その研究の現在の権限を確認する。"""
    from . import config, controls, profiles, slack_reader

    if not enabled() or owner not in config.ALLOWED_USER_IDS:
        raise ValueError("メモリーを利用できません。")
    info = slack_reader.internal_channel(client, channel)
    if (not info or info.get("context_team_id", _team) != _team
            or info.get("is_pending_ext_shared") or not _member(client, owner, channel)):
        raise ValueError("このチャンネルのメモリーは利用できません。")
    profile = profiles.from_info(info)
    if not profile or profile.external or not (profile.research or channel == admin_channel()):
        raise ValueError("管理チャンネルか研究チャンネルで開いてください。")
    return _store, _team, controls.scope(profile)


@lru_cache(maxsize=128)
def _hidden(store, team, channel):
    return store.excluded(team, channel)


def excluded(channel, ts):
    if not enabled():
        return False
    with _lock:
        return ts in _hidden(_store, _team, channel)


def exclude(channel, ts):
    with _lock:
        _store.exclude(_team, channel, ts)
        _hidden.cache_clear()


def _ref(item):
    return [item["id"], item["version"]]


def settings(store, team, owner, channel, target):
    return [item for item in store.own(team, owner)
            if item["status"] == "active" and item["kind"] in ("nickname", "preference")
            and (item["targets"] == {channel: target} or not item["targets"] and item["kind"] == "preference")]


def consulted(refs):
    """設定を自動で返信に使う場合と、本文を読んで回答する場合を区別する。"""
    return bool(refs and (refs.get("shared") or refs.get("settings") or refs.get("modified")))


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
    preferences: list = field(default_factory=list)
    nickname: str = ""
    refs: dict = field(default_factory=dict)
    followups: list = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def tools(self):
        return {"memory": self.interactive, "shared_memory": self.shared}

    @property
    def restricted(self):
        return consulted(self.refs)

    def profile(self, profile):
        if not self.preferences and not self.nickname and not self.shared:
            return profile
        hint = profile.turn_hint
        if self.shared:
            hint += "\n研究室の担当や手続きは read_memory でこのチャンネルの共有事項を確認できます。"
        if self.preferences or self.nickname:
            style = {"呼び名": self.nickname, "話し方と返信の好み": self.preferences}
            hint += ("\n本人が選んだ呼び名と話し方です。今回の指定を優先し、自然に使います。"
                     "更新の確認には read_memory の settings を読みます。\n" + json.dumps(style, ensure_ascii=False))
        settings = {**json.loads(profile.settings), "autoMemoryEnabled": False}
        return replace(profile, turn_hint=hint, settings=json.dumps(settings),
                       transient=profile.transient or not self.interactive)

    def session_scope(self, scope):
        """同じ本人・同じ設定の間だけ好みを含む会話を再開する。本文は保存しない。"""
        if not self.preferences and not self.nickname:
            return scope
        return [*scope, {"owner": self.owner, "team": self.refs["team"], "target": self.target,
                         "preferences": self.refs.get("personal", []), "nickname": self.refs.get("nickname")}]

    def change(self, client, ts, **args):
        """呼び名と話し方は1回の会話で何件でも更新し、結果をその場でモデルに返す。"""
        from . import memory_ui

        if not self.interactive or not ts:
            raise ValueError("本人の有効な依頼を確認できません。")
        if not self.refs.get("modified"):
            for stamp in (ts, *self.followups):
                exclude(self.channel, stamp)
            self.refs.setdefault("team", _team)
            self.refs["modified"] = True
        result = memory_ui.personal(client, self.owner, self.channel, target=self.target, refs=self.refs, **args)
        return json.dumps(result, ensure_ascii=False)

    def read(self, client, *, scope="shared", offset=0):
        if not (self.interactive or self.shared):
            raise ValueError("この依頼で参照できる共有事項はありません。")
        if scope != "shared" and not (scope == "settings" and self.interactive):
            raise ValueError("この依頼で参照できる範囲を確認してください。")
        store, team, target = access(client, self.owner, self.channel)
        if target != self.target:
            raise ValueError("研究フォルダが変わりました。")
        items = (settings(store, team, self.owner, self.channel, target) if scope == "settings"
                 else store.shared(team, self.channel, target))
        page = items[offset:offset + 12]
        if page:
            self.refs["team"] = team
            used = self.refs.setdefault(scope, [])
            for item in page:
                if _ref(item) not in used:
                    used.append(_ref(item))
        data = {"scope": scope, "items": [{"text": x["text"], "confirmed_at": x["updated"], "expires_on": expires_on(x)}
                          for x in page]}
        if self.interactive and scope == "shared" and (self.refs.get("nickname") or self.refs.get("personal")):
            data["settings_available"] = True
        if scope == "settings":
            for row, item in zip(data["items"], page):
                row.update(kind=item["kind"], audience="here" if item["targets"] else "all")
        if offset + len(page) < len(items):
            data["next_offset"] = offset + len(page)
        return json.dumps(data, ensure_ascii=False)


def prepare(client, owner, channel, target, *, interactive=False):
    context = Context(channel, owner, target, interactive=interactive)
    if not enabled():
        return context
    try:
        # 利用可能な設定が無い間は、通常の会話に Slack API の呼び出しを増やさない。
        shared = bool(_store.shared(_team, channel, target))
        entries = settings(_store, _team, owner, channel, target) if interactive else []
        if entries and access(client, owner, channel)[2] != target:
            return context
        context.shared = shared
        for row in entries:
            context.refs["team"] = _team
            if row["kind"] == "preference":
                context.refs.setdefault("personal", []).append(_ref(row))
                context.preferences.append(row["text"])
            else:
                context.refs["nickname"] = _ref(row)
                context.nickname = row["text"]
    except Exception as exc:
        log.warning("memory unavailable (%s)", type(exc).__name__)
        return Context(channel, owner, target, interactive=interactive)
    return context


def check(client, owner, channel, target, refs):
    """回答の送信前に配信先と設定の版を再確認する。"""
    if not refs:
        return
    store, team, current = access(client, owner, channel)
    if team != refs["team"] or current != target:
        raise PermissionError("メモリーの参照先が変わりました。")
    if refs.get("shared"):
        available = [_ref(x) for x in store.shared(team, channel, target)]
        if any(ref not in available for ref in refs["shared"]):
            raise PermissionError("共有内容が変わりました。")
    if refs.get("personal") or refs.get("nickname") or refs.get("settings"):
        active = {item["id"]: item for item in settings(store, team, owner, channel, target)}
        used = refs.get("personal", []) + refs.get("settings", [])
        if refs.get("nickname"):
            used.append(refs["nickname"])
        if any(active.get(key, {}).get("version") != version for key, version in used):
            raise PermissionError("本人の設定が変わりました。")
