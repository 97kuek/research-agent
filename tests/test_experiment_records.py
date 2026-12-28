"""架空の実験ログだけで実験ノートの再開、数値の出所、別ファイルの保護を確認する。"""

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from src.experiment_records import MAX_FIGURE_POINTS, _metric, figure_data, read_metrics, record

KEY = "C1:200.2"
METRIC = 'METRIC {"name": "accuracy", "value": 91.20, "unit": "%"}'


class ExperimentRecordsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.root / "work"
        self.work.mkdir()
        self.db = self.work / "EXPERIMENTS.sqlite3"
        self.folder = self.root / "runtime/experiments/demo"
        self.folder.mkdir(parents=True)
        self.log = self.folder / "output.log"
        self.run = dict(id="demo", title="合成テスト", command="python train.py", digest="0" * 64, started=10.5,
                        uuid=None, gpu_index=-1, summary="モデルの考察は保存しない")

    def rows(self, sql):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(sql).fetchall()

    def change(self, sql):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(sql)

    def test_figure_points_use_verified_source_lines_in_order(self):
        self.log.write_text(f'progress\n{METRIC}\r\n' + "x" * 9000 + METRIC +
                            '\nMETRIC {"name":"件数","value":0,"unit":"件"}\n' + METRIC)
        record(self.work, KEY, self.run, self.folder, code=0, finished=True)
        before = self.db.read_bytes()
        points = figure_data(self.work, KEY, {"id": "demo", "metrics": [999], "summary": "99%"}, self.folder)
        self.assertEqual(points, [(2, "accuracy", 91.2, "%"), (4, "件数", 0, "件"), (5, "accuracy", 91.2, "%")])
        self.assertEqual(self.db.read_bytes(), before)

    def test_report_rows_are_bound_to_the_finished_experiment_even_when_plotting_is_disabled(self):
        self.log.write_text(METRIC + '\nMETRIC {\nMETRIC {"name":"time","value":1,"unit":"s"}\n' + METRIC)
        self.run["code"] = 7
        record(self.work, KEY, self.run, self.folder, code=7, finished=True)
        before = self.db.read_bytes()
        data = json.loads(read_metrics(self.work, KEY, self.run, self.folder, unit="%", after_line=1))
        self.assertEqual(data["invalid_metrics"], 1)
        self.assertEqual(data["rows"], [{"line_no": 4, "name": "accuracy", "value": 91.2, "unit": "%"}])
        for key, run in (("C2:200.2", self.run), (KEY, {**self.run, "id": "other"}), (KEY, {**self.run, "code": 0})):
            with self.assertRaises(ValueError):
                read_metrics(self.work, key, run, self.folder)
        self.assertEqual(self.db.read_bytes(), before)

    def test_figure_requires_success_for_this_thread_run_and_log_path(self):
        self.log.write_text(METRIC)
        for finished, code in ((False, None), (True, None), (True, 7)):
            record(self.work, KEY, self.run, self.folder, code=code, finished=finished)
            with self.assertRaises(ValueError):
                figure_data(self.work, KEY, {**self.run, "status": "succeeded"}, self.folder)
        self.change("UPDATE experiments SET status='succeeded'")
        with self.assertRaises(ValueError):
            figure_data(self.work, KEY, self.run, self.folder)
        self.change("UPDATE experiments SET exit_code=0")
        alternate = self.root / "other" / self.run["id"]
        alternate.mkdir(parents=True)
        (alternate / "output.log").write_text(METRIC)
        for key, run, folder in (("C2:200.2", self.run, self.folder), (KEY, {"id": "other"}, self.folder),
                                 (KEY, self.run, alternate)):
            with self.assertRaises(ValueError):
                figure_data(self.work, key, run, folder)
        self.change("UPDATE experiments SET run_id='other'")
        with self.assertRaises(ValueError):
            figure_data(self.work, KEY, self.run, self.folder)

    def test_figure_no_measurements_is_distinct_from_a_missing_note_or_log(self):
        with self.assertRaises(ValueError):
            figure_data(self.work, KEY, self.run, self.folder)
        self.assertFalse(self.db.exists())
        self.log.write_text("finished without metrics\n")
        record(self.work, KEY, self.run, self.folder, code=0, finished=True)
        self.assertEqual(figure_data(self.work, KEY, self.run, self.folder), [])
        self.log.write_text("different text without metrics\n")
        with self.assertRaises(ValueError):
            figure_data(self.work, KEY, self.run, self.folder)
        self.log.unlink()
        with self.assertRaises(ValueError):
            figure_data(self.work, KEY, self.run, self.folder)

    def test_figure_rejects_modified_missing_or_extra_sql_rows(self):
        self.log.write_text(METRIC)
        record(self.work, KEY, self.run, self.folder, code=0, finished=True)
        snapshot = self.db.read_bytes()
        for sql in (
            "UPDATE metrics SET value=98.5", "UPDATE metrics SET unit='s'", "UPDATE metrics SET name='other'",
            "UPDATE metrics SET line_no=7", "UPDATE metrics SET raw_line=raw_line || ' '", "DELETE FROM metrics",
            "INSERT INTO metrics SELECT thread_key, 2, name, value, unit, raw_line FROM metrics",
            "UPDATE experiments SET output_sha256=NULL",
        ):
            with self.subTest(sql=sql):
                self.db.write_bytes(snapshot)
                self.change(sql)
                with self.assertRaises(ValueError):
                    figure_data(self.work, KEY, self.run, self.folder)

    def test_figure_never_displays_a_partial_series_with_invalid_metrics(self):
        self.log.write_text(METRIC + "\nMETRIC {\n" + METRIC)
        record(self.work, KEY, self.run, self.folder, code=0, finished=True)
        with self.assertRaises(ValueError):
            figure_data(self.work, KEY, self.run, self.folder)
        self.change("UPDATE experiments SET invalid_metrics=0")
        with self.assertRaises(ValueError):
            figure_data(self.work, KEY, self.run, self.folder)

    def test_figure_rejects_oversize_series_instead_of_truncating(self):
        self.log.write_text((METRIC + "\n") * 3)
        record(self.work, KEY, self.run, self.folder, code=0, finished=True)
        self.assertEqual(MAX_FIGURE_POINTS, 100_000)
        with patch("src.experiment_records.MAX_FIGURE_POINTS", 3):
            self.assertEqual(len(figure_data(self.work, KEY, self.run, self.folder)), 3)
        with patch("src.experiment_records.MAX_FIGURE_POINTS", 2), self.assertRaises(ValueError):
            figure_data(self.work, KEY, self.run, self.folder)

    def test_figure_rejects_redirected_or_corrupt_files(self):
        self.log.write_text(METRIC)
        record(self.work, KEY, self.run, self.folder, code=0, finished=True)
        for path in (self.log, self.db, self.folder, self.work):
            original = path.rename(path.with_name(path.name + ".original"))
            path.symlink_to(original)
            with self.assertRaises(ValueError):
                figure_data(self.work, KEY, self.run, self.folder)
            path.unlink()
            original.rename(path)
        self.db.write_bytes(b"x" * 68 + b"RAEX" + b"x" * 100)
        with self.assertRaises(ValueError):
            figure_data(self.work, KEY, self.run, self.folder)

    def test_start_finish_and_duplicate_delivery(self):
        self.assertIsNone(record(self.work, KEY, self.run, self.folder))
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.rows("SELECT status, exit_code, invalid_metrics FROM experiments"),
                         [("running", None, None)])
        raw = f'progress 85%\n{METRIC}\r\nMETRIC {{"name":"件数","value":0,"unit":"件"}}'
        self.log.write_bytes(raw.encode())
        end = {**self.run, "ended": 99.75, "permalink": "https://example.org/test"}
        self.assertEqual(record(self.work, KEY, end, self.folder, code=0, finished=True), raw)
        self.log.write_text("later change")
        self.assertIsNone(record(self.work, KEY, end, self.folder, code=0, finished=True))
        record(self.work, KEY, self.run, self.folder)
        self.assertEqual(self.rows("SELECT * FROM experiments"),
                         [(KEY, "demo", end["permalink"], "合成テスト", "python train.py", "0" * 64, -1, None,
                           10.5, 99.75, "succeeded", 0, str(self.log), str(self.folder / "returncode"),
                           hashlib.sha256(raw.encode()).hexdigest(), 0)])
        self.assertEqual(self.rows("SELECT * FROM metrics ORDER BY line_no"),
                         [(KEY, 2, "accuracy", 91.2, "%", METRIC),
                          (KEY, 3, "件数", 0, "件", raw.splitlines()[-1])])
        self.assertNotIn(self.run["summary"].encode(), self.db.read_bytes())

    def test_log_tail_matches_verified_bytes_after_path_replacement(self):
        raw = (METRIC + "\n").encode() + b"x" * 90000 + "終".encode() + b"y" * 11997 + b"\xff"
        self.log.write_bytes(raw)

        def replace_log(line):
            self.log.rename(self.folder / "original.log")
            self.log.write_text("unverified")
            return _metric(line)

        with patch("src.experiment_records._metric", side_effect=replace_log):
            tail = record(self.work, KEY, self.run, self.folder, code=1, finished=True)
        self.assertEqual(tail, raw[-12000:].decode("utf-8", errors="replace"))
        self.assertEqual(self.rows("SELECT output_sha256 FROM experiments"), [(hashlib.sha256(raw).hexdigest(),)])

    def test_empty_output_is_distinct_from_missing_output(self):
        self.log.touch()
        self.assertEqual(record(self.work, KEY, self.run, self.folder, code=0, finished=True), "")

    def test_invalid_values_do_not_become_measurements_or_zeroes(self):
        bad = [
            b'METRIC {"name":"n","value":null,"unit":"1"}',
            b'METRIC {"name":"n","value":"41","unit":"1"}',
            b'METRIC {"name":"n","value":true,"unit":"1"}',
            b'METRIC {"name":"n","value":NaN,"unit":"1"}',
            b'METRIC {"name":"n","value":1e999,"unit":"1"}',
            b'METRIC {"name":"n","value":0,"unit":""}',
            b'METRIC {"name":"n","value":0,"unit":"1","summary":"guess"}',
            b'METRIC {"name":"n","value":0,"value":1,"unit":"1"}',
            b'METRIC {', b'METRIC \xff', b'METRIC ' + b'x' * 10000,
        ]
        # 巨大な通常行の途中にある JSON は取り込まない。
        self.log.write_bytes(b'\n'.join([*bad, b'x' * 4097 + METRIC.encode(), METRIC.encode(), METRIC.encode()]))
        record(self.work, KEY, self.run, self.folder, code=7, finished=True)
        self.assertEqual(self.rows("SELECT status, exit_code, invalid_metrics FROM experiments"),
                         [("failed", 7, len(bad))])
        self.assertEqual(self.rows("SELECT line_no FROM metrics ORDER BY line_no"), [(len(bad)+2,), (len(bad)+3,)])

    def test_missing_output_is_unknown_and_can_be_reconciled(self):
        self.assertIsNone(record(self.work, KEY, self.run, self.folder, finished=True))
        self.assertEqual(self.rows("SELECT status, exit_code, output_sha256 FROM experiments"), [("unknown", None, None)])
        self.log.write_text(METRIC)
        record(self.work, KEY, self.run, self.folder, finished=True, code=0)
        self.assertEqual(self.rows("SELECT status FROM experiments"), [("succeeded",)])
        self.assertEqual(self.rows("SELECT count(*) FROM metrics"), [(1,)])

    def test_concurrent_creation_and_key_collision(self):
        def start(i):
            record(self.work, f"C1:200.{i}", {**self.run, "id": str(i)}, self.folder.parent / str(i))
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(start, range(8)))
        with self.assertRaises(ValueError):
            record(self.work, KEY, self.run, self.folder)
        self.assertEqual(self.rows("SELECT count(*) FROM experiments"), [(8,)])

    def test_unrelated_db_is_untouched(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE existing (v TEXT)")
        before = self.db.read_bytes()
        with self.assertRaises(ValueError):
            record(self.work, KEY, self.run, self.folder)
        self.assertEqual(self.db.read_bytes(), before)

    def test_database_journal_and_output_redirection_is_blocked(self):
        target = self.root / "other"
        target.write_text("unchanged")
        for suffix in ("", "-journal", "-wal", "-shm"):
            path = self.work / (self.db.name + suffix)
            path.symlink_to(target)
            with self.assertRaises(ValueError):
                record(self.work, KEY, self.run, self.folder)
            path.unlink()
        self.db.hardlink_to(target)
        with self.assertRaises(ValueError):
            record(self.work, KEY, self.run, self.folder)
        self.db.unlink()
        os.mkfifo(self.db)
        with self.assertRaises(ValueError):
            record(self.work, KEY, self.run, self.folder)
        self.db.unlink()
        record(self.work, KEY, self.run, self.folder)
        self.log.symlink_to(target)
        with self.assertRaises((OSError, ValueError)):
            record(self.work, KEY, self.run, self.folder, code=0, finished=True)
        self.assertEqual(self.rows("SELECT status FROM experiments"), [("running",)])
        self.assertEqual(target.read_text(), "unchanged")
