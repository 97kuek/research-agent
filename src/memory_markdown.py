"""人物・研究室ごとに本文を Markdown に、適用範囲・版・承認と夜間の履歴は非公開の索引に保存する。"""

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import ExitStack, closing, contextmanager

_INVALID = "メモリーの保存形式を確認してください。"
_FILE = "MEMORY.md"
_STAGE = ".MEMORY.next"
_INDEX = "index.sqlite3"


def group(records):
    buckets = {}
    for item in records:
        key = item["team"], None if item["kind"] == "shared" else item["owner"]
        entries = buckets.setdefault(key, {})
        if item["id"] in entries:
            raise ValueError(_INVALID)
        entries[item["id"]] = item
    return buckets


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _heading(item):
    if item["kind"] == "shared":
        if item.get("nightly"):
            return "夜間に追加した共有事項（未評価）"
        return "承認待ち" if item["status"] == "pending" else "共有事項"
    section = item["section"]
    if not section.strip() or section.splitlines() != [section] or "\0" in section:
        raise ValueError(_INVALID)
    return section + ("（推測）" if item["basis"] == "inferred" else "")


def _render(owner, records):
    lines = ["# 個人メモリー" if owner else "# 研究室のメモリー"]
    previous = None
    for item in records:
        heading = _heading(item)
        if heading != previous:
            lines.extend(["", "## " + heading, ""])
            previous = heading
        lines.append("- " + item["text"].replace("\n", "\n  "))
    return "\n".join(lines) + "\n"


def _parse(key, raw, metadata):
    # 項目の対応は非公開の索引で持つ。本文の編集だけを受け入れる。
    bodies = []
    for line in raw.split("\n"):
        if line.startswith("- "):
            bodies.append([line[2:]])
        elif line.startswith("  ") and bodies:
            bodies[-1].append(line[2:])
    records = [dict(meta, text="\n".join(body)) for meta, body in zip(metadata, bodies, strict=True)]
    if _render(key[1], records) != raw:
        raise ValueError(_INVALID)
    replacing = {item.get("replaces") for item in records}
    existing = {item["digest"] for item in records}
    edited = False
    for item in records:
        if (item["team"], None if item["kind"] == "shared" else item["owner"]) != key:
            raise ValueError(_INVALID)
        text = item["text"]
        digest = _digest(text)
        if digest == item.pop("digest"):
            continue
        # 行の入れ替えによって、別の項目の共有範囲を引き継がせない。
        if digest in existing or not text.strip() or "\0" in text or len(text) > 1000 or item["id"] in replacing:
            raise ValueError(_INVALID)
        edited = True
        item.update(version=item["version"] + 1, updated=int(time.time()))
        if item["kind"] == "shared":
            item.pop("nightly", None)
            item.update(status="pending", approver="")
            item.setdefault("requested_by", item["owner"])
        else:
            item["basis"] = "stated"
    return records, edited


