"""Notion の接続先を Slack 利用者・研究チャンネルごとに管理する。認証情報は Bot 内だけで使う。"""

import hashlib
import secrets
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID


@dataclass(frozen=True)
class Binding:
    key: str
    source_id: str
    name: str
    write: bool
    kind: str = "database"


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
        self._path.touch(mode=0o600, exist_ok=True)
        if self._path.stat().st_mode & 0o077:
            raise PermissionError("Notion の接続先の記録を本人だけが読めるよう設定してください。")
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts(
                    owner TEXT PRIMARY KEY, fingerprint BLOB NOT NULL, version TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS bindings(
                    owner TEXT REFERENCES accounts(owner) ON DELETE CASCADE, channel TEXT NOT NULL,
                    source_id TEXT NOT NULL, key TEXT UNIQUE NOT NULL, name TEXT NOT NULL, writable INTEGER NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'database',
                    PRIMARY KEY(owner, channel, source_id));
                CREATE TABLE IF NOT EXISTS read_only(
                    owner TEXT, channel TEXT, source_id TEXT, PRIMARY KEY(owner, channel, source_id));
                BEGIN IMMEDIATE;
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

    @contextmanager
    def _db(self, *, write=False):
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

    def access_token(self, owner, *, version=None):
        current = self.version(owner)
        if not current or (version is not None and version != current):
            raise ValueError("Notion の接続設定を確認してください。")
        return self._tokens[owner]

    def bindings(self, owner, channel):
        with self._db() as db:
            rows = db.execute("""SELECT key, source_id, name, writable, kind FROM bindings JOIN accounts USING(owner)
                                 WHERE owner=? AND channel=? AND fingerprint=? ORDER BY name, key""",
                              (owner, channel, self._fingerprints.get(owner)))
            return [Binding(key, source_id, name, bool(write), kind) for key, source_id, name, write, kind in rows]

    @staticmethod
    def _take_read_only(db, owner, channel, source):
        return db.execute("""DELETE FROM read_only WHERE owner=? AND channel=? AND source_id=? RETURNING 1""",
                          (owner, channel, source)).fetchone() is not None

    def bind(self, owner, channel, source_id, name, write=False, *, version, kind="database"):
        if (not channel or not isinstance(write, bool) or not name.strip() or len(name) > 200
                or kind not in ("database", "page")):
            raise ValueError("Notion の接続先を確認してください。")
        source_id = str(UUID(source_id))
        with self._db(write=True) as db:
            if not version or version != self._version(db, owner):
                raise ValueError("Notion の接続設定が変わりました。もう一度選択してください。")
            self._take_read_only(db, owner, channel, source_id)
            # 名前の変更は引き継ぐ。接続先の種類・書き込み権限の変更後は、以前のキーで操作させない。
            row = db.execute("""INSERT INTO bindings VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(owner, channel, source_id) DO UPDATE SET name=excluded.name,
                    key=CASE WHEN kind=excluded.kind AND writable=excluded.writable THEN key ELSE excluded.key END,
                    writable=excluded.writable, kind=excluded.kind
                RETURNING key""", (owner, channel, source_id, secrets.token_hex(16), name, write, kind)).fetchone()
            return Binding(row[0], source_id, name, write, kind)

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
                write = not self._take_read_only(db, owner, channel, source)
                row = db.execute("""INSERT INTO bindings VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(owner, channel, source_id) DO UPDATE SET name=excluded.name
                    WHERE kind=excluded.kind RETURNING key, writable""",
                    (owner, channel, source, secrets.token_hex(16), item["title"], write, kind)).fetchone()
                if row:
                    found.append({"database": row[0], "title": item["title"], "kind": kind, "write": bool(row[1])})
        return found

    def unbind(self, owner, channel, key):
        with self._db(write=True) as db:
            removed = db.execute("DELETE FROM bindings WHERE owner=? AND channel=? AND key=?",
                                 (owner, channel, key)).rowcount
            if removed:
                # 閲覧済みの本文を含む CLI セッションを次回再開しない。
                db.execute("UPDATE accounts SET version=? WHERE owner=?", (secrets.token_hex(16), owner))
            return bool(removed)
