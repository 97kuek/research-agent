"""Notion の接続先を Slack 利用者・研究チャンネルごとに管理する。認証情報は Bot 内だけで使う。"""

import hashlib
import os
import secrets
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from .notion_api import NotionError


@dataclass(frozen=True)
class Binding:
    key: str
    source_id: str
    name: str
    write: bool
    kind: str


class Auth:
    def __init__(self, directory: Path, tokens: dict[str, str]):
        self._tokens = {user: token.strip() for user, token in tokens.items() if user and token.strip()}
        self._fingerprints = {user: hashlib.sha256(f"{user}\0{token}".encode()).digest()
                              for user, token in self._tokens.items()}
        private = directory / "notion"
        private.mkdir(mode=0o700, exist_ok=True, parents=True)
        self._path = private / "bindings.sqlite3"
        if private.is_symlink() or private.stat().st_mode & 0o077 or self._path.is_symlink():
            raise PermissionError("Notion の保存先を本人だけが読めるよう設定してください。")
        if not self._path.exists():
            self._path.touch(mode=0o600)
        self._file = self._path.stat()
        with self._db() as db:
            # 通常の会話でも接続を確認する。初期化と鍵の変更時だけ書き込む。
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            if ({"accounts", "bindings", "read_only", "used_targets"} <= tables
                    and dict(db.execute("SELECT owner, fingerprint FROM accounts")) == self._fingerprints):
                return
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS accounts(
                    owner TEXT PRIMARY KEY, fingerprint BLOB NOT NULL, version TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS bindings(
                    owner TEXT REFERENCES accounts(owner) ON DELETE CASCADE, channel TEXT NOT NULL,
                    source_id TEXT NOT NULL, key TEXT UNIQUE NOT NULL, name TEXT NOT NULL, writable INTEGER NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'database',
                    PRIMARY KEY(owner, channel, source_id));
                CREATE TABLE IF NOT EXISTS read_only(
                    owner TEXT, channel TEXT, source_id TEXT, PRIMARY KEY(owner, channel, source_id));
                CREATE TABLE IF NOT EXISTS used_targets(
                    key TEXT PRIMARY KEY REFERENCES bindings(key) ON DELETE CASCADE);
            """)
            # トークンの変更・削除時は全チャンネルの接続先と古い予約の権限を無効にする。
            for user, prior in db.execute("SELECT owner, fingerprint FROM accounts").fetchall():
                if prior != self._fingerprints.get(user):
                    # 閲覧制限だけを次の検索まで残し、古いキー・名前・予定の権限は引き継がない。
                    db.execute("""INSERT OR IGNORE INTO read_only SELECT owner, channel, source_id
                                  FROM bindings WHERE owner=? AND writable=0""", (user,))
                    db.execute("DELETE FROM accounts WHERE owner=?", (user,))
            for user, fingerprint in self._fingerprints.items():
                db.execute("INSERT OR IGNORE INTO accounts VALUES(?,?,?)", (user, fingerprint, secrets.token_hex(16)))

    def matches(self, path, tokens):
        return path == self._path and tokens == self._tokens and os.path.samestat(path.stat(), self._file)

    @contextmanager
    def _db(self, *, write=False):
        private = self._path.parent
        current = self._path.lstat()
        if (private.is_symlink() or private.stat().st_mode & 0o077 or self._path.is_symlink()
                or current.st_mode & 0o077 or not os.path.samestat(current, self._file)):
            raise PermissionError("Notion の保存先と権限を確認してください。")
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def _version(self, db, owner):
        row = db.execute("SELECT version FROM accounts WHERE owner=? AND fingerprint=?",
                         (owner, self._fingerprints.get(owner))).fetchone()
        return row[0] if row else None

    def version(self, owner):
        with self._db() as db:
            return self._version(db, owner)

    def credentials(self, owner):
        version = self.version(owner)
        return version, self._tokens[owner] if version else None

    def authorize(self, owner, channel, key, *, write=False):
        """1回の照会で現在の鍵、依頼者、チャンネル、保存先の権限を照合する。"""
        with self._db() as db:
            row = db.execute("""SELECT source_id, name, writable, kind FROM bindings JOIN accounts USING(owner)
                                WHERE key=? AND owner=? AND channel=? AND fingerprint=?""",
                             (key, owner, channel, self._fingerprints.get(owner))).fetchone()
        if row is None:
            raise NotionError("保存先を確認できません。Notion の共有設定を確認してから再検索してください。")
        source_id, name, writable, kind = row
        if write and not writable:
            raise NotionError("この保存先には以前の閲覧限定の設定が残っています。書き込みは行っていません。")
        return self._tokens[owner], Binding(key, source_id, name, bool(writable), kind)

    def remember(self, owner, channel, key):
        """実際に使った保存先だけを記録する。接続を変更した後の古いキーは残さない。"""
        with self._db(write=True) as db:
            db.execute("""INSERT OR IGNORE INTO used_targets
                          SELECT key FROM bindings JOIN accounts USING(owner)
                          WHERE key=? AND owner=? AND channel=? AND fingerprint=?""",
                       (key, owner, channel, self._fingerprints.get(owner)))

    def discover(self, owner, channel, items, *, kind, version):
        """検索結果にこの本人・チャンネルだけで使えるキーを付ける。以前の閲覧限定は維持する。"""
        if not channel or kind not in ("database", "page"):
            raise ValueError("Notion の保存先を確認してください。")
        found = []
        with self._db(write=True) as db:
            if not version or version != self._version(db, owner):
                raise ValueError("Notion の接続が変わりました。")
            for item in items:
                source = str(UUID(item["id"]))
                restricted = db.execute("""DELETE FROM read_only
                    WHERE owner=? AND channel=? AND source_id=? RETURNING 1""", (owner, channel, source)).fetchone()
                row = db.execute("""INSERT INTO bindings VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(owner, channel, source_id) DO UPDATE SET name=excluded.name
                    WHERE kind=excluded.kind RETURNING key, writable, key IN (SELECT key FROM used_targets)""",
                    (owner, channel, source, secrets.token_hex(16), item["title"], restricted is None, kind)).fetchone()
                if row:
                    found.append({"database": row[0], "title": item["title"], "kind": kind,
                                  "write": bool(row[1]), "used_before": bool(row[2]),
                                  **{k: item[k] for k in ("schema", "url", "database_url") if k in item}})
        return found
