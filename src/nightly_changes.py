"""夜間の自動更新と取り消し。教訓は研究内、共通の指針はこの導入先に限る。"""

import json
import secrets
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config, memory, memory_review, research_memory, threadstate
from .improvements import SCOPE_LIMIT
from .research_memory import fingerprint


def _key():
    return "_nightly_rules:" + config.ADMIN_CHANNEL_ID


def rules():
    if not config.ADMIN_CHANNEL_ID or not config.ADMIN_USER_IDS:
        return []
    return threadstate.get(_key()).get("rules", [])


def _event(kind, owner, at, action, before, text, reason):
    return dict(id=secrets.token_hex(16), kind=kind, owner=owner, at=at, action=action,
                before=before, text=text, reason=reason, undone=False)


def _change_rule(state, before, text):
    items = state.get("rules", []).copy()
    if before:
        items.remove(before)
    if text:
        if text in items:
            raise ValueError("同じ指針があります。")
        items.append(text)
    if len("\n".join(items)) > SCOPE_LIMIT:
        raise ValueError("自動の指針の上限を超えます。")
    state["rules"] = sorted(items)


def apply_rule(owner, at, change, expected):
    """手動で承認した指示には触れず、自動の指針と履歴を同時に更新する。"""
    with threadstate.edit(_key()) as state:
        if state.get("rules", []) != expected:
            return False
        before, text = change["before"], change["instruction"]
        try:
            _change_rule(state, before, text)
        except ValueError:
            # 上限を超えた指針を見送っても、実測値や研究者への相談は残せる。
            return True
        state.setdefault("changes", []).append(
            _event("instruction", owner, at, change["action"], before, text, change["reason"]))
    return True


def apply_lesson(state, work_dir, docs, owner, at, change):
    before, text = change["before"], change["lesson"]
    updated = research_memory.apply_auto_lesson(work_dir, fingerprint(docs), change["action"], before, text)
    state.setdefault("changes", []).append(
        _event("lesson", owner, at, change["action"], before, text, change["reason"]))
    return updated


def _access(client, owner, channel, scope):
    store, team, current = memory.access(client, owner, channel)
    if current != scope:
        raise ValueError("共有先の研究が変わりました。")
    return store, team


def apply_shared(client, owner, channel, scope, at, change):
    store, team = _access(client, owner, channel, scope)
    store.nightly(team, owner, channel, scope, change["action"], change["before"], change["instruction"],
                  reason=change["reason"], at=at)


def weekly(targets, start, end):
    """管理チャンネルには期間中の未取消の件数だけを渡す。"""
    def recent(state):
        return [r for r in state.get("changes", []) if start <= r["at"] < end and not r["undone"]]

    common = recent(threadstate.get(_key()))
    local = sum(len(recent(s)) for key, s in threadstate.channel_threads("_research_review", "scope", "changes").items()
                if s.get("scope") and targets.get(key.split(":", 1)[1]) == s["scope"])
    shared = (memory._store.shared_review_count(memory.workspace_id(), targets, start, end)
              if memory.enabled() else 0)
    if not (common or local or shared):
        return []
    summary = f"研究の教訓 {local}件、共有事項 {shared}件、共通の指針 {len(common)}件"
    return ["", "*夜間の自動更新（未評価）*", summary]


def _history(client, owner, channel, scope, admin):
    if admin:
        yield from threadstate.get(_key()).get("changes", [])
    state = threadstate.get("_research_review:" + channel)
    if state.get("scope") == scope:
        for item in state.get("changes", []):
            if item["owner"] == owner or owner in config.ADMIN_USER_IDS:
                yield item
    if memory.enabled():
        store, team = _access(client, owner, channel, scope)
        yield from store.nightly_history(team, owner, channel, scope)
        yield from store.review_history(team, owner, channel, scope)


def _undo(client, owner, channel, scope, profile, record):
    kind = record["kind"]
    if kind == "personal":
        memory_review.undo(client, owner, channel, scope, record["id"])
        return
    if kind == "shared":
        store, team = _access(client, owner, channel, scope)
        store.undo_nightly(team, owner, channel, scope, {"id": record["id"]})
        return
    key = _key() if kind == "instruction" else "_research_review:" + channel
    with threadstate.edit(key) as state:
        history = state.get("changes", [])
        pos = history.index(record)
        values = {record["text"], record["before"]} - {""}
        if any(not r["undone"] and values.intersection((r["before"], r["text"])) for r in history[pos + 1:]):
            raise ValueError("その後に変更があります。新しい変更から順に戻してください。")
        if kind == "instruction":
            _change_rule(state, record["text"], record["before"])
        else:
            if not profile.research or state.get("scope") != scope:
                raise ValueError("研究の参照先を確認できません。")
            action = {"add": "delete", "delete": "add", "edit": "edit"}[record["action"]]
            docs = research_memory.documents(profile.work_dir)
            updated = research_memory.apply_auto_lesson(profile.work_dir, fingerprint(docs), action,
                                                        record["text"], record["before"])
            if fingerprint(docs) == state.get("fingerprint"):
                state["fingerprint"] = fingerprint(updated)
        history[pos]["undone"] = True


def tool(client, owner, channel, scope, profile, seen, *, offset=0, undo=None):
    """同じ依頼で一覧に返した変更だけを、最新の権限と状態でもう一度照合する。"""
    from . import controls

    admin = controls.is_admin(channel, owner, external=profile.external)
    if profile.external or owner not in config.ALLOWED_USER_IDS or not (profile.research or admin):
        raise ValueError("このチャンネルでは棚卸しを確認できません。")
    items = sorted(_history(client, owner, channel, scope, admin), key=lambda r: r["at"], reverse=True)
    if undo is not None:
        selected = next((r for r in items if r["id"] == undo and not r["undone"]), None)
        if not selected or undo not in seen:
            raise ValueError("現在の一覧で戻す対象を確認してください。")
        _undo(client, owner, channel, scope, profile, selected)
        seen.remove(undo)
        return json.dumps({"undone": undo})
    page = []
    for row in items[offset:offset + 12]:
        local = datetime.fromtimestamp(row["at"], ZoneInfo(config.SCHEDULE_TIMEZONE))
        page.append({k: v for k, v in row.items() if k not in ("owner", "at")} | {"date": local.isoformat()})
        if not row["undone"]:
            seen.add(row["id"])
    result = {"changes": page}
    if offset + len(page) < len(items):
        result["next_offset"] = offset + len(page)
    return json.dumps(result, ensure_ascii=False)
