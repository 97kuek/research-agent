"""スレッドと管理設定をキーごとに保存する。旧 JSON の取り込みは初回だけ。"""

import fcntl
import json
import os
import sqlite3
import threading
from contextlib import closing, contextmanager

_active = None
_lock = threading.Lock()


def needs_poll(run):
    if not run or not isinstance(run, dict):
        return False
    phase = run.get("phase")
    if phase == "sent":
        return bool(run.get("result_card") or run.get("followup"))
    if phase == "not_started":
        return "cancel_pending" in run
    return phase != "unconfirmed"


def _pending(state):
    """定期監視と再起動時の復旧に必要な行だけを索引に入れる。"""
    return bool(state.get("turns") or state.get("replies") or state.get("experiment_cards")
                or needs_poll(state.get("experiment")))


def _encode(state):
    return json.dumps(state, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def put(db, key, state):
    db.execute("""INSERT INTO threads(key, data, pending) VALUES (?, ?, ?)
                  ON CONFLICT(key) DO UPDATE SET data=excluded.data, pending=excluded.pending
                  WHERE data<>excluded.data OR pending<>excluded.pending""", (key, _encode(state), _pending(state)))


def _unique(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("threads.json に同名の項目が複数あります。")
    return record


def _legacy(path):
    records = json.loads(path.read_bytes(), object_pairs_hook=_unique)
    if not isinstance(records, dict) or not all(isinstance(row, dict) for row in records.values()):
        raise ValueError("threads.json の形式を確認してください。")
    return records


def _verify(db, records):
    # 入れ子の表示順や数値と文字列の違いも保つ。内容はログに出さない。
    rows = db.execute("SELECT key, data, pending FROM threads ORDER BY rowid")
    for key, state in records.items():
        if next(rows, None) != (key, _encode(state), _pending(state)):
            raise ValueError("スレッドの移行結果が元の記録と一致しません。")
    if next(rows, None) is not None:
        raise ValueError("スレッドの移行件数が一致しません。")


def _initialize(db, legacy, backup):
    # 別の起動処理が先に移行を終えた場合に備え、ロック取得後に再確認する。
    db.execute("BEGIN IMMEDIATE")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        if backup.exists() or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            raise ValueError("既存のスレッド DB を確認してください。初期化を中止します。")
        records = _legacy(legacy) if legacy.exists() else {}
        db.execute("""CREATE TABLE threads (
            key TEXT PRIMARY KEY NOT NULL, data TEXT NOT NULL CHECK(json_type(data)='object'),
            pending INTEGER NOT NULL CHECK(pending IN (0, 1)))""")
        db.execute("CREATE INDEX pending_threads ON threads(pending) WHERE pending=1")
        db.execute("CREATE INDEX experiments ON threads(key) WHERE json_type(data,'$.experiment')='object'")
        for key, state in records.items():
            put(db, key, state)
        _verify(db, records)
        db.execute("PRAGMA user_version=1")
        db.commit()
        if not legacy.exists():
            return
        db.execute("BEGIN IMMEDIATE")
    elif version != 1:
        raise ValueError("未対応のスレッド DB です。")
    # コミットの直後に停止した場合も、全件一致したときだけ原本を退避する。
    if legacy.exists():
        if backup.exists() or backup.is_symlink():
            raise ValueError("旧版と移行済みのスレッド記録が両方あります。")
        _verify(db, _legacy(legacy))
        legacy.rename(backup)
    db.commit()


@contextmanager
def _open(path):
    legacy = path.with_suffix(".json")
    backup = path.with_suffix(".json.bak")
    if path.is_symlink() or legacy.is_symlink():
        raise ValueError("スレッドの保存先を確認してください。")
    if not path.exists():
        if backup.exists() and not path.exists():
            raise ValueError("移行済みのスレッド DB が見つかりません。バックアップを確認してください。")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15, check_same_thread=False)) as db, db:
        if db.execute("PRAGMA user_version").fetchone()[0] != 1 or legacy.exists():
            _initialize(db, legacy, backup)
        yield db


@contextmanager
def _connection(path):
    """常駐時は1接続を直列に使う。別プロセスや単独の読み取りには専用の接続を開く。"""
    active = _active
    if active and active[:2] == (os.getpid(), path):
        with _lock:
            if _active is not active or path.stat().st_ino != active[2]:
                raise RuntimeError("使用中のスレッド DB が切り替わりました。")
            yield active[3]
    else:
        with _open(path) as db:
            yield db


@contextmanager
def connect(path, *, write=False):
    with _connection(path) as db, db:
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db


def initialize(path):
    """ほかの復旧処理に入る前に、保存先とスレッドの整合性を調べる。"""
    with connect(path) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("スレッド DB の整合性を確認できません。")
        db.execute("SELECT key, data, pending FROM threads LIMIT 0")


@contextmanager
def running(path):
    """同じ保存先の二重起動を復旧前に止め、Bot が動く間は接続を維持する。"""
    global _active
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_name("bot.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("同じ保存先の Research Agent が既に動いています。") from None
        initialize(path)
        with _open(path) as keeper:
            if keeper.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise RuntimeError("スレッド DB の WAL を有効にできません。")
            _active = (os.getpid(), path, path.stat().st_ino, keeper)
            try:
                yield
            finally:
                with _lock:
                    _active = None


def read(db, key):
    row = db.execute("SELECT data FROM threads WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else {}


def channel_rows(db, group_id):
    # ':' から次の文字 ';' の直前まで。チャンネル ID や '_' を文字通りに比較する。
    rows = db.execute("SELECT key, data FROM threads WHERE key>=? AND key<? ORDER BY rowid",
                      (group_id + ":", group_id + ";"))
    for key, data in rows:
        yield key, json.loads(data)


def group(path, group_id):
    with connect(path) as db:
        return dict(channel_rows(db, group_id))


def pending(db):
    rows = db.execute("SELECT key, data FROM threads WHERE pending=1 ORDER BY rowid")
    return {key: json.loads(data) for key, data in rows}


def experiments(path, channel):
    query = """SELECT key, json_extract(data,'$.experiment') FROM threads
               WHERE json_type(data,'$.experiment')='object'"""
    args = ()
    if channel is not None:
        query += " AND key>=? AND key<?"
        args = (channel + ":", channel + ";")
    with connect(path) as db:
        rows = db.execute(query + " ORDER BY rowid", args)
        return {key: json.loads(data) for key, data in rows}