def _private(info, expected_type):
    if (not expected_type(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
            or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
        raise PermissionError("メモリーの保存先を本人だけが読めるよう設定してください。")


@contextmanager
def _folder(root, key, *, create=False):
    team, owner = key
    components = (team, "workspace") if owner is None else (team, "users", owner)
    if not all(isinstance(part, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", part) for part in components):
        raise ValueError(_INVALID)
    with ExitStack() as stack:
        parent = root
        for part in components:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=parent)
                    os.fsync(parent)
                except FileExistsError:
                    pass
            _private(os.stat(part, dir_fd=parent, follow_symlinks=False), stat.S_ISDIR)
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
            _private(os.fstat(parent), stat.S_ISDIR)
        yield parent


def _check_file(directory, name):
    _private(os.stat(name, dir_fd=directory, follow_symlinks=False), stat.S_ISREG)


def _read(directory, name=_FILE):
    _check_file(directory, name)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, encoding="utf-8", newline="\n") as file:
        _private(os.fstat(fd), stat.S_ISREG)
        return file.read()


def _stage(directory, raw):
    # 索引の確定前に停止した場合、前回の一時ファイルだけが残る。
    try:
        _check_file(directory, _STAGE)
        os.unlink(_STAGE, dir_fd=directory)
    except FileNotFoundError:
        pass
    fd = os.open(_STAGE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(raw)
        file.flush()
        os.fsync(fd)
    os.fsync(directory)


def _finish(root, db):
    """索引確定後に停止しても、読み出す前に未反映のファイルだけを切り替える。"""
    pending = db.execute("SELECT team,owner,previous,staged FROM documents WHERE staged IS NOT NULL").fetchall()
    for team, owner, previous, staged in pending:
        with _folder(root, (team, owner or None)) as directory:
            try:
                actual = _digest(_read(directory))
            except FileNotFoundError:
                actual = None
            if actual == staged:
                continue
            if actual != previous or _digest(_read(directory, _STAGE)) != staged:
                raise ValueError("移行中にメモリーが変わりました。本文を確認してください。")
            os.replace(_STAGE, _FILE, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
    if pending:
        with db:
            db.execute("UPDATE documents SET previous=NULL, staged=NULL WHERE staged IS NOT NULL")


@contextmanager
def _index(root, create):
    # 既に分割したファイルがあれば、索引の消失を新規作成と取り違えない。
    initial = create and not (set(os.listdir(root)) - {_FILE, _INDEX, "memory.sqlite3", "memory.sqlite3.bak"})
    try:
        _check_file(root, _INDEX)
    except FileNotFoundError:
        if not initial:
            raise
        os.close(os.open(_INDEX, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=root))
    for ext in ("-journal", "-shm", "-wal"):
        try:
            _check_file(root, _INDEX + ext)
        except FileNotFoundError:
            pass
    with closing(sqlite3.connect(f"/proc/self/fd/{root}/{_INDEX}")) as db:
        if initial:
            db.execute("CREATE TABLE IF NOT EXISTS documents (team TEXT, owner TEXT, items TEXT, previous TEXT, "
                       "staged TEXT, PRIMARY KEY(team,owner))")
            db.execute("CREATE TABLE IF NOT EXISTS exclusions (team TEXT, channel TEXT, posts TEXT, "
                       "PRIMARY KEY(team,channel))")
        if create:
            db.execute("CREATE TABLE IF NOT EXISTS nightly_history (team TEXT, owner TEXT, events TEXT, "
                       "PRIMARY KEY(team,owner))")
        yield db


def _load(root, db, team=None, owner=None, channel=None, include_shared=False):
    # 全件の照合は起動・移行時だけ。発言の検索除外には個人のファイルを開かない。
    docs = "SELECT team,owner,items FROM documents"
    posts = "SELECT team,channel,posts FROM exclusions"
    if team is None:
        documents = db.execute(docs)
        hidden = db.execute(posts)
    elif channel is None:
        # owner が空なら共有文書。会話や配信の照合だけ、本人と共有の両方を同じ版で読む。
        documents = db.execute(docs + " WHERE team=? AND owner IN (?,?)",
                               (team, owner or "", "" if include_shared else None))
        hidden = ()
    else:
        documents = ()
        hidden = db.execute(posts + " WHERE team=? AND channel IN ('*',?)", (team, channel))
    originals = {}
    records = []
    edited = False
    for team, owner, metadata in documents:
        key = team, owner or None
        with _folder(root, key) as directory:
            raw = _read(directory)
        items = json.loads(metadata)
        originals[key] = raw, items
        rows, changed = _parse(key, raw, items)
        records.extend(rows)
        edited |= changed
    buckets = group(records)
    excluded = {(team, channel): json.loads(posts) for team, channel, posts in hidden}
    return buckets, excluded, originals, edited


def _save(root, db, buckets, excluded, originals, history=None):
    with db:
        for key in buckets.keys() | originals.keys():
            team, owner = key
            sections = {}
            for item in buckets.get(key, {}).values():
                sections.setdefault(_heading(item), []).append(item)
            records = [row for section in sections.values() for row in section]
            raw = _render(owner, records)
            items = []
            for row in records:
                meta = row.copy()
                meta["digest"] = _digest(meta.pop("text"))
                items.append(meta)
            before, previous_items = originals.get(key, (None, None))
            if raw == before and items == previous_items:
                continue
            previous = staged = None
            with _folder(root, key, create=True) as directory:
                try:
                    current = _read(directory)
                except FileNotFoundError:
                    current = None
                if current != before:
                    raise ValueError("メモリーが変更されました。最新の内容を確認してください。")
                if raw != before:
                    _stage(directory, raw)
                    previous = _digest(before) if before is not None else None
                    staged = _digest(raw)
            db.execute("INSERT OR REPLACE INTO documents VALUES(?,?,?,?,?)",
                       (team, owner or "", json.dumps(items, ensure_ascii=False), previous, staged))
            originals[key] = raw, items
        for (team, channel), posts in excluded.items():
            db.execute("INSERT INTO exclusions VALUES(?,?,?) ON CONFLICT(team,channel) DO UPDATE SET posts=excluded.posts "
                       "WHERE exclusions.posts != excluded.posts", (team, channel, json.dumps(posts)))
        if history is not None:
            team, owner, events = history
            db.execute("INSERT OR REPLACE INTO nightly_history VALUES(?,?,?)",
                       (team, owner, json.dumps(events, ensure_ascii=False)))
    _finish(root, db)


def _split(root, db, buckets, excluded, originals):
    from .memory_migration import parse_legacy

    backup = _FILE + ".bak"
    if backup in os.listdir(root):
        raise FileExistsError("移行元と退避済みのメモリーが両方あります。")
    raw = _read(root)
    records, posts = parse_legacy(raw)
    expected = group(records)
    if (buckets or excluded) and (buckets != expected or excluded != posts):
        raise ValueError("移行先に別の記録があります。")
    _save(root, db, expected, posts, originals)
    restored, restored_posts, _, changed = _load(root, db)
    if changed or restored != expected or restored_posts != posts or _read(root) != raw:
        raise ValueError("旧メモリーと移行後の記録が一致しません。")
    os.rename(_FILE, backup, src_dir_fd=root, dst_dir_fd=root)
    os.fsync(root)
    return restored, restored_posts


@contextmanager
def open_memory(path, *, create=False, write=False, team=None, owner=None, channel=None, include_shared=False,
                history=False):
    _private(path.lstat(), stat.S_ISDIR)
    root = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(root, fcntl.LOCK_EX)
        _private(os.fstat(root), stat.S_ISDIR)
        with _index(root, create) as db:
            _finish(root, db)
            buckets, excluded, originals, edited = _load(root, db, team, owner, channel, include_shared)
            if create and _FILE in os.listdir(root):
                buckets, excluded = _split(root, db, buckets, excluded, originals)
            # 直接編集した版を、古い承認ボタンの照合より先に確定する。
            elif edited:
                _save(root, db, buckets, excluded, originals)
            # 履歴は通常のメモリー参照から分け、対象者の整理と取り消しだけで開く。
            changes = None
            if history:
                if not team or channel is not None:
                    raise ValueError(_INVALID)
                row = db.execute("SELECT events FROM nightly_history WHERE team=? AND owner=?",
                                 (team, owner or "")).fetchone()
                events = json.loads(row[0]) if row else {}
                changes = (team, owner or "", events)
                yield buckets, excluded, events
            else:
                yield buckets, excluded
            if write:
                _save(root, db, buckets, excluded, originals, changes)
    finally:
        os.close(root)
