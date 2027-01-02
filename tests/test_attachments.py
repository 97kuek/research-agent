"""添付の渡し方（Office の添付を PDF にすること、スレッドの前の投稿も渡すこと）を確かめる。

実行: uv run python -m unittest discover -s tests
"""

import subprocess
import tempfile
import unittest
import urllib.request
from dataclasses import replace
from pathlib import Path
from unittest import mock

from restart_case import RestartTestCase, init, init_and_die
from src import attachments, config, memory, memory_store, profiles, threadstate, workspace


def fake_urlopen():
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.headers.get_content_type.return_value = "text/plain"
    response.read.return_value = b"data"
    return mock.Mock(return_value=response)


def message(ts, user="U1", text="", files=(), **fields):
    return {"ts": ts, "user": user, "text": text, "files": [file(name) for name in files], **fields}


def file(name, url="https://files.slack.com/files-pri/T1-F1/download/x"):
    return {"id": f"F_{name}", "name": name, "size": 4, "url_private_download": url, "mimetype": "text/plain"}


class AttachmentTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.urlopen = fake_urlopen()
        self.enterContext(mock.patch.multiple(
            attachments, ATTACHMENTS_DIR=self.dir, ALLOWED_USER_IDS={"U1"}))
        self.soffice = self.enterContext(mock.patch("shutil.which", return_value=None))
        self.enterContext(mock.patch("urllib.request.urlopen", self.urlopen))

    def test_original_is_passed_quietly_without_soffice(self):
        source = {**file("資料.pptx"), "mimetype": "application/pptx"}
        with self.assertNoLogs(attachments.log):
            saved = attachments.download({"channel": "C1", "ts": "1.2", "files": [source]})
        self.soffice.assert_called_once_with("soffice")
        self.assertEqual(saved[0][1], "application/pptx")
        self.assertEqual(saved[0][0].suffix, ".pptx")
        for text in (attachments.describe(saved), attachments.describe_earlier([("", saved)])):
            self.assertIn("原本のみ", text)
            self.assertNotIn("失敗", text)

    def test_conversion_failures_keep_original_and_log_no_names_or_commands(self):
        self.soffice.return_value = "soffice"
        for error in (subprocess.TimeoutExpired(["soffice", "/private/input"], 1), OSError("/private/input"), None):
            with self.subTest(error=error), mock.patch("subprocess.run", side_effect=error):
                with self.assertLogs(attachments.log, "WARNING") as logs:
                    (path, _), = attachments.fetch("C1", "1.2", [file("資料.pptx")])
                self.assertEqual(path.read_bytes(), b"data")
                self.assertNotIn("資料", str(logs.output))
                self.assertNotIn("/private", str(logs.output))

    def test_spreadsheets_keep_values_and_formulas_even_with_an_old_preview(self):
        for ext in (".xlsx", ".XLS", ".ods"):
            source = file("測定値" + ext)
            saved, = attachments.fetch("C1", "1.2", [source])
            path = attachments.saved_path("C1", "1.2", source)
            self.assertEqual(saved[0], path)
            path.with_suffix(".pdf").touch()
            self.assertEqual(attachments.saved_entry(path, saved[1]), saved)
            self.assertNotIn("原本のみ", attachments.describe([saved]))
        self.soffice.assert_not_called()

    def test_unreported_size_is_checked_during_download(self):
        notices = []
        read = self.urlopen.return_value.__enter__.return_value.read
        read.return_value = mock.MagicMock()
        read.return_value.__len__.return_value = attachments.MAX_ATTACHMENT_BYTES + 1
        source = {"id": "F1", "name": "log.txt", "url_private": "https://files.slack.com/x"}
        with self.assertLogs(attachments.log, "WARNING") as logs:
            saved = attachments.fetch("C1", "101.1", [source], notices)
        read.assert_called_once_with(attachments.MAX_ATTACHMENT_BYTES + 1)
        self.assertEqual(saved, [])
        self.assertIn("容量", notices[0])
        self.assertIn("log.txt", notices[0])
        self.assertNotIn("log.txt", str(logs.output))
        self.assertFalse((self.dir / "C1").exists())

    def test_disallowed_uploads_never_receive_a_slack_token(self):
        outside = file("drive.md", url="https://docs.google.com/document/d/x")
        client = mock.MagicMock()
        for post in (
            message("101.1", user="U9", files=["other.md"]),
            message("102.1", user=None, bot_id="B1", files=["bot.html"]),
            message("103.1", user="U1", bot_id="B1", files=["app.html"]),
            {**message("104.1"), "files": [outside]},
        ):
            with self.subTest(ts=post["ts"]):
                client.conversations_replies.return_value = [{"messages": [post]}]
                self.assertEqual(attachments.earlier(client, "C1", "100.1", "200.1", False), [])
                self.urlopen.assert_not_called()


