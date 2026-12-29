"""架空の実行と評価だけで集計を確かめる。"""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from src.usage_report import report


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

    def test_votes_do_not_multiply_usage_or_expose_ids(self):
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
        self.log(reply_id="second", success=False, failure="timeout", attempts=2, timeouts=2)
        self.log(reply_id="third", input_tokens=None, output_tokens=None, cache_tokens=None, total_tokens=None)
        before = self.db.read_bytes()
        result = report(self.root)
        self.assertEqual(self.db.read_bytes(), before)
        for part in ("成功 2/3件", "合計 4.500秒", "試行 4回", "時間切れ 3回", "時間切れ 1件",
                     "トークン 126（入力 20、出力 6、キャッシュ 100）", "計測 2/3件",
                     "評価済み 1件（👍 1票、👎 1票）", "未評価 1件", "照合なし 1件", "実行記録を照合できない回答 1件"):
            self.assertIn(part, result)
        for private in ("first", "second", "third", "非公開", "C123", "U123", "U456"):
            self.assertNotIn(private, result)

    def test_tasks_and_legacy_runs_without_ids(self):
        self.log(feedback=True, success=False)
        self.log(scheduled=True, provider="claude", model="claude-opus-4-8", effort="high")
        self.log(experiment=True, input_tokens=0, output_tokens=0, cache_tokens=0, total_tokens=0)
        self.log(probe=True, input_tokens=None, output_tokens=None, cache_tokens=None, total_tokens=None)
        self.log(review=True, scheduled=True)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE replies(channel, message_ts)")
        result = report(self.root)
        for part in ("実行 5件", "回答 ID のある評価記録なし", "改善 / codex", "理由不明 1件", "評価分析 / codex",
                     "定期実行 / claude / claude-opus-4-8 / high", "実験分析", "モデル確認",
                     "トークン 0（", "トークン 未取得"):
            self.assertIn(part, result)
        self.assertEqual(result.count("照合なし 1件"), 3)

    def test_missing_and_broken_records_are_visible(self):
        self.assertIn("まだありません", report(self.root))
        self.assertEqual(list(self.root.iterdir()), [])
        self.usage.write_bytes(b"{\n\xff\nnull\n{}\n")
        self.log(duration_seconds=float("nan"))
        self.log(input_tokens=-1)
        self.log(success=False, failure="機密")
        result = report(self.root)
        for part in ("実行 1件", "形式不正で除外 6行", "評価ファイルなし", "照合なし 1件", "理由不明 1件"):
            self.assertIn(part, result)
        self.assertNotIn("機密", result)
        self.assertFalse(self.db.exists())
        self.db.write_bytes(b"not a database")
        self.assertIn("評価ファイルを読み取れませんでした", report(self.root))
