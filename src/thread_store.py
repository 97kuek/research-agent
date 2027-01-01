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


def active_cards(state):
    """差し替え先の投稿時刻や取消済みの結果は、次の操作時だけ参照する。"""
    return {owner: card for owner, card in state.get("experiment_cards", {}).items()
            if "result" not in card and card.get("values")}


def _pending(state):
    """定期監視と再起動時の復旧に必要な行だけを索引に入れる。"""
    return bool(state.get("turns") or state.get("replies") or active_cards(state)
                or needs_poll(state.get("experiment")))


def _encode(state):
    return json.dumps(state, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def put(db, key, state):
    db.execute("""INSERT INTO threads(key, data, pending) VALUES (?, ?, ?)
                  ON CONFLICT(key) DO UPDATE SET data=excluded.data, pending=excluded.pending
                  WHERE data<>excluded.data OR pending<>excluded.pending""", (key, _encode(state), _pending(state)))


def put_sessions(db, key, sessions):
    db.execute("""INSERT INTO sessions(key, data) VALUES (?, ?)
                  ON CONFLICT(key) DO UPDATE SET data=excluded.data""", (key, _encode(sessions)))


def _unique(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("移行元の JSON に同名の項目が複数あります。")
    return record


def _valid_session(row):
    # 初回の登録だけなら null、旧版の CLI の ID だけなら文字列のまま保つ。
    if row is None or isinstance(row, str):
        return True
    return isinstance(row, dict) and all(
        isinstance(item, dict) and isinstance(item.get("id"), str) for item in row.values()
    )


def _legacy(path):
    records = json.loads(path.read_bytes(), object_pairs_hook=_unique)
    check = _valid_session if path.stem == "sessions" else lambda row: isinstance(row, dict)
    if not isinstance(records, dict) or not all(map(check, records.values())):
        raise ValueError(f"{path.name} の形式を確認してください。")
    return records


def _verify(db, path, records):
    # 入れ子の表示順や数値と文字列の違いも保つ。内容はログに出さない。
    sessions = path.stem == "sessions"
    rows = db.execute("SELECT key, data FROM sessions ORDER BY rowid" if sessions else
                      "SELECT key, data, pending FROM threads ORDER BY rowid")
    for key, state in records.items():
        expected = (key, _encode(state)) if sessions else (key, _encode(state), _pending(state))
        actual = next(rows, None)
        # 旧版は差し替え・取消済みカードも監視していた。原本との照合後に索引だけ整理する。
        if not sessions and state.get("experiment_cards") and actual == (*expected[:2], 1):
            continue
        if actual != expected:
            raise ValueError(f"{path.name} の移行結果が元の記録と一致しません。")
    if next(rows, None) is not None:
        raise ValueError(f"{path.name} の移行件数が一致しません。")


def _initialize(db, threads, sessions):
    # 別の起動処理が先に移行を終えた場合に備え、ロック取得後に再確認する。
    db.execute("BEGIN IMMEDIATE")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, 1, 2):
        raise ValueError("未対応のスレッド DB です。")
    sources = ((threads, 1, put), (sessions, 2, put_sessions))
    for path, added, _ in sources:
        backup = path.with_suffix(".json.bak")
        if version < added and (backup.exists() or backup.is_symlink()):
            raise ValueError(f"{backup.name} と移行先のスレッド DB を確認してください。")
    if version == 0:
        if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            raise ValueError("既存のスレッド DB を確認してください。初期化を中止します。")
        db.execute("""CREATE TABLE threads (
            key TEXT PRIMARY KEY NOT NULL, data TEXT NOT NULL CHECK(json_type(data)='object'),
            pending INTEGER NOT NULL CHECK(pending IN (0, 1)))""")
        db.execute("CREATE INDEX pending_threads ON threads(pending) WHERE pending=1")
        db.execute("CREATE INDEX experiments ON threads(key) WHERE json_type(data,'$.experiment')='object'")
    if version < 2:
        # 登録済みで履歴がないスレッドと、未登録のスレッドを区別する。
        db.execute("CREATE TABLE sessions (key TEXT PRIMARY KEY NOT NULL, data TEXT NOT NULL CHECK(json_valid(data)))")
        for path, added, write in sources:
            if version >= added or not path.exists():
                continue
            records = _legacy(path)
            for key, state in records.items():
                write(db, key, state)
            _verify(db, path, records)
        db.execute("PRAGMA user_version=2")
        db.commit()
        db.execute("BEGIN IMMEDIATE")
    # コミット直後の停止や原本の変更にも備え、全件一致したときだけ退避する。
    for path, _, _ in sources:
        if path.exists():
            backup = path.with_suffix(".json.bak")
            if backup.exists() or backup.is_symlink() or path.is_symlink():
                raise ValueError(f"{path.name} の退避先を確認してください。")
            _verify(db, path, _legacy(path))
            path.rename(backup)
    db.commit()


@contextmanager
def _open(path):
    threads = path.with_suffix(".json")
    sessions = path.with_name("sessions.json")
    if path.is_symlink() or threads.is_symlink() or sessions.is_symlink():
        raise ValueError("スレッドの保存先を確認してください。")
    if not path.exists():
        if any(p.with_suffix(".json.bak").exists() for p in (threads, sessions)) and not path.exists():
            raise ValueError("移行済みのスレッド DB が見つかりません。バックアップを確認してください。")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15, check_same_thread=False)) as db, db:
        if db.execute("PRAGMA user_version").fetchone()[0] != 2 or threads.exists() or sessions.exists():
            _initialize(db, threads, sessions)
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
    with connect(path, write=True) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("スレッド DB の整合性を確認できません。")
        db.execute("SELECT key, data FROM sessions LIMIT 0")
        for key, state in pending(db).items():
            if not _pending(state):
                db.execute("UPDATE threads SET pending=0 WHERE key=?", (key,))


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