class TurnTest(RestartTestCase):
    """依頼（bot.handle_request）のプロンプトに、スレッドの前の投稿が付くことを確かめる。"""

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.multiple(
            attachments, ATTACHMENTS_DIR=self.folder / "attachments", ALLOWED_USER_IDS={"U1"}))
        self.enterContext(mock.patch("urllib.request.urlopen", fake_urlopen()))
        self.client.conversations_replies.return_value = [{"messages": [
            message("100.1", text="図の見直し"),
            message("101.1", files=["draft.md"]),
        ]}]

    def enable_memory(self):
        store = mock.Mock()
        store.visible.return_value = ([], [])
        store.excluded.return_value = {"102.1"}
        self.enterContext(mock.patch.multiple(memory, _store=store, _team="T1"))
        self.addCleanup(memory._hidden.cache_clear)
        self.enterContext(mock.patch.object(config, "ADMIN_CHANNEL_ID", "C1"))
        self.enterContext(mock.patch.object(self.bot.Turn, "reader"))

    def test_long_thread_reads_only_new_replies_after_success(self):
        self.enable_memory()
        posts = [message(f"{i}.1") for i in range(100, 601)]
        pages = []

        def history(*, limit, latest, oldest="0", **kwargs):
            matching = [m for m in posts if float(oldest) < float(m["ts"]) < float(latest)]
            result = [{"messages": matching[i:i+limit]} for i in range(0, len(matching), limit)]
            pages.append(len(result))
            return result

        self.client.conversations_replies.side_effect = history
        self.request(ts="601.1")
        posts.append(message("602.1", files=["recent.md"]))
        posts.append(message("602.2", text="続き"))
        with mock.patch.object(memory, "excluded", wraps=memory.excluded) as excluded:
            self.request(ts="603.1")
            self.assertIn(mock.call("C1", "602.1"), excluded.call_args_list)
            self.assertNotIn(mock.call("C1", "602.2"), excluded.call_args_list)
        self.assertEqual(pages, [3, 1])
        self.assertIn("recent.md", self.runs()[-1]["prompt"])

    def test_failed_submission_reuses_downloads_after_the_last_success(self):
        self.request()
        replies = self.client.conversations_replies
        replies.return_value = [{"messages": [message("201.1", files=["retry.md"])]}]
        with mock.patch.object(self.bot.slack_delivery, "post_reply", side_effect=TimeoutError):
            self.request(ts="202.1")
        self.request(ts="203.1")
        self.assertEqual(replies.call_args.kwargs["oldest"], "200.1")
        self.assertIn("retry.md", self.runs()[-1]["prompt"])

    def test_overlapping_requests_do_not_skip_a_download_in_progress(self):
        self.request()
        upload = message("201.1", files=["overlap.md"])
        attachments.download({"channel": "C1", **upload})
        replies = self.client.conversations_replies
        replies.return_value = [{"messages": [upload]}]
        with self.bot.threadstate.turn("C1:100.1", "201.1", user="U1"):
            self.request(ts="202.1")
        self.assertNotIn("oldest", replies.call_args.kwargs)
        self.assertIn("overlap.md", self.runs()[-1]["prompt"])

    def test_missing_file_changed_scope_and_delayed_events_require_a_full_scan(self):
        self.request()
        replies = self.client.conversations_replies
        self.request(ts="199.1")
        self.assertNotIn("oldest", replies.call_args.kwargs)
        config.ALLOWED_USER_IDS.add("U2")
        self.request(ts="201.1")
        self.assertNotIn("oldest", replies.call_args.kwargs)
        replies.return_value = [{"messages": [message("202.1", files=["missing.md"])]}]
        self.request(ts="203.1")
        self.assertEqual(replies.call_args.kwargs["oldest"], "201.1")
        path = attachments.saved_path("C1", "202.1", file("missing.md"))
        path.unlink()
        self.request(ts="204.1")
        self.assertNotIn("oldest", replies.call_args.kwargs)
        self.assertTrue(path.exists())
        self.assertIn("missing.md", self.runs()[-1]["prompt"])

    def test_permission_change_resets_cli_handoff_and_earlier_attachments(self):
        self.request("旧設定の依頼")
        self.assertIn("draft.md", self.runs()[0]["prompt"])
        self.client.conversations_replies.reset_mock()
        self.profile = replace(self.profile, settings='{"permissions":{"deny":["Bash"]}}')
        with mock.patch.object(self.bot, "run_claude", wraps=self.fake_claude) as claude:
            self.request("新しい依頼", ts="201.1")
            self.assertIsNone(self.runs()[-1]["session"])
            self.assertNotIn("旧設定の依頼", self.runs()[-1]["prompt"])
            self.assertFalse(claude.call_args.args[3].attachments)
        self.client.conversations_replies.assert_not_called()

        self.profile = replace(self.profile, settings="{}")
        with mock.patch.object(self.bot, "run_codex", wraps=self.fake_claude) as codex:
            self.request("別のモデルへ", ts="202.1", model="astra")
            self.assertNotIn("新しい依頼", self.runs()[-1]["prompt"])
            self.assertFalse(codex.call_args.args[3].attachments)
        self.client.conversations_replies.assert_not_called()

    def test_file_only_request_reports_each_failure_without_leaking_urls_or_errors(self):
        event = {"channel": "C1", "ts": "100.1", "user": "U1", "files": [
            {**file("large.pdf"), "size": 21 * 1024**2},
            file("external.pdf", url="https://example.org/private"),
            {"id": "F3", "name": "no-url.pdf"},
            file("network.pdf"),
            file("login.pdf"),
        ]}
        login = fake_urlopen().return_value
        login.__enter__.return_value.headers.get_content_type.return_value = "text/html"
        with mock.patch("urllib.request.urlopen", side_effect=[TimeoutError("internal detail"), login]) as urlopen:
            self.bot.handle_request(self.client, event, "", "opus")
        self.assertEqual(urlopen.call_count, 2)
        prompt = self.runs()[0]["prompt"]
        for name, reason in (("large.pdf", "20 MiB"), ("external.pdf", "保管先以外"),
                             ("no-url.pdf", "URL"), ("network.pdf", "取得に失敗"), ("login.pdf", "HTML")):
            self.assertTrue(any(name in line and reason in line for line in prompt.splitlines()), prompt)
        self.assertNotIn("https://", prompt)
        self.assertNotIn("internal detail", prompt)

    def test_restart_recovers_only_the_original_requests_outbox(self):
        def stop_after_writing(prompt, session, model, profile, on_event, env):
            profile.edit_dir.mkdir(parents=True)
            (profile.edit_dir / "result.csv").write_text("1")
            init_and_die(on_event)

        with mock.patch.object(self.bot, "run_claude", side_effect=stop_after_writing):
            self.killed_in(self.request)
        self.client.files_upload_v2.return_value = {"ok": True}
        self.start_bot()
        self.request(ts="300.1")
        self.client.files_upload_v2.assert_called_once()
        self.assertEqual(self.client.files_upload_v2.call_args.kwargs["filename"], "result.csv")

    def test_restart_holds_draft_after_a_setting_was_removed(self):
        store = memory_store.Store(self.folder / "memory")
        self.enterContext(mock.patch.multiple(memory, _team="T1", _store=store))
        self.addCleanup(memory._hidden.cache_clear)
        self.enterContext(mock.patch.object(config, "ADMIN_CHANNEL_ID", "C1"))
        self.enterContext(mock.patch.object(profiles, "from_info", return_value=self.profile))
        self.client.conversations_info.return_value = {"channel": {"id": "C1", "is_member": True, "is_ext_shared": False}}
        self.client.conversations_members.return_value = {"members": ["U1"]}
        item = store.save("T1", "U1", "personal", "前の呼び名", use="style")

        def interrupted(prompt, session, model, profile, on_event, env):
            self.assertIn(item["text"], profile.turn_hint)
            profile.edit_dir.mkdir(parents=True)
            (profile.edit_dir / "draft.txt").write_text(item["text"])
            init_and_die(on_event)

        with mock.patch.object(self.bot, "run_claude", interrupted):
            self.killed_in(self.request)
        saved = threadstate.get(self.KEY)["turns"]["200.1"]["memory"]
        self.assertEqual(saved["personal"], [[item["id"], item["version"]]])
        self.assertNotIn(item["text"], str(saved))
        store.delete("T1", "U1", item["id"], item["version"])
        self.start_bot()
        self.client.files_upload_v2.assert_not_called()
        draft = workspace.outbox_dir(self.profile.work_dir, "reply-C1-200.1") / workspace.HELD / "draft.txt"
        self.assertEqual(draft.read_text(), item["text"])
        self.assertEqual(len(self.runs()), 1)

    def test_a_turn_stopped_by_a_restart_still_has_them(self):
        # 保存済みの履歴は再起動時にメモリーが有効になっても取り直さない。
        self.during_claude = init_and_die
        self.killed_in(self.request)
        self.enable_memory()
        self.during_claude = init
        self.start_bot()
        self.client.conversations_replies.assert_not_called()
        prompt = self.runs()[1]["prompt"]
        self.assertEqual(prompt.count("F_draft.md_draft.md"), 1)
        self.assertEqual(prompt.count("- 図の見直し\n"), 1)

    def test_restart_reloads_history_deferred_until_the_memory_check(self):
        self.enable_memory()
        messages = self.client.conversations_replies.return_value[0]["messages"]
        messages.extend([message("102.1", text="個人の設定"), message("103.1", user="U9", text="対象外")])
        self.during_claude = init_and_die
        self.killed_in(lambda: self.request("これでお願いします"))
        messages.append(message("201.1", text="後から来た投稿", files=["later.md"]))
        self.during_claude = init
        self.start_bot()
        first, resumed = self.runs()
        for prompt in (first["prompt"], resumed["prompt"]):
            self.assertEqual(prompt.count("図の見直し"), 1)
            self.assertEqual(prompt.count("F_draft.md_draft.md"), 1)
            self.assertNotIn("個人の設定", prompt)
            self.assertNotIn("対象外", prompt)
            self.assertNotIn("later.md", prompt)
        self.assertEqual(self.client.conversations_replies.call_args.kwargs["latest"], "200.1")
        urllib.request.urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
