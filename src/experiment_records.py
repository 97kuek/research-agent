"""作業場の実験ノート。数値は出力ログの METRIC 行だけから取り込み、考察は保存しない。"""

import fcntl
import hashlib
import json
import math
import os
import sqlite3
import stat
from collections import deque
from contextlib import closing, contextmanager
from pathlib import Path

_APP_ID = int.from_bytes(b"RAEX")
_SCHEMA = (
    """CREATE TABLE experiments (
        thread_key TEXT PRIMARY KEY, run_id TEXT NOT NULL UNIQUE, permalink TEXT,
        title TEXT NOT NULL, command TEXT NOT NULL, script_sha256 TEXT NOT NULL,
        gpu_index INTEGER NOT NULL, gpu_uuid TEXT, started_at REAL NOT NULL, ended_at REAL,
        status TEXT NOT NULL, exit_code INTEGER, output_log TEXT NOT NULL, returncode_path TEXT NOT NULL,
        output_sha256 TEXT, invalid_metrics INTEGER
    )""",
    """CREATE TABLE metrics (
        thread_key TEXT NOT NULL REFERENCES experiments(thread_key), line_no INTEGER NOT NULL,
        name TEXT NOT NULL, value NUMERIC NOT NULL, unit TEXT NOT NULL, raw_line TEXT NOT NULL,
        PRIMARY KEY(thread_key, line_no)
    )""",
)
_INVALID = "作業場の EXPERIMENTS.sqlite3 を実験ノートとして確認できません。"


@contextmanager
def _database(work_dir):
    path = work_dir / "EXPERIMENTS.sqlite3"
    if work_dir.resolve(strict=True) != work_dir.absolute():
        raise ValueError(_INVALID)
    # 初回作成も含め、同じ作業場への記録を直列化する。
    directory = os.open(work_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        for file in (path, *(path.with_name(path.name + s) for s in ("-journal", "-wal", "-shm"))):
            if os.path.lexists(file):
                info = file.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError(_INVALID)
        new = not path.exists()
        if new:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        else:
            # 別の SQLite ファイルを開いてジャーナルを復旧することも避ける。
            with path.open("rb") as source:
                if source.read(72)[68:72] != b"RAEX":
                    raise ValueError(_INVALID)
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            if new:
                db.execute(f"PRAGMA application_id={_APP_ID}")
                for statement in _SCHEMA:
                    db.execute(statement)
            elif {r[0] for r in db.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL")} != set(_SCHEMA):
                raise ValueError(_INVALID)
            yield db
    finally:
        os.close(directory)


def _metric(line):
    """METRIC {"name":"accuracy","value":91.2,"unit":"%"} の1行。単位なしは "1"。"""
    raw = line.rstrip(b"\r\n").decode("utf-8")
    pairs = json.loads(raw[7:], object_pairs_hook=list)
    if not raw[7:].lstrip().startswith("{") or len(pairs) != 3:
        raise ValueError
    values = dict(pairs)
    if set(values) != {"name", "value", "unit"}:
        raise ValueError
    name, value, unit = values["name"], values["value"], values["unit"]
    for text, limit in ((name, 128), (unit, 32)):
        if not isinstance(text, str) or not text.strip() or not text.isprintable() or len(text) > limit:
            raise ValueError
    if not (type(value) is int and -(2**63) <= value < 2**63 or type(value) is float and math.isfinite(value)):
        raise ValueError
    return name, value, unit, raw


def _measurements(db, key, log):
    try:
        fd = os.open(log, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None, None, None
    digest = hashlib.sha256()
    # 解析にも実験ノートと同じバイト列を渡す。ファイル名をたどり直さない。
    tail = deque(maxlen=12_000)
    invalid = number = 0
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("実験ログのファイルを確認できません。")
        while line := source.readline(4097):
            number += 1
            digest.update(line)
            tail.extend(line)
            # 長い行を分割した途中から METRIC として解釈しない。
            if len(line) > 4096:
                invalid += line.startswith(b"METRIC ")
                while not line.endswith(b"\n") and (line := source.readline(65536)):
                    digest.update(line)
                    tail.extend(line)
                continue
            if not line.startswith(b"METRIC "):
                continue
            try:
                metric = _metric(line)
            except (ValueError, RecursionError):
                invalid += 1
                continue
            db.execute("INSERT INTO metrics VALUES (?, ?, ?, ?, ?, ?)", (key, number, *metric))
    return digest.hexdigest(), invalid, bytes(tail).decode("utf-8", errors="replace")


def record(work_dir: Path, key: str, run: dict, folder: Path, *,
           code: int | None = None, finished: bool = False) -> str | None:
    """終了を記録したらログ末尾を返す。開始時、ログ欠落、確定済みの場合は None。"""
    if folder.resolve() != folder.absolute() or folder.name != run["id"]:
        raise ValueError("実験の保存先を確認できません。")
    log = folder / "output.log"
    status = "running"
    if finished:
        status = "unknown" if code is None else "succeeded" if code == 0 else "failed"
    with _database(work_dir) as db:
        row = db.execute("SELECT run_id, status FROM experiments WHERE thread_key=?", (key,)).fetchone()
        if row and row[0] != run["id"]:
            raise ValueError("このスレッドには別の実験が記録されています。")
        if row and (not finished or row[1] in ("succeeded", "failed")):
            return
        db.execute("""
            INSERT INTO experiments (thread_key, run_id, permalink, title, command, script_sha256,
                gpu_index, gpu_uuid, started_at, ended_at, status, exit_code, output_log, returncode_path)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(thread_key) DO UPDATE SET
                permalink=coalesce(excluded.permalink, experiments.permalink), ended_at=excluded.ended_at,
                status=excluded.status, exit_code=excluded.exit_code
        """, (key, run["id"], run.get("permalink"), run["title"], run["command"], run["digest"],
              run["gpu_index"], run["uuid"], run["started"], run.get("ended") if finished else None,
              status, code if finished else None, str(log), str(folder / "returncode")))
        if finished:
            db.execute("DELETE FROM metrics WHERE thread_key=?", (key,))
            digest, invalid, tail = _measurements(db, key, log)
            db.execute("UPDATE experiments SET output_sha256=?, invalid_metrics=? WHERE thread_key=?",
                       (digest, invalid, key))
            return tail
