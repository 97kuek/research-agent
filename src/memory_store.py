"""本人のメモリー、研究室の共有事項、再検索から外す投稿 ID を扱う。"""

import secrets
import time
from pathlib import Path

from .memory import check_content
from .memory_markdown import group, open_memory

_STALE = "メモリーが変わりました。今の設定をもう一度確認してください。"


def _check(value, length=500):
    if not isinstance(value, str) or not value.strip() or len(value) > length or "\0" in value:
        raise ValueError("メモリーの内容と保存先を確認してください。")
    return value


class Store:
    """個人欄は本人ごとに、共有事項はワークスペースごとに扱う。

    Slack の本人確認、管理者の資格と参加状況の検査は呼び出し元が行う。
    """

    def __init__(self, directory: Path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._directory = directory
        with open_memory(directory, create=True):
            pass

    def import_legacy(self, records, excluded):
        """既存の項目と除外 ID を一括で移す。途中で止まった場合は同じ内容に限り再試行できる。"""
        expected = group(records)
        with open_memory(self._directory, write=True) as (buckets, posts):
            if (buckets or posts) and (buckets != expected or posts != excluded):
                raise ValueError("移行先に別のメモリーがあります。")
            buckets.update(expected)
            posts.update(excluded)
        with open_memory(self._directory) as (buckets, posts):
            if buckets != expected or posts != excluded:
                raise ValueError("移行後のメモリーを確認できません。")

    def _items(self, buckets, team, owner=None):
        bucket = _check(team), owner
        now = time.time()
        values = {k: v for k, v in buckets.get(bucket, {}).items()
                  if v["kind"] in ("personal", "shared")
                  and v["status"] in ("active", "pending") and (not v["expires"] or v["expires"] > now)}
        # 変更元が失効した共有案も一覧と承認の対象から外す。
        return bucket, {k: v for k, v in values.items() if "replaces" not in v or v["replaces"] in values}

    def personal(self, team, owner, *, channel=None, scope=None):
        """本人の棚卸しは全件、会話は今の研究で有効な設定だけを読む。"""
        if channel is not None:
            _check(scope)
        with open_memory(self._directory, team=team, owner=owner) as (buckets, _):
            return self._personal(buckets, team, owner, channel, scope)

    def _personal(self, buckets, team, owner, channel, scope):
        _, entries = self._items(buckets, team, _check(owner))
        return [v for v in entries.values() if v["kind"] == "personal" and v["status"] == "active"
                and (channel is None or not v["targets"] or v["targets"] == {channel: scope})]

    def visible(self, team, channel, scope, owner=None):
        """この研究で有効な本人の設定と共有事項を同じ版から読む。"""
        _check(scope)
        with open_memory(self._directory, team=team, owner=owner, include_shared=True) as (buckets, _):
            personal = self._personal(buckets, team, owner, channel, scope) if owner else []
            _, shared = self._items(buckets, team)
            return personal, [v for v in shared.values() if v["status"] == "active" and v["targets"].get(channel) == scope]

    def shared(self, team, channel, scope):
        return self.visible(team, channel, scope)[1]

    def shared_items(self, team):
        """共有の申請と承認済みの文をまとめて確認する。"""
        with open_memory(self._directory, team=team) as (buckets, _):
            _, items = self._items(buckets, team)
            return items.values()

    def pending(self, team):
        return [v for v in self.shared_items(team) if v["status"] == "pending"]

    def _nightly_change(self, buckets, team, owner, targets, ref, text, *, restore=None):
        """夜間の整理と取り消しは、同じ研究・本人の自動記録だけを変更する。"""
        _check(owner)
        channel, scope = next(iter(targets.items()))
        source = f"{_check(channel)}:{_check(scope)}"
        bucket, items = self._items(buckets, team)
        records = buckets.setdefault(bucket, {})
        old = {}
        if ref is not None:
            if not isinstance(ref, (list, tuple)) or len(ref) != 2 or not isinstance(ref[0], str):
                raise ValueError(_STALE)
            old = self._current(items, owner, *ref, admin=False)
            if (not old.get("nightly") or old["status"] != "active" or old["targets"] != targets
                    or old["source"] != source or old["expires"]
                    or any(row.get("replaces") == old["id"] for row in items.values())):
                raise ValueError(_STALE)
        if text:
            if not _check(text, 1000).isprintable() or text.strip() != text:
                raise ValueError("共有する内容を1行で指定してください。")
            check_content(text)
            if any(row["targets"].get(channel) == scope and row["text"] == text for row in items.values()):
                raise ValueError("同じ共有事項か申請があります。")

        if restore:
            # 削除した項目を復元しても、以前の版を参照した操作は失効したままにする。
            key, version = restore["row_id"], restore["version"] + 1
            if key in records:
                raise ValueError(_STALE)
        else:
            key = old["id"] if old else secrets.token_hex(16)
            version = old.get("version", 0) + 1
        if text:
            records[key] = dict(id=key, team=team, owner=owner, targets=targets, source=source, version=version,
                                text=text, updated=int(time.time()), expires=0, status="active", kind="shared",
                                nightly=True, approver="")
        else:
            del records[key]
        return key, version, old.get("text", "")

    def nightly(self, team, owner, channel, scope, action, before, text, *, reason="", at=None):
        """共有先を固定して自動反映し、履歴の ID だけを返す。"""
        if (action not in ("add", "edit", "delete") or (action == "add") != (before is None)
                or not isinstance(text, str) or (action == "delete") != (text == "")):
            raise ValueError("共有事項の変更内容を確認してください。")
        check_content(reason)
        targets = {channel: scope}
        with open_memory(self._directory, team=team, write=True, history=True) as (buckets, _, events):
            key, version, previous = self._nightly_change(buckets, team, owner, targets, before, text)
            event = secrets.token_hex(16)
            events[event] = dict(id=event, owner=owner, targets=targets, row_id=key, version=version, kind="shared",
                                 action=action, before=previous, text=text, reason=reason, undone=False,
                                 at=int(time.time()) if at is None else at)
        return {"id": event}

    def nightly_history(self, team, owner, channel, scope):
        fields = ("id", "kind", "action", "before", "text", "reason", "at", "undone")
        with open_memory(self._directory, team=team, history=True) as (_, _, events):
            return [{k: event[k] for k in fields} for event in events.values()
                    if event["owner"] == owner and event["targets"] == {channel: scope}]

    def shared_review_count(self, team, targets, start, end):
        """週報には今も対象の研究で有効な変更の件数だけを返す。"""
        with open_memory(self._directory, team=team, history=True) as (_, _, events):
            return sum(1 for event in events.values()
                       if not event["undone"] and start <= event["at"] < end
                       and event["targets"].items() <= targets.items())

    def undo_nightly(self, team, owner, channel, scope, handle):
        with open_memory(self._directory, team=team, write=True, history=True) as (buckets, _, events):
            event = events.get(_check(handle.get("id"))) if isinstance(handle, dict) else None
            if (not event or event["undone"] or event["owner"] != owner or event["targets"] != {channel: scope}):
                raise ValueError(_STALE)
            restore = event["action"] == "delete"
            ref = None if restore else [event["row_id"], event["version"]]
            key, version, _ = self._nightly_change(buckets, team, owner, event["targets"], ref, event["before"],
                                                   restore=event if restore else None)
            # 復元した文を残した直前の変更だけ、新しい版で引き続き取り消せるようにする。
            if event["before"]:
                previous = next((row for row in reversed(events.values())
                                 if row is not event and row["row_id"] == key and not row["undone"]), None)
                if (previous and previous["owner"] == owner and previous["targets"] == event["targets"]
                        and previous["text"] == event["before"]):
                    previous["version"] = version
            # 取り消した本文や理由が次の回答に再登場しないよう、変更の記録だけを残す。
            event.update(undone=True, before="", text="", reason="")

    @staticmethod
    def _current(items, actor, id, version, admin):
        item = items.get(id)
        if (not item or (item["owner"] != actor and not (admin and item["kind"] == "shared"))
                or type(version) is not int or item["version"] != version):
            raise ValueError(_STALE)
        return item

    def get(self, team, owner, id, *, admin=False, shared=False):
        _check(owner)
        document_owner = None if shared else owner
        with open_memory(self._directory, team=team, owner=document_owner) as (buckets, _):
            _, items = self._items(buckets, team, document_owner)
            item = items.get(id)
            if item and (item["owner"] == owner or (admin and item["kind"] == "shared")):
                return item
            return None

    def _approve(self, items, item, actor):
        """変更案の承認まで元の共有文を有効にし、承認後に古いボタンを全て失効させる。"""
        if "replaces" in item:
            base = self._current(items, actor, item.pop("replaces"), item.pop("base_version"), True)
            item.update(id=base["id"], version=base["version"] + 1)
        for other in list(items.values()):
            if other.get("replaces") == item["id"]:
                del items[other["id"]]
        item.pop("requested_by", None)
        item.update(status="active", approver=actor)

    def save(self, team, owner, kind, text, *, targets=None, source="", expires=0, id=None,
             version=None, admin=False, section=None, use=None, basis=None):
        _check(owner)
        text = _check(text, 1000).strip()
        if source != "":
            _check(source)
        if targets is None:
            targets = {}
        if (not isinstance(targets, dict) or kind not in ("personal", "shared")
                or (kind == "personal" and len(targets) > 1)
                or (kind == "shared" and not targets)
                or (id is None) != (version is None) or type(expires) is not int or (expires and expires <= time.time())):
            raise ValueError("メモリーの種類、共有先、期限を確認してください。")
        targets = {_check(k): _check(v) for k, v in targets.items()}
        with open_memory(self._directory, write=True, team=team, owner=owner if kind == "personal" else None) as (buckets, _):
            bucket, items = self._items(buckets, team, None if kind == "shared" else owner)
            # 管理者も他の人の共有事項を編集できる。公開には別途承認を要する。
            old = self._current(items, owner, id, version, admin) if id is not None else None
            if old and old["kind"] != kind:
                raise ValueError(_STALE)
            if kind == "personal":
                prior = old or {}
                section = _check(section or prior.get("section", "プロフィール"), 60).strip()
                use = use or prior.get("use", "context")
                basis = basis or prior.get("basis", "stated")
                if (not section.isprintable() or use not in ("style", "context")
                        or basis not in ("stated", "inferred")
                        or basis == "inferred" and prior.get("basis") == "stated"):
                    raise ValueError("個人メモリーの見出し、使い方、根拠を確認してください。")
            check_content(text, section)
            # 共有先の維持・縮小では、確認済みの文と期限をそのまま使える。
            unchanged = (old and kind == "shared" and old["text"] == text
                         and old["source"] == source and old["expires"] == expires)
            if unchanged and targets == old["targets"]:
                return old
            reducing = unchanged and old["status"] == "active" and targets.items() < old["targets"].items()
            for row in list(items.values()):
                if row["kind"] != kind or row["id"] == id:
                    continue
                if row["owner"] == owner and row["text"] == text:
                    if not old and row["targets"] == targets and row["expires"] == expires:
                        if kind == "shared" and row["source"] == source:
                            return row
                        if kind == "personal" and row["use"] == use:
                            if row["basis"] == "inferred" and basis == "stated":
                                row.update(basis=basis, section=section, source=source, updated=int(time.time()),
                                           version=row["version"] + 1)
                            return row
                if old and row.get("replaces") == id and not reducing:
                    raise ValueError("すでに変更案があるため、その案を確認してください。")
            item = dict(old or {})
            if kind == "shared" and old and old["status"] == "active" and not reducing:
                item = dict(replaces=id, base_version=version, owner=old["owner"])
            item.update(id=item.get("id") or secrets.token_hex(16), version=item.get("version", 0) + 1,
                        team=team, owner=item.get("owner") or owner, kind=kind, text=text, targets=targets,
                        source=source, expires=expires, updated=int(time.time()), approver="",
                        status="active")
            if kind == "shared":
                if reducing:
                    self._approve(items, item, old["approver"])
                else:
                    item.update(status="pending", requested_by=owner)
            else:
                item.update(section=section, use=use, basis=basis)
            items[item["id"]] = item
            buckets[bucket] = items
            return item

    def review(self, team, owner, expected, drop, *, at):
        """整理する前の文と、整理直後の版を本人・適用範囲ごとに残す。"""
        with open_memory(self._directory, write=True, team=team, owner=owner, history=True) as (buckets, _, events):
            bucket, items = self._items(buckets, team, _check(owner))
            if ({k: v["version"] for k, v in items.items()} != expected
                    or not set(drop) <= items.keys()):
                return False
            if drop:
                remaining = buckets[bucket] = {k: v for k, v in items.items() if k not in drop}
                groups = {}
                for i, (key, row) in enumerate(items.items()):
                    if key in drop:
                        groups.setdefault(tuple(row["targets"].items()), []).append((i, row))
                for scope, rows in groups.items():
                    targets = dict(scope)
                    after = {k: v["version"] for k, v in remaining.items() if v["targets"] == targets}
                    key = secrets.token_hex(16)
                    events[key] = dict(id=key, at=at, kind="personal", count=len(rows),
                                       targets=targets, rows=rows, after=after, undone=False)
            return True

    def review_history(self, team, owner, channel, scope):
        """個人の整理履歴は、会話に出せる時刻と件数だけを返す。"""
        with open_memory(self._directory, team=team, owner=_check(owner), history=True) as (_, _, events):
            return [{k: event[k] for k in ("id", "at", "kind", "count", "undone")} for event in events.values()
                    if event["kind"] == "personal" and event["targets"] in ({}, {channel: scope})]

    def undo_review(self, team, owner, channel, scope, change_id):
        """整理後の訂正・失効があれば、その範囲の古いメモを復活させない。"""
        with open_memory(self._directory, write=True, team=team, owner=owner, history=True) as (buckets, _, events):
            event = events.get(_check(change_id))
            if (not event or event["kind"] != "personal" or event["undone"] or not event.get("rows")
                    or event["targets"] not in ({}, {channel: scope})):
                raise ValueError(_STALE)
            bucket, items = self._items(buckets, team, _check(owner))
            targets = event["targets"]
            versions = {k: v["version"] for k, v in items.items() if v["targets"] == targets}
            if versions != event["after"]:
                raise ValueError(_STALE)
            restored = list(items.items())
            for i, row in event.pop("rows"):
                if (row["owner"] != owner or row["team"] != team or row["targets"] != targets
                        or row["id"] in items or row["expires"] and row["expires"] <= time.time()):
                    raise ValueError(_STALE)
                check_content(row["text"], row["section"])
                row["version"] += 1
                versions[row["id"]] = row["version"]
                restored.insert(i, (row["id"], row))
            buckets[bucket] = dict(restored)
            event["undone"] = True
            del event["after"]
            return tuple(targets.items()), versions

    def decide(self, team, admin, id, version, approve):
        with open_memory(self._directory, write=True, team=team) as (buckets, _):
            bucket, items = self._items(buckets, team)
            item = self._current(items, _check(admin), id, version, True)
            if item["status"] != "pending" or type(approve) is not bool:
                raise ValueError(_STALE)
            del items[id]
            if approve:
                self._approve(items, item, admin)
                item.update(updated=int(time.time()), version=version + 1 if item["id"] == id else item["version"])
                items[item["id"]] = item
            buckets[bucket] = items
            return item if approve else None

    def delete(self, team, owner, id, version, *, admin=False, shared=False):
        _check(owner)
        document_owner = None if shared else owner
        with open_memory(self._directory, write=True, team=team, owner=document_owner, history=True) as (buckets, _, events):
            bucket, items = self._items(buckets, team, document_owner)
            item = self._current(items, owner, id, version, admin)
            # 忘れてほしいと頼まれたら、同じ内容を含み得る復元用の控えも外す。
            for key, event in list(events.items()):
                if shared and event.get("row_id") == id:
                    del events[key]
                elif not shared and event["targets"] == item["targets"]:
                    event.pop("rows", None)
                    event.pop("after", None)
            buckets[bucket] = {k: v for k, v in items.items() if k != id and v.get("replaces") != id}

    def exclude(self, team, channel, ts, *followups):
        """設定時の投稿を、設定の削除後も会話の引き継ぎや検索から外す。"""
        with open_memory(self._directory, write=True, team=team, channel=channel) as (_, excluded):
            key = _check(team), _check(channel)
            ids = dict.fromkeys(excluded.get(key, ()))
            for stamp in (ts, *followups):
                ids[_check(stamp)] = None
            excluded[key] = list(ids)

    def excluded(self, team, channel):
        with open_memory(self._directory, team=team, channel=channel) as (_, excluded):
            # 移行元でチャンネルを特定できなかった投稿はワークスペース全体で除外する。
            return set(excluded.get((team, channel), [])).union(excluded.get((team, "*"), []))
