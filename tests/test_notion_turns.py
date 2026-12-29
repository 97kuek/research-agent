"""架空の Slack スレッドで、Notion の連携先と CLI の会話の引き継ぎを照合する。"""

import json
import subprocess
import sys
from unittest.mock import MagicMock, patch

from test_turns import BotTestCase
from src import config, notion, profiles, request_tools, sessions, threadstate


PARENT = "11111111-1111-4111-8111-111111111111"
PAGE = "22222222-2222-4222-8222-222222222222"
TOKEN = "fictional-notion-token"


class NotionTurnsTest(BotTestCase):
    def setUp(self):
        super().setUp()
        allowed = {"U1", "U2"}
        self.enterContext(patch.multiple(config, RUNTIME_DIR=self.folder, NOTION_TOKENS={"U1": TOKEN},
                                         ALLOWED_USER_IDS=allowed, ADMIN_USER_IDS=set(), ADMIN_CHANNEL_ID=""))
        self.enterContext(patch.object(self.bot, "ALLOWED_USER_IDS", allowed))
        self.enterContext(patch.object(sessions, "SESSIONS_FILE", self.folder / "sessions.json"))
        self.enterContext(patch.object(self.bot, "StatusReporter"))
        self.enterContext(patch.object(self.bot, "thread_brief", return_value="架空の実験"))
        self.post = self.enterContext(patch.object(self.bot, "post_reply"))
        profile = profiles.load("research", {"work_dir": str(self.folder)})
        self.enterContext(patch.object(profiles, "from_info", return_value=profile))
        self.client = MagicMock()
        self.client.conversations_info.side_effect = lambda channel: {
            "channel": {"id": channel, "is_member": True, "is_private": False, "is_ext_shared": False}}
        self.client.conversations_replies.return_value = {"messages": []}
        self.api = self.enterContext(patch.object(notion, "Notion", autospec=True)).return_value
        self.auth = notion.account()
        self.binding = self.auth.bind("U1", "C1", PARENT, "実験資料", True, version=self.auth.version("U1"), kind="page")
        self.sequence = 0

    def turn(self, model, owner="U1", *, thread="100.1", reply="応答", tool=None, during=None):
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
                req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool[0], "arguments": tool[1]}}
                seen["process"] = subprocess.run(
                    [sys.executable, "-I", "-m", "src.request_tools", str(directory)],
                    input=json.dumps(req) + "\n", cwd=self.folder, env={request_tools.READER_KEY: env[request_tools.READER_KEY]},
                    text=True, capture_output=True, timeout=15)
            if during:
                during()
            return reply, current, False

        self.post.reset_mock()
        with (patch.object(self.bot, "run_codex", side_effect=run) as codex,
              patch.object(self.bot, "run_claude", side_effect=run) as claude):
            self.bot.handle_request(self.client, event, "実験資料について", model)
        self.assertEqual((codex.call_count, claude.call_count), (1, 0) if model == "astra" else (0, 1))
        self.assertNotIn(TOKEN, str(seen))
        if seen.get("unavailable"):
            self.skipTest("ローカルソケットを作成できない環境")
        if tool:
            process = seen.pop("process")
            self.assertEqual(process.returncode, 0, process.stderr)
            result = json.loads(process.stdout)["result"]
            self.assertFalse(result["isError"], result)
            seen["result"] = json.loads(result["content"][0]["text"])
        return seen

    def test_each_cli_resumes_only_the_users_own_linked_session(self):
        for model, thread in (("astra", "100.1"), ("opus", "100.2")):
            with self.subTest(model=model):
                first = self.turn(model, thread=thread)
                self.assertIsNone(first["resume"])
                self.assertEqual(list(first["context"]["notion"]), [self.binding.key])
                again = self.turn(model, thread=thread)
                self.assertEqual(again["resume"], f"session-{self.sequence - 1}")
                peer = self.turn(model, "U2", thread=thread)
                self.assertIsNone(peer["resume"])
                self.assertEqual(peer["context"]["notion"], {})
                self.assertNotIn(self.binding.key, str(peer))
                self.assertEqual(self.post.call_args.args[3], "応答")

    def test_switching_cli_preserves_handoff_only_with_the_same_grant(self):
        self.turn("astra", reply="例の比較結果")
        self.assertIn("例の比較結果", self.turn("opus", reply="例の補足")["prompt"])
        peer = self.turn("astra", "U2")
        self.assertNotIn("例の補足", peer["prompt"])
        self.assertIsNone(peer["resume"])

    def test_unbinding_invalidates_both_cli_sessions_and_handoff(self):
        self.turn("opus")
        self.turn("astra", reply="以前の接続先の要約")
        self.assertTrue(self.auth.unbind("U1", "C1", self.binding.key))
        for model in ("opus", "astra"):
            with self.subTest(model=model):
                seen = self.turn(model)
                self.assertIsNone(seen["resume"])
                self.assertNotIn("以前の接続先の要約", seen["prompt"])
                self.assertEqual(seen["context"]["notion"], {})

    def test_access_changed_after_read_withholds_reply_and_ends_turn(self):
        self.api.read_child.return_value = {"id": PAGE, "text": "架空の非公開本文"}
        seen = self.turn("opus", reply="架空の非公開本文",
                         tool=("read_notion", {"database": self.binding.key, "page": PAGE}),
                         during=lambda: self.auth.unbind("U1", "C1", self.binding.key))
        self.assertEqual(seen["result"], self.api.read_child.return_value)
        self.api.read_child.assert_called_once_with(PARENT, page=PAGE)
        self.post.assert_not_called()
        self.client.chat_postMessage.assert_not_called()
        self.assertFalse(threadstate.get(self.KEY).get("turns"))
        self.assertNotIn("架空の非公開本文", str(threadstate.get(self.KEY)))
        self.assertIsNone(self.turn("opus")["resume"])

    def test_interactive_mcp_adds_full_japanese_body_under_selected_parent(self):
        body = "架空の測定結果\n" * 1000
        self.assertEqual(len(body), 8000)
        self.api.create_child.return_value = {"id": PAGE, "url": "https://example.invalid/results", "created": True}
        seen = self.turn("astra", tool=("add_notion_page", {"database": self.binding.key,
                                                            "title": "架空の実験結果", "body": body}))
        self.api.create_child.assert_called_once_with(PARENT, title="架空の実験結果", body=body)
        self.assertEqual(seen["result"], self.api.create_child.return_value)
        self.assertEqual(self.post.call_args.args[3], "応答")
        self.client.chat_postMessage.assert_not_called()