def channel_rows(db, group_id, *, fields=()):
    """カードの一覧では会話本文や添付を展開しない。"""
    # ':' から次の文字 ';' の直前まで。チャンネル ID や '_' を文字通りに比較する。
    columns = ", ".join("data -> ?" for _ in fields) or "data"
    paths = [f"$.{field}" for field in fields]
    rows = db.execute(f"SELECT key, {columns} FROM threads WHERE key>=? AND key<? ORDER BY rowid",
                      (*paths, group_id + ":", group_id + ";"))
    for key, *values in rows:
        if not fields:
            yield key, json.loads(values[0])
        elif any(values):
            yield key, {k: json.loads(v) for k, v in zip(fields, values) if v is not None}


def pending(db):
    rows = db.execute("SELECT key, data FROM threads WHERE pending=1 ORDER BY rowid")
    return {key: json.loads(data) for key, data in rows}


def gpu_reserved(path, uuid):
    """他のチャンネルでも、起動直前から終了までは同じ GPU を予約済みとする。"""
    with connect(path) as db:
        return db.execute("""SELECT 1 FROM threads WHERE pending=1
                             AND json_extract(data,'$.experiment.phase') IN ('starting','running')
                             AND json_extract(data,'$.experiment.uuid')=? LIMIT 1""", (uuid,)).fetchone() is not None


def untracked_experiments(db):
    """夜間の確認先が未登録の研究だけ、直近の依頼者を探す。"""
    return db.execute("""
        SELECT json_extract(data,'$.experiment.channel'), json_extract(data,'$.experiment.owner'),
               json_extract(data,'$.experiment.scope')
        FROM threads AS t WHERE json_type(data,'$.experiment')='object'
          AND NOT EXISTS (SELECT 1 FROM threads WHERE key='_research_review:' || substr(t.key,1,instr(t.key,':')-1))
          AND json_extract(data,'$.experiment.channel')=substr(t.key,1,instr(t.key,':')-1)
        ORDER BY coalesce(json_extract(data,'$.experiment.started'),0) DESC, rowid""")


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
