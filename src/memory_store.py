"""本人のメモリー、研究室の共有事項、再検索から外す投稿 ID を扱う。"""

import secrets
import time
from pathlib import Path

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

    def own(self, team, owner):
        with open_memory(self._directory, team=team, owner=owner) as (buckets, _):
            _, personal = self._items(buckets, team, _check(owner))
            _, shared = self._items(buckets, team)
            return list(personal.values()) + [v for v in shared.values() if v["owner"] == owner]

    def visible(self, team, channel, scope, owner=None):
        """この研究で有効な本人の設定と共有事項を同じ版から読む。"""
        _check(scope)
        with open_memory(self._directory, team=team, owner=owner) as (buckets, _):
            personal = self._items(buckets, team, _check(owner))[1] if owner else {}
            _, shared = self._items(buckets, team)
            return (
                [v for v in personal.values() if v["kind"] == "personal" and v["status"] == "active"
                 and (not v["targets"] or v["targets"] == {channel: scope})],
                [v for v in shared.values() if v["status"] == "active" and v["targets"].get(channel) == scope],
            )

    def shared(self, team, channel, scope):
        return self.visible(team, channel, scope)[1]

    def pending(self, team):
        with open_memory(self._directory, team=team) as (buckets, _):
            _, items = self._items(buckets, team)
            return [v for v in items.values() if v["status"] == "pending"]

    @staticmethod
    def _current(items, actor, id, version, admin):
        item = items.get(id)
        if (not item or (item["owner"] != actor and not (admin and item["kind"] == "shared"))
                or type(version) is not int or item["version"] != version):
            raise ValueError(_STALE)
        return item

    def _find(self, buckets, team, owner, id):
        private = self._items(buckets, team, _check(owner))
        return private if id in private[1] else self._items(buckets, team)

    def get(self, team, owner, id, *, admin=False):
        with open_memory(self._directory, team=team, owner=owner) as (buckets, _):
            _, items = self._find(buckets, team, owner, id)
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
            # 共有先を減らすだけなら、管理者が確認した本文と期限をそのまま使える。
            reducing = (old and kind == "shared" and old["status"] == "active" and old["text"] == text
                        and old["source"] == source and old["expires"] == expires
                        and targets.items() < old["targets"].items())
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

    def review(self, team, owner, expected, drop):
        """確認中に本人が訂正したら、その人の棚卸しを丸ごと見送る。"""
        with open_memory(self._directory, write=True, team=team, owner=owner) as (buckets, _):
            bucket, items = self._items(buckets, team, _check(owner))
            if ({k: v["version"] for k, v in items.items()} != expected
                    or not set(drop) <= items.keys()):
                return False
            if drop:
                buckets[bucket] = {k: v for k, v in items.items() if k not in drop}
            return True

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

    def delete(self, team, owner, id, version, *, admin=False):
        with open_memory(self._directory, write=True, team=team, owner=owner) as (buckets, _):
            bucket, items = self._find(buckets, team, owner, id)
            self._current(items, owner, id, version, admin)
            buckets[bucket] = {k: v for k, v in items.items() if k != id and v.get("replaces") != id}

    def exclude(self, team, channel, ts):
        """設定時の投稿を、設定の削除後も会話の引き継ぎや検索から外す。"""
        with open_memory(self._directory, write=True, team=team, channel=channel) as (_, excluded):
            ids = excluded.setdefault((_check(team), _check(channel)), [])
            if _check(ts) not in ids:
                ids.append(ts)

    def excluded(self, team, channel):
        with open_memory(self._directory, team=team, channel=channel) as (_, excluded):
            # 移行元でチャンネルを特定できなかった投稿はワークスペース全体で除外する。
            return set(excluded.get((team, channel), [])).union(excluded.get((team, "*"), []))
