"""作業場の実験ノート。数値は出力ログの METRIC 行だけから取り込み、考察は保存しない。"""

import ctypes
import errno
import fcntl
import hashlib
import heapq
import json
import logging
import math
import os
import sqlite3
import stat
import tempfile
from collections import defaultdict, deque
from contextlib import closing, contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)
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
_MISMATCH = "実験ノートと実験の出力ログを照合できません。"
MAX_FIGURE_POINTS = 100_000
# SQLite の読み取り中に一時的に複製するノートの上限。照合後はハッシュだけを残す。
_MAX_SNAPSHOT_BYTES = 16 * 1024**2


class NotebookBusy(ValueError):
    """別の書き込みが終われば、同じ実験の終了記録をやり直せる。"""


def _publish_notebook(directory, staging, path):
    """Linux の RENAME_NOREPLACE で、既存ファイルを残しつつ初回の記録を一度で公開する。"""
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is not None:
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        if rename(directory, os.fsencode(staging.name), directory, os.fsencode(path.name), 1) == 0:
            return
        code = ctypes.get_errno()
        if code not in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
            raise OSError(code, os.strerror(code), path)
    # 共有ファイルシステムが未対応でも上書きは禁止。一時名はロックを解く前に外す。
    os.link(staging.name, path.name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    os.unlink(staging.name, dir_fd=directory)


@contextmanager
def _notebook_path(directory, path, readonly):
    new = not os.path.lexists(path)
    if new and readonly:
        raise ValueError(_INVALID)
    for suffix in ("", "-journal", "-wal", "-shm"):
        file = path.with_name(path.name + suffix)
        if os.path.lexists(file):
            info = file.lstat()
            if new or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(_INVALID)
    if new:
        # 初回は最初の記録を確定してから公開する。中断で空のノートを残さず、既存のファイルも上書きしない。
        with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as staging:
            staging.close()
            temp = Path(staging.name)
            yield temp
            _publish_notebook(directory, temp, path)
    else:
        # 別の SQLite ファイルを開いてジャーナルを復旧することも避ける。
        with path.open("rb") as source:
            if source.read(72)[68:72] != b"RAEX":
                raise ValueError(_INVALID)
        yield path


@contextmanager
def _database(work_dir, *, readonly=False):
    path = work_dir / "EXPERIMENTS.sqlite3"
    if work_dir.resolve(strict=True) != work_dir.absolute():
        raise ValueError(_INVALID)
    # 初回作成も含め、同じ作業場への記録を直列化する。
    directory = os.open(work_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_SH if readonly else fcntl.LOCK_EX)
        with _notebook_path(directory, path, readonly) as target:
            mode = "ro" if readonly else "rw"
            with closing(sqlite3.connect(target.absolute().as_uri() + "?mode=" + mode, uri=True)) as db, db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
                if target != path:
                    db.execute(f"PRAGMA application_id={_APP_ID}")
                    for statement in _SCHEMA:
                        db.execute(statement)
                elif {r[0] for r in db.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL")} != set(_SCHEMA):
                    raise ValueError(_INVALID)
                yield db
    except sqlite3.OperationalError as exc:
        if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise NotebookBusy("実験ノートを別の処理が使用中です。") from exc
        raise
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


def _output_log(folder, run):
    if folder.resolve() != folder.absolute() or folder.name != run.get("id"):
        raise ValueError("実験の保存先を確認できません。")
    return folder / "output.log"


@contextmanager
def _open_log(log):
    try:
        fd = os.open(log, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        yield None
        return
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("実験ログのファイルを確認できません。")
        yield source


def _measurements(log, collect):
    digest = hashlib.sha256()
    # 解析にも実験ノートと同じバイト列を渡す。ファイル名をたどり直さない。
    tail = deque(maxlen=12_000)
    invalid = number = 0
    with _open_log(log) as source:
        if source is None:
            return None, None, None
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
            collect((number, *metric))
    return digest.hexdigest(), invalid, bytes(tail).decode("utf-8", errors="replace")


def _experiment(db, key, run, log):
    """同じスレッドでも、開始時の条件や記録先が変わったら別の結果を結び付けない。"""
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute("SELECT * FROM experiments WHERE thread_key=?", (key,)).fetchone()
    if row is not None:
        expected = dict(run_id=run["id"], title=run["title"], command=run["command"], script_sha256=run["digest"],
                        gpu_index=run["gpu_index"], gpu_uuid=run["uuid"], started_at=run["started"],
                        output_log=str(log), returncode_path=str(log.with_name("returncode")))
        if any(row[name] != value for name, value in expected.items()):
            raise ValueError(_MISMATCH)
    return row


def _finished_experiment(db, key, run, log):
    """ページ取得と全行照合は、同じ終了記録を確認してから測定値を読む。"""
    row = _experiment(db, key, run, log)
    code = run.get("code")
    if (not row or code is None or row["exit_code"] != code
            or row["ended_at"] is None or row["ended_at"] != run.get("ended")
            or row["status"] != ("succeeded" if code == 0 else "failed") or not row["output_sha256"]):
        raise ValueError(_MISMATCH)
    return row


def cancel_start(work_dir, key, run, folder, *, retry):
    """今回の未起動の仮記録を閉じる。GPU の空き待ちなら再試行できるよう取り消す。"""
    if not (work_dir / "EXPERIMENTS.sqlite3").is_file():
        raise ValueError(_INVALID)
    with _database(work_dir) as db:
        row = _experiment(db, key, run, _output_log(folder, run))
        if not retry and (not row or row["status"] == "not_started"):
            return  # 取消が確定してから Bot が中断した。
        if not row or row["status"] != "running" or row["output_sha256"] is not None:
            raise ValueError(_MISMATCH)
        if retry:
            db.execute("DELETE FROM experiments WHERE thread_key=?", (key,))
        else:
            db.execute("UPDATE experiments SET status='not_started' WHERE thread_key=?", (key,))


def record(work_dir: Path, key: str, run: dict, folder: Path, *,
           code: int | None = None, finished: bool = False, points: list | None = None) -> str | None:
    """終了を記録したらログ末尾を返す。開始時、ログ欠落、確定済みの場合は None。"""
    log = _output_log(folder, run)
    status = "running"
    if finished:
        status = "unknown" if code is None else "succeeded" if code == 0 else "failed"
    with _database(work_dir) as db:
        row = _experiment(db, key, run, log)
        if row and (not finished or row["status"] in ("succeeded", "failed", "not_started")):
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
            def store(row):
                db.execute("INSERT INTO metrics VALUES (?, ?, ?, ?, ?, ?)", (key, *row))
                # 終了時はログを一度だけ読み、作図にも同じ行を使う。上限を超えた系列は丸ごと省く。
                if points is not None and code == 0 and len(points) <= MAX_FIGURE_POINTS:
                    points.append(row[:4])  # 行番号、指標名、値、単位。原文は実験ノートに残す。

            digest, invalid, tail = _measurements(log, store)
            if points is not None and (invalid or len(points) > MAX_FIGURE_POINTS):
                points.clear()
            db.execute("UPDATE experiments SET output_sha256=?, invalid_metrics=? WHERE thread_key=?",
                       (digest, invalid, key))
            return tail


def metric_page(work_dir: Path, key: str, run: dict, folder: Path, *,
                metric=None, unit=None, after_line=0, limit=100, verified_digest=None, groups=None, nightly=False,
                checked=None):
    """終了分析には作図と同じ測定値を渡す。過去の測定値は依頼内で初回と変更時に全行照合する。"""
    nightly = nightly or verified_digest is not None

    def matches(name, label):
        if unit is not None and unit != label:
            return False
        if metric is None:
            return True
        return metric.casefold() in name.casefold() if nightly else metric == name

    if groups and not nightly:
        # 開始・終了記録が同じ実験に限り、作図用の系列から元ログの順で1ページ分取り出す。
        with _database(work_dir, readonly=True) as db:
            _finished_experiment(db, key, run, _output_log(folder, run))
        invalid = 0
        rows = heapq.nsmallest(limit + 1, (
            (line, group["name"], value, group["unit"])
            for group in groups.values() if matches(group["name"], group["unit"])
            for line, value in zip(group["lines"], group["values"]) if line > after_line
        ))
    else:
        rows = []

        def collect(point):
            if len(rows) <= limit and point[0] > after_line and matches(point[1], point[3]):
                rows.append(point)
            return len(rows) > limit

        _, invalid, digest = _verify(work_dir, key, run, folder, collect, report=not nightly, diagnostics=True,
                                     checked=checked, after_line=after_line)
        if nightly and (invalid or verified_digest is not None and digest != verified_digest):
            raise ValueError(_MISMATCH)
    result = {"invalid_metrics": invalid, "rows": [
        {"line_no": line, "name": name, "value": value, "unit": label}
        for line, name, value, label in rows[:limit]
    ]}
    if len(rows) > limit:
        result["next_after_line"] = rows[limit - 1][0]
    if nightly and verified_digest is None:
        # 過去の実験は初めて参照した時点のログを、夜間の保存直前に再照合する。
        result["output_sha256"] = digest
    return result


def read_metrics(work_dir: Path, key: str, run: dict, folder: Path, **args) -> str:
    return json.dumps(metric_page(work_dir, key, run, folder, **args), ensure_ascii=False, allow_nan=False)


def _notebook_digest(db):
    """同じ読み取りトランザクションの内容を照合する。大きなノートは対象の実験だけ全行照合する。"""
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    size = db.execute("PRAGMA page_size").fetchone()[0]
    if pages * size > _MAX_SNAPSHOT_BYTES or not hasattr(db, "serialize"):
        return None
    return hashlib.sha256(db.serialize()).digest()


def _verify(work_dir, key, run, folder, collect, *, report, diagnostics=False, checked=None, after_line=0):
    """終了状態は毎回検査し、同じ依頼の同じ版を再読する場合だけ全行照合を省く。"""
    try:
        log = _output_log(folder, run)
        with _database(work_dir, readonly=True) as db:
            experiment = _finished_experiment(db, key, run, log)
            code = experiment["exit_code"]
            if not report and code != 0:
                raise ValueError(_MISMATCH)
            version = _notebook_digest(db) if checked is not None else None
            if version and checked.get(key) == version:
                # メモリマップ経由の書き換えなど、更新時刻に表れない変更も検出する。
                with _open_log(log) as source:
                    digest = hashlib.file_digest(source, "sha256").hexdigest() if source else None
                    if digest != experiment["output_sha256"]:
                        raise ValueError(_MISMATCH)
                # 照合済みの原文から読むと 1.0 等も SQLite の数値変換前の型で返せる。
                rows = db.execute("""
                    SELECT line_no, raw_line FROM metrics WHERE thread_key=? AND line_no>? ORDER BY line_no
                """, (key, after_line))
                for number, raw in rows:
                    if collect((number, *_metric(raw.encode())[:3])):
                        break
                tail, invalid = None, experiment["invalid_metrics"]
            else:
                rows = db.execute("""
                    SELECT line_no, name, value, unit, raw_line FROM metrics WHERE thread_key=? ORDER BY line_no
                """, (key,))

                def verify(row):
                    if next(rows, None) != row:
                        raise ValueError(_MISMATCH)
                    if code == 0 or diagnostics:
                        collect(row[:4])

                digest, invalid, tail = _measurements(log, verify)
                if ((digest, invalid) != (experiment["output_sha256"], experiment["invalid_metrics"])
                        or next(rows, None) is not None):
                    raise ValueError(_MISMATCH)
            if version:
                checked[key] = version
            return tail, invalid, digest
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        raise ValueError(_MISMATCH) from exc


def verified_output(work_dir: Path, key: str, run: dict, folder: Path, *, report=False):
    """再分析と再作図で全測定行・ログを照合する。失敗した実験の出力は再分析に限る。"""
    points = []

    def collect(point):
        if len(points) <= MAX_FIGURE_POINTS:
            points.append(point)

    tail, invalid, _ = _verify(work_dir, key, run, folder, collect, report=report)
    if invalid or len(points) > MAX_FIGURE_POINTS:
        if not report:
            raise ValueError("測定行を読み取れないか、作図できる点数の上限を超えています。")
        points.clear()
    return tail, points


def figure_data(work_dir: Path, key: str, run: dict, folder: Path) -> list[tuple]:
    """確認済みの、正常終了した実験の全測定値のみを返す。"""
    return verified_output(work_dir, key, run, folder)[1]


class _ReviewSeries:
    """同じ指標・単位で繰り返した測定だけを要約する。値と出典の行番号は常に組にする。"""

    FULL_COUNT = 12

    def __init__(self):
        self.count = 0
        self.samples = []

    def add(self, line, value):
        self.count += 1
        point = (line, value)
        if self.count <= self.FULL_COUNT:
            self.samples.append(point)
        if self.count == 1 or value < self.low[1]:
            self.low = point
        if self.count == 1 or value > self.high[1]:
            self.high = point
        self.last = point

    def measurements(self, name, unit):
        if self.count <= self.FULL_COUNT:
            for line, value in self.samples:
                yield dict(line_no=line, name=name, value=value, unit=unit)
            return
        # 最初・最後の行が極値でも同じ行を二重に渡さない。
        points = {self.low: "min", self.high: "max", self.samples[0]: "first", self.last: "last"}
        for (line, value), label in sorted(points.items()):
            yield dict(line_no=line, name=name, value=value, unit=unit, statistic=label, count=self.count)


def _review_metrics(work_dir, key, run, folder, citations):
    groups = defaultdict(_ReviewSeries)
    # 保存前の再照合では、要約に入っていない途中の測定も含め、選択した行と値を確かめる。
    expected = {(p["line_no"], p["name"], p["value"], p["unit"]) for thread, p in citations if thread == key}

    def collect(point):
        expected.discard(point)
        line, name, value, unit = point
        groups[name, unit].add(line, value)

    _, invalid, digest = _verify(work_dir, key, run, folder, collect, report=True)
    if expected:
        raise ValueError(_MISMATCH)
    if invalid:
        return [], invalid, digest
    points = [point for (name, unit), series in groups.items() for point in series.measurements(name, unit)]
    return points, 0, digest


def nightly_evidence(work_dir: Path, channel: str, *, after: float, until: float, allowed, scope, citations=()):
    """前回以降に完了した同じ研究の実験と、次回の開始位置を返す。時刻は Unix 秒。"""
    from . import controls, experiment_runner, threadstate

    if until <= after:
        return [], after
    stale_before = until - 86400
    pending = []
    for key, run in threadstate.experiments(channel).items():
        if not key.startswith(channel + ":") or not controls.readable_experiment(run, channel, allowed, scope):
            continue
        rid = run.get("id")
        if not isinstance(rid, str) or not rid or rid == ".." or Path(rid).name != rid:
            continue
        folder = threadstate.THREADS_FILE.parent / "experiments" / rid
        ended = run.get("ended")
        # 監視が終了を検知する直前やノートに記録中の実験を飛び越えない。
        phase = run.get("phase")
        if phase in ("starting", "running"):
            try:
                ended = _output_log(folder, run).with_name("returncode").lstat().st_mtime
            except (OSError, ValueError, RuntimeError):
                continue
        if ended is None or not after < ended <= until:
            continue
        if phase in ("starting", "running", "recording") or (phase == "retry" and not run.get("report")):
            # 前夜も未確定だった実験だけを外し、後続の記録を毎晩止めない。
            if ended <= stale_before:
                logger.warning("終了から24時間以上未確定の実験を夜間の確認から除外しました。")
                continue
            until = math.nextafter(ended, -math.inf)
        elif run.get("code") is not None:
            pending.append((ended, key, folder, run))

    evidence = []
    for ended, key, folder, run in sorted(pending):
        if ended > until:
            break
        try:
            if experiment_runner.inspect_run(folder) != ("finished", run["code"]):
                raise ValueError(_MISMATCH)
            metrics, invalid, digest = _review_metrics(work_dir, key, run, folder, citations)
        except NotebookBusy:
            # 確認済みの範囲は時刻で保存する。同時刻の実験もまとめて次回に回す。
            logger.warning("実験ノートを使用中のため、未確認の実験は次回の棚卸しで照合します。")
            return [item for item in evidence if item["ended_at"] < ended], math.nextafter(ended, -math.inf)
        except ValueError:
            logger.warning("夜間の照合に失敗した実験を除外しました。")
            continue
        item = dict(thread_key=key, title=run["title"], question=run.get("question", ""), ended_at=ended,
                    status="succeeded" if run["code"] == 0 else "failed",
                    device="CPU" if run["gpu_index"] < 0 else "GPU", metrics=metrics, output_sha256=digest)
        if invalid:
            item["測定を除外した理由"] = f"読み取れない測定行が{invalid}件"
        evidence.append(item)
    return evidence, until
