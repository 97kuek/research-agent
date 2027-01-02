"""架空の実行と評価だけで集計を確かめる。"""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from src.usage_report import report, thread_records, weekly_models


class UsageReportTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.usage = self.root / "usage.jsonl"
        self.db = self.root / "ratings.sqlite3"

    def log(self, **changes):
        row = dict(provider="codex", model="gpt-6.3-astra", effort="medium", duration_seconds=1.5,
                   success=True, input_tokens=10, output_tokens=3, cache_tokens=50, total_tokens=63)
        with self.usage.open("a") as out:
            print(json.dumps(row | changes), file=out)

    def test_weekly_counts_use_only_identifiable_successful_runs_in_this_channel(self):
        def log(reply_id, **changes):
            self.log(reply_id=reply_id, **({"timestamp": "1970-01-01T09:00:10+09:00"} | changes))

        log("first", channel="C1")
        log("first", channel="C1")
        log("old")
        log("ambiguous")
        log("unknown")
        log("other", channel="C2")
        log("clash", channel="C1")
        log("clash", channel="C2")
        log("end", channel="C1", timestamp="1970-01-01T00:00:20Z")
        log("early", channel="C1", timestamp="1970-01-01T00:00:09Z")
        log("bad", channel="C1", timestamp="broken")
        log("failed", channel="C1", success=False)
        log("old-weekly", channel="C1", weekly=True, scheduled=True)
        for flag in ("probe", "review", "onboarding", "feedback", "weekly"):
            log(flag, channel="C1", **{flag: True})
            log("new-" + flag, channel="C1", task=flag)
        with self.usage.open("ab") as out:
            out.write(b"\xff\nnull\n{\n")
        self.assertEqual(weekly_models(self.root, "C1", 10, 20), ([("gpt-6.3-astra", 1)], True))
        self.assertFalse(self.db.exists())
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                CREATE TABLE replies(channel, reply_id);
                INSERT INTO replies VALUES ('C1','old'), ('C1','old'), ('C1','ambiguous'), ('C2','ambiguous');
            """)
        for i, fields in enumerate(({"scheduled": True}, {"task": "scheduled"}, {"task": "experiment"})):
            log(f"job{i}", channel="C1", model="gpt-6.2-sol", **fields)
        log("fourth", channel="C1", model="gpt-6-luna")
        log("experiment", channel="C1", experiment=True, model="claude-opus-5-5", provider="claude")
        self.assertEqual(weekly_models(self.root, "C1", 10, 20),
                         ([("gpt-6.2-sol", 3), ("gpt-6.3-astra", 2), ("claude-opus-5-5", 1), ("gpt-6-luna", 1)], True))
        self.assertEqual(weekly_models(self.root, "C2", 10, 20), ([("gpt-6.3-astra", 1)], True))
        self.assertEqual(weekly_models(self.root, "C3", 10, 20), ([], True))

    def test_receipts_match_usage_without_reporting_legacy_votes_or_ids(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                CREATE TABLE replies(channel, message_ts, reply_id);
                CREATE TABLE ratings(channel, message_ts, user_id, value, PRIMARY KEY(channel,message_ts,user_id));
                INSERT INTO replies VALUES ('C123','1','first'), ('C456','1','second'), ('C123','2','missing');
                INSERT INTO ratings VALUES ('C123','1','U123','up'), ('C123','1','U456','up');
                INSERT OR REPLACE INTO ratings VALUES ('C123','1','U456','down');
                INSERT INTO ratings VALUES ('C456','1','U123',NULL);
            """)
        self.log(reply_id="first", text="非公開の依頼", attempts=2, timeouts=1)
        self.log(reply_id="first", text="非公開の依頼", attempts=2, timeouts=1)
        self.log(reply_id="second", success=False, failure="timeout", attempts=2, timeouts=2)
        self.log(reply_id="third", input_tokens=None, output_tokens=None, cache_tokens=None, total_tokens=None)
        before = self.db.read_bytes()
        result = report(self.root)
        self.assertEqual(self.db.read_bytes(), before)
        for part in ("成功 2/3件", "トークン 126", "計測 2/3件",
                     "Slack 本文の投稿確認 2/3件", "照合なし 1件", "実行記録を照合できない回答 1件"):
            self.assertIn(part, result)
        for private in ("ボタン評価", "票なし", "👍", "👎", "first", "second", "third", "非公開", "C123", "U123", "U456"):
            self.assertNotIn(private, result)
        self.log()
        self.log()
        self.assertIn("実行 5件", report(self.root))
        self.usage.unlink()
        self.assertEqual(weekly_models(self.root, "C123", 10, 20), ([], True))

    def test_missing_or_ambiguous_usage_keeps_the_original_place_in_the_thread(self):
        self.assertTrue(thread_records(self.root, "C1", "9.1")["incomplete"])
        self.assertFalse(self.db.exists())
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE replies(channel, thread_ts, message_ts, reply_id)")
            db.executemany("INSERT INTO replies VALUES ('C1','9.1',?,?)", [(f"{i}.1", str(i)) for i in range(9, 21)])
            db.execute("INSERT INTO replies VALUES ('C2','9.1','17.1','17')")
        with self.usage.open("ab") as out:
            out.write(b"null\n{\n")
        for i in range(9, 19):
            self.log(reply_id=str(i), text="private")
        self.log(reply_id="18", total_tokens=999, input_tokens=946)
        self.log(reply_id="19", channel="C2")
        first = thread_records(self.root, "C1", "9.1")
        self.assertTrue(first["incomplete"])
        self.assertEqual(len(first["replies"]), 10)
        self.assertEqual(first["replies"][:4],
                         [{"message_ts": f"{i}.1", "unavailable": True} for i in (20, 19, 18, 17)])
        self.assertNotIn("private", str(first))
        self.assertEqual(first["replies"][4]["total_tokens"], 63)
        last = thread_records(self.root, "C1", "9.1", before=first["next_before"])
        self.assertEqual([r["message_ts"] for r in last["replies"]], ["10.1", "9.1"])
        self.assertNotIn("next_before", last)
        with self.assertRaises(ValueError):
            thread_records(self.root, "C1", "9.1", before="C2:10.1")
