"""定期実行は本人が登録時に選んだ Notion の接続先と操作だけを使える。"""

import json
import sqlite3
import unittest
from contextlib import closing
from unittest import mock
from uuid import uuid4

import test_scheduler
from src import config, jobs, notion, request_tools

_READ = {"notion_schema", "search_notion", "read_notion"}


class ScheduledNotionTest(unittest.TestCase):
    def setUp(self):
        self.case = test_scheduler.SchedulerTest()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.info["is_ext_shared"] = False
        self.enterContext(mock.patch.object(config, "RUNTIME_DIR", self.case.root))
        self.enterContext(mock.patch.object(config, "NOTION_TOKENS", {"U1": "fake"}))
        self.api = self.enterContext(mock.patch.object(notion, "Notion")).return_value
        self.api.create.return_value = {"created": True}
        self.api.search.return_value = {"items": []}
        self.auth = notion.account()
        version = self.auth.version("U1")
        self.papers = self.auth.bind("U1", "C1", str(uuid4()), "論文", True, version=version)
        self.notes = self.auth.bind("U1", "C1", str(uuid4()), "議事録", True, version=version)

    def schedule(self, permission):
        previous = self.case.job
        self.case.job = self.case.store.save(
            owner="U1", channel="C1", thread="100.1", task="論文の新着を調べる",
            cron="0 8 * * *", timezone="Asia/Tokyo", lead_minutes=15, model="sol", effort="high",
            scope=previous["scope"], now=self.case.start - 60, notion=permission,
            job_id=previous["id"], revision=previous["revision"],
        )

    def exercise(self, check):
        # テスト中の失敗が CLI の失敗として処理されないよう、実行が終わってから報告する。
        failures = []

        def run(*args):
            profile, env = args[6], args[8]
            try:
                directory = profile.request_dir
                self.assertIsNotNone(directory)
                context = json.loads((directory / "context.json").read_text())
                self.assertEqual(list(context["notion"]), [self.papers.key])
                self.assertNotIn("fake", repr(context) + repr(env))
                tools = {item["name"] for item in request_tools._tools(context)}
                if not (directory / "reader.sock").is_socket():
                    self.skipTest("ローカルソケットを作成できない環境")

                def call(name, **options):
                    return request_tools._call(directory, context, name, {"database": self.papers.key, **options},
                                               env[request_tools.READER_KEY])

                check(tools, call)
            except Exception as exc:
                failures.append(exc)
            return test_scheduler.run_turn(*args)

        self.case.turn.side_effect = run
        self.case.prepare()
        self.case.turn.assert_called_once()
        if failures:
            raise failures[0]
        self.assertFalse(self.case.turn.call_args.args[6].request_dir.exists())

    def test_no_database_selected_does_not_expose_any_tools(self):
        self.case.prepare()
        self.assertIsNone(self.case.turn.call_args.args[6].request_dir)
        self.assertNotIn(request_tools.READER_KEY, self.case.turn.call_args.args[8])
        self.assertFalse(self.api.method_calls)

    def test_read_only_schedule_cannot_write_even_with_writable_binding(self):
        self.schedule("read:" + self.papers.key)

        def check(tools, call):
            self.assertEqual(tools, _READ)
            self.assertFalse(call("search_notion", query="比較")["isError"])
            with self.assertRaises(ValueError):
                call("add_notion_page", properties={"題名": "例"})
            with self.assertRaises(ValueError):
                call("search_notion", database=self.notes.key, query="別の資料")

        self.exercise(check)
        self.api.search.assert_called_once_with(self.papers.source_id, query="比較")
        self.api.create.assert_not_called()

    def test_add_schedule_cannot_update_and_loses_access_after_edit(self):
        self.schedule("add:" + self.papers.key)
        props = {"題名": "比較", "DOI": "10.0000/example"}

        def check(tools, call):
            self.assertEqual(tools, _READ | {"add_notion_page"})
            with self.assertRaises(ValueError):
                call("add_notion_page", properties=props, page=str(uuid4()))
            self.assertFalse(call("add_notion_page", properties=props, unique_by="DOI")["isError"])
            self.schedule("read:" + self.papers.key)
            self.assertTrue(call("add_notion_page", properties=props)["isError"])

        self.exercise(check)
        self.api.create.assert_called_once_with(self.papers.source_id, properties=props, unique_by="DOI")
        self.api.update.assert_not_called()
        self.assertIsNone(self.case.store.take_ready(self.case.due))

    def test_revocation_before_execution(self):
        self.schedule("read:" + self.papers.key)
        self.auth.unbind("U1", "C1", self.papers.key)
        self.case.prepare()
        self.case.turn.assert_not_called()
        self.assertFalse(self.api.method_calls)

    def test_another_owner_cannot_use_this_binding(self):
        config.ALLOWED_USER_IDS.add("U2")
        config.NOTION_TOKENS["U2"] = "other"
        other = notion.account()
        binding = other.bind("U2", "C1", self.papers.source_id, "論文", True, version=other.version("U2"))
        self.schedule("add:" + binding.key)
        self.case.prepare()
        self.case.turn.assert_not_called()
        self.assertFalse(self.api.method_calls)

    def test_revocation_before_delivery_hides_prepared_reply(self):
        self.schedule("read:" + self.papers.key)
        self.case.prepare()
        self.case.turn.assert_called_once()
        self.auth.unbind("U1", "C1", self.papers.key)
        self.case.deliver(self.case.store.take_ready(self.case.due))
        self.case.post.assert_not_called()
        self.case.upload.assert_not_called()

    def test_external_sharing_enabled_after_preparation_blocks_delivery(self):
        self.schedule("read:" + self.papers.key)
        self.case.prepare()
        self.case.turn.assert_called_once()
        self.case.info["is_ext_shared"] = True
        self.case.deliver(self.case.store.take_ready(self.case.due))
        self.case.post.assert_not_called()
        self.case.upload.assert_not_called()

    def test_time_only_edit_preserves_permission_and_unknown_database_is_rejected(self):
        self.schedule("add:" + self.papers.key)
        context = {"timezone": "Asia/Tokyo", "jobs": [self.case.job], "improvements": False,
                   "notion": notion.databases("U1", "C1")}
        edit = {"job_id": self.case.job["id"], "cron": "0 9 * * *"}
        self.assertEqual(request_tools._validate("schedule_task", edit, context)["arguments"]["notion"],
                         self.case.job["notion"])
        del context["notion"][self.papers.key]
        with self.assertRaises(ValueError):
            request_tools._validate("schedule_task", edit, context)

    def test_old_schedule_table_migrates_with_no_notion_access(self):
        path = self.case.root / "older.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE jobs(
                id TEXT PRIMARY KEY, revision INTEGER, active INTEGER, owner TEXT, channel TEXT, thread TEXT,
                task TEXT, cron TEXT, timezone TEXT, lead_minutes INTEGER, model TEXT, effort TEXT, scope TEXT,
                next_at REAL)""")
            db.execute("""INSERT INTO jobs VALUES('old',1,1,'U1','C1','100.1','集計','0 8 * * *','UTC',
                                                   0,'opus','high','study',123)""")
        for _ in range(2):
            row, = jobs.Store(path).list("U1", "C1", "100.1")
            self.assertEqual((row["task"], row["next_at"], row["notion"]), ("集計", 123, ""))
