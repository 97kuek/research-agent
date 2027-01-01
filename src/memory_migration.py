"""旧版の SQLite、単一の Markdown を一度だけ読み、個人と研究室の記録に分ける。"""

import hashlib
import hmac
import json
import os
import sqlite3
import stat
import time
from contextlib import closing


def _normalize(records):
    """旧版の呼び名と話し方を、本人が指定した返信の好みに移す。"""
    for item in records:
        if item["kind"] in ("nickname", "preference"):
            section = "呼び名" if item["kind"] == "nickname" else "返信の好み"
            item.update(kind="personal", section=section, use="style", basis="stated")
    return records


def _private(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        raise PermissionError("旧メモリーと鍵の保護状態を確認してください。")


def load(database, keys):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    _private(database)
    path = keys / hashlib.sha256(os.fsencode(database.parent)).hexdigest()
    _private(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        key = file.read(33)
    if len(key) != 32:
        raise ValueError("旧メモリーの鍵を確認してください。")
    index = hmac.digest(key, b"memory/index/v1", "sha256")
    cipher = AESGCM(hmac.digest(key, b"memory/encryption/v1", "sha256"))

    def tag(*parts):
        return hmac.digest(index, json.dumps(parts).encode(), "sha256")

    records, posts = [], []
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        rows = dict(db.execute("SELECT id,data FROM records"))
    if not hmac.compare_digest(rows.pop(b"check", b""), tag("check")):
        raise ValueError("旧メモリーの鍵が保存時と異なります。")
    for bucket, data in rows.items():
        values = json.loads(cipher.decrypt(data[:12], data[12:], bucket))
        for name, item in values.items():
            if isinstance(item, list):
                posts.append((bucket, name, item))
            elif item["kind"] in ("nickname", "preference", "shared") and item["status"] in ("active", "pending"):
                records.append(item)
    # 旧版はチャンネルの識別子だけを保存。対応を確認できない投稿も再検索から外す。
    known = {channel for row in records for channel in row["targets"]}
    threads = database.parent.parent / "threads.sqlite3"
    if threads.is_file():
        with closing(sqlite3.connect(threads.as_uri() + "?mode=ro", uri=True)) as db:
            known.update(key.split(":", 1)[0] for key, in db.execute("SELECT key FROM threads") if not key.startswith("_"))
    channels = {tag("excluded", channel): channel for channel in known}
    excluded = {}
    for bucket, team, ids in posts:
        excluded.setdefault((team, channels.get(bucket, "*")), []).extend(ids)
    return _normalize(records), excluded


def migrate(store, directory, keys):
    database = directory / "memory.sqlite3"
    backup = directory / "memory.sqlite3.bak"
    if backup.exists() or backup.is_symlink():
        raise FileExistsError("旧メモリーと退避ファイルの両方があるため移行を止めました。")
    store.import_legacy(*load(database, keys))
    database.rename(backup)


_INVALID = "旧メモリーの保存形式を確認してください。"


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _footer(lines):
    # 本文だけは直接編集できる。管理情報の誤編集やファイルの途中切れを検出する。
    metadata = "\n".join(line for line in lines if line and line != ">" and not line.startswith("> "))
    return f"<!-- metadata: {_digest(metadata)} -->"


def parse_legacy(raw):
    lines = raw.rstrip("\n").split("\n")
    if lines.pop() != _footer(lines):
        raise ValueError(_INVALID)
    records, excluded = [], {}
    body = None
    for line in lines:
        if line == ">" or line.startswith("> "):
            if body is None:
                raise ValueError(_INVALID)
            body.append(line[2:])
        elif line.startswith("<!-- "):
            item = json.loads(line[5:-4])
            body = item["text"] = []
            records.append(item)
        elif line:
            body = None
            if line.startswith("- "):
                team, channel, posts = json.loads(line[2:])
                excluded[team, channel] = posts

    replacing = {item.get("replaces") for item in records}
    for item in records:
        text = item["text"] = "\n".join(item["text"])
        if _digest(text) == item.pop("text_sha256"):
            continue
        if (not text.strip() or "\0" in text or len(text) > (60 if item["kind"] == "nickname" else 1000)
                or item["id"] in replacing):
            raise ValueError(_INVALID)
        # 編集前の承認ボタンや配信待ちの返信は使わせない。共有文は再承認が必要。
        item.update(version=item["version"] + 1, updated=int(time.time()))
        if item["kind"] == "shared":
            item.update(status="pending", approver="")
            item.setdefault("requested_by", item["owner"])
    return _normalize(records), excluded
