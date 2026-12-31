"""本人ごとのメモ、研究室の共有事項、再検索から外す投稿 ID を Bot だけで扱う。"""

import hmac
import json
import os
import secrets
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_STALE = "メモリーが更新されたか、期限が過ぎました。一覧から選び直してください。"


def _check(value, length=500):
    if not isinstance(value, str) or not value.strip() or len(value) > length or "\0" in value:
        raise ValueError("メモリーの内容と保存先を確認してください。")
    return value


class Store:
    """個人欄はワークスペースと本人の組ごとに、共有事項はワークスペースごとに暗号化する。

    Slack の本人確認、管理者の資格と参加状況の検査は呼び出し元が行う。
    読み出しから版の照合、書き換えまで一つのトランザクションにまとめる。
    """

    def __init__(self, directory: Path, key: bytes):
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("メモリーの鍵を確認してください。")
        self._cipher = AESGCM(hmac.digest(key, b"memory/encryption/v1", "sha256"))
        self._index = hmac.digest(key, b"memory/index/v1", "sha256")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._path = directory / "memory.sqlite3"
        self._private(directory, stat.S_ISDIR)
        try:
            self._path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
        with self._db(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS records (id BLOB PRIMARY KEY, data BLOB NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS dismissed (id BLOB PRIMARY KEY)")
            # 違う鍵で起動したとき、空の保存先と誤認して別の記録を作らない。
            check = self._tag("check")
            db.execute("INSERT OR IGNORE INTO records VALUES (?, ?)", (b"check", check))
            saved = db.execute("SELECT data FROM records WHERE id=?", (b"check",)).fetchone()[0]
            if not hmac.compare_digest(saved, check):
                raise ValueError("メモリーの鍵が保存時と異なります。")

    @staticmethod
    def _private(path, expected_type):
        info = path.lstat()
        if (not expected_type(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
            raise PermissionError("メモリーの保存先を本人だけが読めるよう設定してください。")

    @contextmanager
    def _db(self, *, write=False):
        self._private(self._path.parent, stat.S_ISDIR)
        self._private(self._path, stat.S_ISREG)
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def _tag(self, *parts):
        return hmac.digest(self._index, json.dumps(parts).encode(), "sha256")

    def _load(self, db, bucket):
        row = db.execute("SELECT data FROM records WHERE id=?", (bucket,)).fetchone()
        if not row:
            return {}
        data = row[0]
        return json.loads(self._cipher.decrypt(data[:12], data[12:], bucket))

    def _write(self, db, bucket, values):
        nonce = secrets.token_bytes(12)
        data = json.dumps(values, ensure_ascii=False).encode()
        sealed = nonce + self._cipher.encrypt(nonce, data, bucket)
        db.execute("INSERT OR REPLACE INTO records VALUES (?,?)", (bucket, sealed))

    def _items(self, db, team, owner=None):
        _check(team)
        bucket = self._tag("shared", team) if owner is None else self._tag("personal", team, _check(owner))
        now = time.time()
        values = {k: v for k, v in self._load(db, bucket).items() if not v["expires"] or v["expires"] > now}
        # 変更元が失効した共有案も一覧と承認の対象から外す。
        return bucket, {k: v for k, v in values.items() if "replaces" not in v or v["replaces"] in values}

    def own(self, team, owner):
        with self._db() as db:
            _, personal = self._items(db, team, _check(owner))
            _, shared = self._items(db, team)
            return list(personal.values()) + [v for v in shared.values() if v["owner"] == owner]

    def shared(self, team, channel, scope):
        _check(scope)
        with self._db() as db:
            _, items = self._items(db, team)
            return [v for v in items.values() if v["status"] == "active" and v["targets"].get(channel) == scope]

    def pending(self, team):
        with self._db() as db:
            _, items = self._items(db, team)
            return [v for v in items.values() if v["status"] == "pending"]

    @staticmethod
    def _current(items, actor, id, version, admin):
        item = items.get(id)
        if (not item or (item["owner"] != actor and not (admin and item["kind"] == "shared"))
                or type(version) is not int or item["version"] != version):
            raise ValueError(_STALE)
        return item

    def _find(self, db, team, owner, id):
        private = self._items(db, team, _check(owner))
        return private if id in private[1] else self._items(db, team)

    def get(self, team, owner, id, *, admin=False):
        with self._db() as db:
            _, items = self._find(db, team, owner, id)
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
        item.update(status="active", approver=actor)

    def _dismissal(self, team, owner, text):
        return self._tag("dismissed", team, owner, " ".join(text.split()))

    def save(self, team, owner, kind, text, *, targets=None, source="", expires=0, id=None,
             version=None, admin=False, suggested=False):
        _check(owner)
        text = _check(text, 60 if kind == "nickname" else 1000).strip()
        if source != "":
            _check(source)
        if targets is None:
            targets = {}
        if (not isinstance(targets, dict) or kind not in ("note", "nickname", "preference", "shared")
                or (kind == "note" and targets) or (kind == "nickname" and len(targets) != 1)
                or (kind == "shared" and not targets) or (suggested and (kind != "preference" or id is not None))
                or (id is None) != (version is None) or type(expires) is not int or (expires and expires <= time.time())):
            raise ValueError("メモリーの種類、共有先、期限を確認してください。")
        targets = {_check(k): _check(v) for k, v in targets.items()}
        with self._db(write=True) as db:
            bucket, items = self._items(db, team, None if kind == "shared" else owner)
            old = self._current(items, owner, id, version, admin) if id is not None else None
            if old and old["kind"] != kind:
                raise ValueError(_STALE)
            # 共有先を減らすだけなら、管理者が確認した本文と期限をそのまま使える。
            reducing = (old and kind == "shared" and old["status"] == "active" and old["text"] == text
                        and old["source"] == source and old["expires"] == expires
                        and targets.items() < old["targets"].items())
            if suggested and db.execute("SELECT 1 FROM dismissed WHERE id=?",
                                        (self._dismissal(team, owner, text),)).fetchone():
                return None
            for row in list(items.values()):
                if row["kind"] != kind or row["id"] == id:
                    continue
                if row["owner"] == owner and row["text"] == text:
                    if suggested:
                        return None
                    if row["status"] == "suggested" and (not targets or row["targets"] == targets):
                        # 本人が先に同じ好みを登録した場合も、未確認の候補を残さない。
                        del items[row["id"]]
                        continue
                    if (not old and row["targets"] == targets and row["expires"] == expires
                            and row["status"] != "suggested" and (kind != "shared" or row["source"] == source)):
                        return row
                if kind == "nickname" and row["targets"].keys() == targets.keys():
                    if row["targets"] == targets:
                        raise ValueError("登録済みの呼び名を一覧から変更してください。")
                    # 研究フォルダを接続し直す前の呼び名は、この登録で失効する。
                    del items[row["id"]]
                if old and row.get("replaces") == id and not (admin or reducing):
                    raise ValueError("すでに変更案があるため、その案を確認してください。")
            item = dict(old or {})
            if kind == "shared" and old and old["status"] == "active" and not (admin or reducing):
                item = dict(replaces=id, base_version=version)
            item.update(id=item.get("id") or secrets.token_hex(16), version=item.get("version", 0) + 1,
                        team=team, owner=item.get("owner") or owner, kind=kind, text=text, targets=targets,
                        source=source, expires=expires, updated=int(time.time()), approver="",
                        status="suggested" if suggested else "active", seen=0)
            if kind == "shared":
                if admin or reducing:
                    self._approve(items, item, owner if admin else old["approver"])
                else:
                    item["status"] = "pending"
            items[item["id"]] = item
            self._write(db, bucket, items)
            return item

    def decide(self, team, admin, id, version, approve):
        with self._db(write=True) as db:
            bucket, items = self._items(db, team)
            item = self._current(items, _check(admin), id, version, True)
            if item["status"] != "pending" or type(approve) is not bool:
                raise ValueError(_STALE)
            del items[id]
            if approve:
                self._approve(items, item, admin)
                item.update(updated=int(time.time()), version=version + 1 if item["id"] == id else item["version"])
                items[item["id"]] = item
            self._write(db, bucket, items)
            return item if approve else None

    def delete(self, team, owner, id, version, *, admin=False):
        with self._db(write=True) as db:
            bucket, items = self._find(db, team, owner, id)
            item = self._current(items, owner, id, version, admin)
            if item["kind"] == "preference":
                db.execute("INSERT OR IGNORE INTO dismissed VALUES (?)", (self._dismissal(team, owner, item["text"]),))
            self._write(db, bucket, {k: v for k, v in items.items() if k != id and v.get("replaces") != id})

    def mark_seen(self, team, owner, id, version):
        with self._db(write=True) as db:
            bucket, items = self._items(db, team, _check(owner))
            item = items.get(id)
            if item and item["version"] == version and item["status"] == "suggested":
                item["seen"] = 1
                self._write(db, bucket, items)

    def exclude(self, team, channel, ts):
        """設定時の投稿を、メモの削除後も会話の引き継ぎや検索から外す。"""
        bucket = self._tag("excluded", _check(channel))
        with self._db(write=True) as db:
            posts = self._load(db, bucket)
            ids = posts.setdefault(_check(team), [])
            if _check(ts) not in ids:
                ids.append(ts)
                self._write(db, bucket, posts)

    def excluded(self, team, channel):
        with self._db() as db:
            return set(self._load(db, self._tag("excluded", channel)).get(team, []))
