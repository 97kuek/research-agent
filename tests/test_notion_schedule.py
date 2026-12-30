"""定期実行は本人が登録時に選んだ Notion の接続先と操作だけを使える。"""

import json
from unittest import mock
from uuid import uuid4

import test_scheduler
from bot_case import discover_notion
from src import config, notion, request_tools

_READ = {"notion_schema", "search_notion", "read_notion", "read_research_guide", "read_paper_history"}


class ScheduledNotionTest(test_scheduler.SchedulerCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.multiple(config, RUNTIME_DIR=self.root, ENV_FILE=self.root / ".env",
                                               NOTION_TOKENS={"U1": "fake"}))
        self.api = self.enterContext(mock.patch.object(notion, "Notion")).return_value
        self.api.create.return_value = {"created": True}
        self.api.search.return_value = {"items": []}
        self.papers = discover_notion(notion.account(), "論文")

    def schedule(self, permission, *, cancel_due_at=None):
        self.job = self.store.save(**self.params, notion=permission,
                                   job_id=self.job["id"], revision=self.job["revision"], cancel_due_at=cancel_due_at)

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
            return self.turn.return_value

        self.turn.side_effect = run
        self.prepare()
        self.turn.assert_called_once()
        if failures:
            raise failures[0]
        self.assertFalse(self.turn.call_args.args[6].request_dir.exists())

    def test_read_only_schedule_cannot_write_even_with_writable_binding(self):
        notes = discover_notion(notion.account(), "議事録")
        self.schedule("read:" + self.papers.key)

        def check(tools, call):
            self.assertEqual(tools, _READ)
            self.assertFalse(call("search_notion", query="比較")["isError"])
            with self.assertRaises(ValueError):
                call("add_notion_page", properties={"題名": "例"})
            with self.assertRaises(ValueError):
                call("search_notion", database=notes.key, query="別の資料")

        self.exercise(check)
        self.assertNotIn("add_notion_page", self.turn.call_args.args[6].prompt)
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
            self.schedule("read:" + self.papers.key, cancel_due_at=self.due)
            denied = call("add_notion_page", properties=props)
            self.assertTrue(denied["isError"])
            self.assertIn("書き込んでいません", denied["content"][0]["text"])

        self.exercise(check)
        self.api.create.assert_called_once_with(self.papers.source_id, properties=props, unique_by="DOI")
        self.api.update.assert_not_called()
        self.assertIsNone(self.store.take_ready(self.due))

    def test_revocation_before_execution(self):
        self.schedule("read:" + self.papers.key)
        config.NOTION_TOKENS.clear()
        self.prepare()
        self.turn.assert_not_called()
        self.assertFalse(self.api.method_calls)

    def test_each_notion_operation_checks_slack_once_and_rechecks_before_writing(self):
        self.schedule("add:" + self.papers.key)
        run = self.store.claim(self.start)
        with (mock.patch.object(request_tools, "serve_reader") as serve,
              test_scheduler.scheduler._scheduled_tools(self.client, self.store, run, self.profile, {})):
            call = serve.call_args.args[-1]
            call("search_notion", {"database": self.papers.key, "query": "比較"})
            self.client.conversations_info.assert_called_once_with(channel="C1")
            self.client.conversations_info.reset_mock()

            def revoke(*args, **kwargs):
                self.schedule("read:" + self.papers.key, cancel_due_at=self.due)
                self.api.before_write()

            self.api.create.side_effect = revoke
            with self.assertRaisesRegex(notion.NotionError, "書き込んでいません"):
                call("add_notion_page", {"database": self.papers.key, "properties": {"題名": "比較"}})
            self.assertEqual(self.client.conversations_info.call_count, 2)

    def test_delivery_rechecks_notion_without_repeating_the_task(self):
        self.schedule("read:" + self.papers.key)
        self.prepare()
        self.api.schema.side_effect = [notion.NotionTemporaryError("一時障害"), notion.NotionError("共有解除")]
        with mock.patch.object(test_scheduler.scheduler.time, "time", return_value=self.due):
            self.deliver(self.store.take_ready(self.due))
        self.post.assert_not_called()
        self.assert_delivery_blocked(self.store.take_ready(self.due + 30))
        self.api.schema.assert_called_with(self.papers.source_id)
        self.turn.assert_called_once()

    def test_access_changed_during_notion_verification_blocks_delivery(self):
        self.schedule("read:" + self.papers.key)
        changes = {"Slack": lambda _: self.info.update(is_ext_shared=True),
                   "Notion": lambda _: config.NOTION_TOKENS.clear()}
        for day, (name, change) in enumerate(changes.items()):
            with self.subTest(revoked=name):
                self.info["is_ext_shared"] = False
                self.api.schema.reset_mock()
                self.api.schema.side_effect = change
                offset = day * 86400
                self.prepare(offset)
                self.assert_delivery_blocked(self.store.take_ready(self.due + offset))
                self.api.schema.assert_called_once_with(self.papers.source_id)

    def test_external_sharing_enabled_after_preparation_blocks_delivery(self):
        self.schedule("read:" + self.papers.key)
        ready = self.prepare_delivery()
        self.info["is_ext_shared"] = True
        self.assert_delivery_blocked(ready)
