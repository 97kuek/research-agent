"""合成原稿と一時フォルダで報告書の表示と Slack への受け渡しを確かめる。"""

import base64
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

with (mock.patch.dict(os.environ, SLACK_BOT_TOKEN="test", SLACK_APP_TOKEN="test", ALLOWED_USER_IDS="test"),
      mock.patch("dotenv.load_dotenv"), mock.patch("dotenv.dotenv_values", return_value={})):
    from src import reports, workspace


REPORT = {"title": "比較", "summary": "差は2ポイント", "body": "## 評価\n条件をそろえた。"}
URL = "https://example.slack.com/files/U1/F1/report.html"
FILE = {"id": "F1", "permalink": URL}


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.outbox = workspace.outbox_dir(self.root, "100.1")
        self.client = mock.Mock(spec=["files_upload_v2", "files_info"])
        self.client.files_upload_v2.return_value = {"ok": True, "files": [FILE]}

    def attach(self, report=REPORT):
        return workspace.attach_report(self.client, "C1", "100.1", self.outbox, report)

    def test_only_body_preserves_heading_markup_and_links(self):
        body = ("## **条件** と [出典](https://example.org/)\n\n"
                "|方法|精度|\n|---|---|\n|A|80%|\n\n<script>alert(1)</script>\n[別紙](local.txt)")
        html = reports.render(dict(REPORT, title="<b>比較</b>", body=body, next_step="<確認>")).decode()
        nav, article = html.split("</nav>")
        self.assertIn("条件 と 出典", nav)
        self.assertNotIn("**", nav)
        self.assertNotIn("https://example.org/", nav)
        self.assertIn('<a href="https://example.org/">出典</a>', article)
        self.assertIn("<table>", article)
        self.assertIn("&lt;b&gt;比較&lt;/b&gt;", html)
        self.assertIn("&lt;確認&gt;", html)
        self.assertNotIn("<script", html)
        self.assertNotIn('href="local.txt"', html)

    def test_repeated_image_links_back_to_first_copy(self):
        html = reports.render(dict(REPORT, body="![本文](figure.png)", appendix="![再掲](figure.png)"),
                              {"figure.png": b"pixels"}).decode()
        article, appendix = html.split("<details")
        self.assertEqual(html.count("data:image/png;base64,"), 1)
        link = re.search(r'href="#([^"]+)"', appendix.split("</details>")[0])
        self.assertIsNotNone(link)
        self.assertIn(f'id="{link[1]}"', article)

    def test_embeds_only_referenced_outbox_png_and_shares_to_original_thread(self):
        self.outbox.mkdir(parents=True)
        for i in range(4):
            Image.new("RGB", (2, 2)).save(self.outbox / f"{i}.png")
        target = self.outbox / "図.png"
        Image.new("RGB", (2, 2), "blue").save(target)
        outside = self.outbox.parent / "other.png"
        Image.new("RGB", (2, 2), "red").save(outside)
        (self.outbox / "link.png").symlink_to(outside)
        body = "![図](図.png) ![外](../other.png) ![リンク](link.png) ![外部](https://example.org/x.png)"
        self.assertIn(URL, self.attach(dict(REPORT, body=body)))
        self.client.files_info.assert_not_called()
        self.client.files_upload_v2.assert_called_once()
        args = self.client.files_upload_v2.call_args.kwargs
        self.assertEqual((args["channel"], args["thread_ts"]), ("C1", "100.1"))
        self.assertEqual(args["file"], (self.outbox / "sent" / args["filename"]).read_bytes())
        self.assertEqual(args["file"].count(b"<img "), 1)
        self.assertIn(base64.b64encode(target.read_bytes()), args["file"])

    def test_unconfirmed_upload_is_held_without_retry_or_link(self):
        for response in ({"ok": False, "files": [FILE]}, {"ok": True, "files": []},
                         {"ok": True, "files": [{"permalink": URL}]}, {"ok": True, "files": [FILE, FILE]}):
            with self.subTest(response=response):
                self.client.reset_mock()
                self.client.files_upload_v2.return_value = response
                self.assertNotIn(URL, self.attach())
                self.client.files_info.assert_not_called()
                self.client.files_upload_v2.assert_called_once()
                name = self.client.files_upload_v2.call_args.kwargs["filename"]
                self.assertTrue((self.outbox / "held" / name).is_file())
                self.assertEqual(workspace.unsent(self.outbox), [])

    def test_lookup_requires_success_same_id_and_slack_permalink(self):
        self.client.files_upload_v2.return_value = {"ok": True, "files": [{"id": "F1"}]}
        for ok, file, valid in ((True, FILE, True), (False, FILE, False), (True, dict(FILE, id="F2"), False),
                                (True, dict(FILE, permalink="https://example.org/report"), False),
                                (True, {"id": "F1", "permalink_public": URL}, False)):
            with self.subTest(ok=ok, file=file):
                self.client.reset_mock()
                self.client.files_info.return_value = {"ok": ok, "file": file}
                notice = self.attach()
                if valid:
                    self.assertIn(URL, notice)
                else:
                    self.assertNotIn("https://", notice)
                self.client.files_info.assert_called_once_with(file="F1")
                self.client.files_upload_v2.assert_called_once()
                name = self.client.files_upload_v2.call_args.kwargs["filename"]
                self.assertTrue((self.outbox / "sent" / name).is_file())
