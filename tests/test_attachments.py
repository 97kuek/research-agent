"""添付の渡し方（Office の添付を PDF にすること、スレッドの前の投稿も渡すこと）を確かめる。

実行: uv run python -m unittest discover -s tests
"""

import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from test_restart import RestartTestCase, init, init_and_die
from src import attachments, config, memory


def fake_urlopen():
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.headers.get_content_type.return_value = "text/plain"
    response.read.return_value = b"data"
    return mock.Mock(return_value=response)


class ConvertTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def run_download(self, to_pdf):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.headers.get_content_type.return_value = "application/vnd.ms-powerpoint"
        response.read.return_value = b"deck"
        event = {"channel": "C1", "ts": "1.2", "files": [{"id": "F1", "name": "資料.pptx", "size": 4, "url_private": "https://files.slack.com/x", "mimetype": "application/pptx"}]}
        with mock.patch.object(attachments, "ATTACHMENTS_DIR", self.dir), mock.patch.object(attachments, "to_pdf", to_pdf), mock.patch("urllib.request.urlopen", return_value=response):
            return attachments.download(event)

    def test_original_is_kept_when_conversion_fails(self):
        saved = self.run_download(lambda path: None)
        self.assertEqual(saved[0][1], "application/pptx")
        self.assertEqual(saved[0][0].suffix, ".pptx")
        self.assertIn("原本のみ", attachments.describe(saved))
        self.assertIn("原本のみ", attachments.describe_earlier([("", saved)]))

    def test_spreadsheets_keep_values_and_formulas_even_with_an_old_preview(self):
        with (mock.patch.object(attachments, "ATTACHMENTS_DIR", self.dir),
              mock.patch.object(attachments, "to_pdf") as convert,
              mock.patch("urllib.request.urlopen", fake_urlopen())):
            for ext in (".xlsx", ".XLS", ".ods"):
                source = file("測定値" + ext)
                saved, = attachments.fetch("C1", "1.2", [source])
                path = attachments.saved_path("C1", "1.2", source)
                self.assertEqual(saved[0], path)
                path.with_suffix(".pdf").touch()
                self.assertEqual(attachments.saved_entry(path, saved[1]), saved)
                self.assertNotIn("変換に失敗", attachments.describe([saved]))
            convert.assert_not_called()

    def test_unreported_size_is_checked_during_download(self):
        notices = []
        urlopen = fake_urlopen()
        read = urlopen.return_value.__enter__.return_value.read
        read.return_value = mock.MagicMock()
        read.return_value.__len__.return_value = attachments.MAX_ATTACHMENT_BYTES + 1
        with (mock.patch.object(attachments, "ATTACHMENTS_DIR", self.dir),
              mock.patch("urllib.request.urlopen", urlopen)):
            files = [{"id": "F1", "name": "log.txt", "url_private": "https://files.slack.com/x"}]
            saved = attachments.fetch("C1", "101.1", files, notices)
        read.assert_called_once_with(attachments.MAX_ATTACHMENT_BYTES + 1)
        self.assertEqual(saved, [])
        self.assertIn("容量", notices[0])
        self.assertFalse((self.dir / "C1").exists())


def message(ts, user="U1", text="", files=(), **fields):
    return {"ts": ts, "user": user, "text": text, "files": [file(name) for name in files], **fields}


def file(name, url="https://files.slack.com/files-pri/T1-F1/download/x"):
    return {"id": f"F_{name}", "name": name, "size": 4, "url_private_download": url, "mimetype": "text/plain"}


class EarlierTest(unittest.TestCase):
    """スレッドの前の投稿（attachments.earlier）を確かめる。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.client = mock.MagicMock()
        self.urlopen = fake_urlopen()
        for target, attr, value in (
            (attachments, "ATTACHMENTS_DIR", self.dir),
            (attachments, "ALLOWED_USER_IDS", {"U1"}),
            (attachments, "to_pdf", lambda path: None),
            (urllib.request, "urlopen", self.urlopen),
        ):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def thread(self, *messages):
        """conversations_replies を回すと出てくるページ。"""
        self.client.conversations_replies.return_value = [{"messages": list(messages)}]

    def earlier(self):
        return attachments.earlier(self.client, "C1", "100.1", "200.1", False)

    def test_files_of_others_and_of_the_bot_are_not_passed(self):
        self.thread(
            message("101.1", user="U9", files=["other.md"]),
            message("102.1", user=None, bot_id="B1", files=["bot.html"]),
            message("103.1", user="U1", bot_id="B1", files=["app.html"]),
        )
        self.assertEqual(self.earlier(), [])
        self.urlopen.assert_not_called()

    def test_the_token_is_not_sent_outside_slack(self):
        outside = file("drive.md", url="https://docs.google.com/document/d/x")
        self.thread({**message("101.1"), "files": [outside]})
        self.assertEqual(self.earlier(), [])
        self.urlopen.assert_not_called()


class TurnTest(RestartTestCase):
    """依頼（bot.handle_request）のプロンプトに、スレッドの前の投稿が付くことを確かめる。"""

    def setUp(self):
        super().setUp()
        for target, attr, value in (
            (attachments, "ATTACHMENTS_DIR", self.folder / "attachments"),
            (attachments, "ALLOWED_USER_IDS", {"U1"}),
            (urllib.request, "urlopen", fake_urlopen()),
        ):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client.conversations_replies.return_value = [{"messages": [
            message("100.1", text="図の見直し"),
            message("101.1", files=["draft.md"]),
        ]}]

    def enable_memory(self):
        store = mock.Mock()
        store.own.return_value = store.shared.return_value = []
        store.excluded.return_value = {"102.1"}
        self.enterContext(mock.patch.multiple(memory, _store=store, _team="T1"))
        self.addCleanup(memory._hidden.cache_clear)
        self.enterContext(mock.patch.object(config, "ADMIN_CHANNEL_ID", "C1"))
        self.enterContext(mock.patch.object(self.bot.controls, "reader"))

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
        self.request(ts="603.1")
        self.assertEqual(pages, [3, 1])
        self.assertIn("recent.md", self.runs()[-1]["prompt"])

    def test_failed_submission_reuses_downloads_after_the_last_success(self):
        self.request()
        replies = self.client.conversations_replies
        replies.return_value = [{"messages": [message("201.1", files=["retry.md"])]}]
        with mock.patch.object(self.bot, "post_reply", side_effect=TimeoutError):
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
        self.bot.ALLOWED_USER_IDS.add("U2")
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
