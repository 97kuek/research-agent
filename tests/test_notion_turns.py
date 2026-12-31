"""架空の Slack スレッドで、Notion の連携先と CLI の会話の引き継ぎを照合する。"""

import json
import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

from bot_case import BotTestCase, discover_notion
from src import approvals, config, notion, profiles, request_tools, threadstate


PAGE = "22222222-2222-4222-8222-222222222222"
TOKEN = "fictional-notion-token"


class NotionTurnsTest(BotTestCase):
    def setUp(self):
        super().setUp()
        allowed = {"U1", "U2"}
        self.enterContext(patch.multiple(config, RUNTIME_DIR=self.folder, NOTION_TOKENS={"U1": TOKEN},
                                         ALLOWED_USER_IDS=allowed, ADMIN_USER_IDS=set(), ADMIN_CHANNEL_ID=""))
        self.enterContext(patch.object(self.bot, "ALLOWED_USER_IDS", allowed))
        self.enterContext(patch.object(self.bot, "StatusReporter"))
        self.enterContext(patch.object(self.bot, "thread_brief", return_value="架空の実験"))
        self.post = self.enterContext(patch.object(self.bot, "post_reply", return_value="300.1"))
        profile = profiles.load("research", {"work_dir": str(self.folder)})
        self.enterContext(patch.object(profiles, "from_info", return_value=profile))
        self.client = MagicMock()
        self.client.conversations_info.side_effect = lambda channel: {
            "channel": {"id": channel, "is_member": True, "is_private": False, "is_ext_shared": False}}
        self.client.conversations_replies.return_value = {"messages": []}
        self.api = self.enterContext(patch.object(notion, "Notion", autospec=True)).return_value
        self.sequence = 0

    def call_tool(self, directory, env, tool):
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": tool[0], "arguments": tool[1]}}
        process = subprocess.run(
            [sys.executable, "-I", "-m", "src.request_tools", str(directory)],
            input=json.dumps(req) + "\n", cwd=self.folder, env={request_tools.READER_KEY: env[request_tools.READER_KEY]},
            text=True, capture_output=True, timeout=15)
        self.assertNotIn(TOKEN, str(process))
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(process.stdout)["result"]
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"])

    def turn(self, model, owner="U1", *, thread="100.1", request="実験資料について", reply="応答", tool=None,
             followup=None, during=None):
        self.sequence += 1
        event = {"user": owner, "channel": "C1", "thread_ts": thread, "ts": f"{100 + self.sequence}.1"}
        seen = {}

        def run(prompt, session, model_id, profile, on_event, env):
            directory = profile.request_dir
            context = json.loads((directory / "context.json").read_text())
            seen.update(prompt=prompt, resume=session, context=context, instructions=profile.prompt, env=env)
            current = session or f"session-{self.sequence}"
            on_event({"type": "system", "session_id": current})
            if tool:
                if not (directory / "reader.sock").is_socket():
                    seen["unavailable"] = True
                    return "", None, True
                try:
                    seen["result"] = self.call_tool(directory, env, tool)
                    if followup:
                        seen["followup"] = self.call_tool(directory, env, followup(seen["result"]))
                except Exception as exc:
                    # handle_request は CLI の例外を捕捉するため、テスト側で原因を確認する。
                    seen["error"] = exc
                    return "", None, True
            if during:
                during()
            return reply, current, False

        self.post.reset_mock()
        with (patch.object(self.bot, "run_codex", side_effect=run) as codex,
              patch.object(self.bot, "run_claude", side_effect=run) as claude):
            self.bot.handle_request(self.client, event, request, model)
        self.assertEqual((codex.call_count, claude.call_count), (1, 0) if model == "astra" else (0, 1))
        self.assertNotIn(TOKEN, str(seen))
        if seen.get("unavailable"):
            self.skipTest("ローカルソケットを作成できない環境")
        if "error" in seen:
            raise seen["error"]
        return seen

    def test_both_clis_discover_then_write_in_the_same_admin_or_research_turn(self):
        name = "架空の週報保管庫"
        fields = {"題名": "今週の測定", "集計対象": {"start": "2028-01-03", "end": "2028-01-09"}}
        self.api.create.return_value = {"created": True, "url": "https://example.invalid/weekly"}

        def add(result):
            target, = result["items"]
            self.assertEqual(target["title"], name)
            self.assertFalse(target["used_before"])
            return "add_notion_page", {"database": target["database"], "properties": fields}

        for number, (profile_name, model) in enumerate((("default", "astra"), ("research", "opus"))):
            profile = profiles.load(profile_name, {"work_dir": str(self.folder)})
            admin = "C1" if profile_name == "default" else "C9"
            with (self.subTest(profile=profile_name, model=model),
                  patch.object(config, "ADMIN_CHANNEL_ID", admin),
                  patch.object(profiles, "from_info", return_value=profile)):
                thread = f"200.{number}"
                source = f"33333333-3333-4333-8333-33333333333{number}"
                self.api.reset_mock()
                self.api.targets.return_value = {"items": [{"id": source, "title": name}]}
                seen = self.turn(model, thread=thread, request=f"Notion の「{name}」に今週の測定を追加して",
                                 tool=("find_notion_targets", {"kind": "database"}), followup=add,
                                 reply="今週の測定を保存しました。")
                self.api.targets.assert_called_once_with("database", None, query=None)
                self.api.create.assert_called_once_with(source, properties=fields)
                self.assertEqual(seen["followup"], self.api.create.return_value)
                self.assertEqual(self.post.call_args.args[1:4], ("C1", thread, "今週の測定を保存しました。"))
                self.client.chat_postEphemeral.assert_not_called()
                self.api.search.return_value = {"items": [{"dates": {"集計対象": fields["集計対象"]}}]}
                key = seen["result"]["items"][0]["database"]
                listing = self.turn(model, thread=thread, request="Notion の予定ある？",
                                    tool=("search_notion", {"database": key}))
                self.api.search.assert_called_once_with(source)
                self.assertEqual(listing["result"], self.api.search.return_value)

    def test_same_title_targets_have_distinct_keys_private_to_the_requester(self):
        name = "架空の合同ゼミ"
        sources = [PAGE, "44444444-4444-4444-8444-444444444444"]
        self.api.targets.return_value = {"items": [{"id": uid, "title": name} for uid in sources]}
        seen = self.turn("astra", tool=("find_notion_targets", {"kind": "database", "query": name}),
                         reply=f"「{name}」が2件あります。どちらに追加しますか？")
        keys = [item["database"] for item in seen["result"]["items"]]
        self.assertEqual(len(set(keys)), 2)
        self.assertCountEqual([notion.grant("U1", "C1", "read:" + key)[0].source_id for key in keys], sources)
        self.api.create.assert_not_called()
        peer = self.turn("opus", owner="U2")
        self.assertIsNone(peer["resume"])
        self.assertFalse(peer["context"]["notion_search"])
        for value in (*keys, name):
            self.assertNotIn(value, str(peer))

    def test_external_sharing_drops_private_history_but_still_answers(self):
        self.turn("astra", reply="架空の非公開資料")
        self.client.conversations_info.side_effect = lambda channel: {
            "channel": {"id": channel, "is_member": True, "is_ext_shared": True}}
        seen = self.turn("opus", request="こんにちは")
        self.assertNotIn("notion_search", seen["context"])
        self.assertFalse(set(request_tools.NOTION_TOOLS) & {t["name"] for t in request_tools._tools(seen["context"])})
        self.assertNotIn("架空の非公開資料", seen["prompt"])
        self.assertEqual(self.post.call_args.args[3], "応答")

    def test_switching_cli_preserves_handoff_only_with_the_same_grant(self):
        self.turn("astra", reply="例の比較結果")
        owner = self.turn("opus", reply="例の補足")
        self.assertIn("例の比較結果", owner["prompt"])
        with patch.dict(os.environ, owner["env"]):
            rid = approvals.request(self.KEY, "git push", "送信")
        self.client.chat_postMessage.return_value = {"ts": "103.9"}
        peer = self.turn("opus", "U2")
        self.assertNotIn("例の補足", peer["prompt"])
        self.assertIsNone(peer["resume"])
        self.assertNotIn(rid, peer["prompt"])
        self.assertIn(rid, self.turn("opus")["prompt"])

    def test_access_changed_after_read_withholds_reply_and_ends_turn(self):
        parent = discover_notion(notion.account(), "実験資料", kind="page")
        self.api.read_child.return_value = {"id": PAGE, "text": "架空の非公開本文"}
        seen = self.turn("opus", reply="架空の非公開本文",
                         tool=("read_notion", {"database": parent.key, "page": PAGE}),
                         during=config.NOTION_TOKENS.clear)
        self.assertEqual(seen["result"], self.api.read_child.return_value)
        self.api.read_child.assert_called_once_with(parent.source_id, page=PAGE)
        self.post.assert_not_called()
        self.client.chat_postMessage.assert_not_called()
        self.assertFalse(threadstate.get(self.KEY).get("turns"))
        self.assertNotIn("架空の非公開本文", str(threadstate.get(self.KEY)))
        self.assertIsNone(self.turn("opus")["resume"])
