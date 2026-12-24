"""架空の研究で、図の出典と共有先を確かめる。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from slack_sdk.errors import SlackApiError

from research_agent.infrastructure.cli import runner
from research_agent.infrastructure.entrypoints import operations
from research_agent.infrastructure.slack import canvas, overview, replies
from research_agent.infrastructure.storage import experiments, ledger, overview as records


class ResearchCanvasTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(experiments, "STATE_FILE", self.work / "state.json"))
        self.enterContext(patch.object(canvas, "DIRECTORY", self.work / "canvases"))
        self.key = "C1:100.1:200.1"
        self.folder = self.work / "outbox/100.1/.experiments/C1/200.1"
        self.folder.mkdir(parents=True)
        (self.folder / "result.json").write_text('{"exit_code": 0}')
        self.path = self.work / "EXPERIMENTS.md"
        ledger.append(self.path, self.key, "## 比較A\n- 結果：MAE=2")
        (self.work / "RESEARCH.md").write_text("## 仮説の検証状況\n### 誤差\n仮説A｜支持｜" + self.key)
        self.client = Mock()
        self.client.auth_test.return_value.headers = {"x-oauth-scopes": "files:read,canvases:write"}
        self.client.canvases_create.return_value = {"canvas_id": "F2"}
        self.client.files_info.side_effect = lambda file: {"file": {
            "id": file, "groups": ["C1"], "permalink": f"https://lab.slack.com/files/U1/{file}"}}

    def upload(self, names=("result.png",)):
        experiments._save({self.key: {"status": "completed", "mentioned": False}})
        request = Mock()
        request.profile.work_dir = self.work
        checked = runner.check_report(self.folder, "MAE=2", self.key, request)
        self.assertEqual(checked, "MAE=2")
        experiments.stage_report(self.key, checked, "", verified=True, basis=request.report_basis)
        box = self.work / "upload"
        box.mkdir()
        for name in names:
            (box / name).write_bytes(b"test")
        self.client.files_upload_v2.return_value = {"file": {"id": "F1"}}
        replies.upload_outbox(self.client, "C1", "100.1", box, report_key=self.key)
        self.assertTrue(experiments.mark_notified(self.key))

    def snapshot(self):
        return records.snapshot(self.work, "C1", experiments.load())

    def publish(self):
        return canvas.publish(self.client, "C1", "key", self.snapshot(), self.snapshot)

    def test_next_decision_survives_long_reports_and_corrections(self):
        note = self.work / "RESEARCH.md"
        note.write_text("## 研究テーマ\n検索速度\n## 仮説の検証状況\n### 高速化できるか\n"
                        + "".join(f"条件{i}｜未検証｜—\n" for i in range(120))
                        + f"## 次の判断\n[比較A](EXPERIMENTS.md#{self.key}) を追試するか")
        for corrected in (False, True):
            if corrected:
                self.path.write_text(self.path.read_text().replace("MAE=2", "MAE=2\n<!-- correction -->"))
            data = self.snapshot()
            blocks = overview.view(data)["blocks"]
            self.assertEqual(len(blocks), 100)
            for text in ("\n".join(b["text"]["text"] for b in blocks), canvas._markdown(self.client, "C1", data)):
                self.assertEqual(text.count("次の判断"), 1)
                self.assertLess(text.index("次の判断"), text.index("RQ1"))
                self.assertEqual("追試するか" in text, not corrected)
                self.assertEqual("次の判断（要確認）" in text, corrected)
            self.assertNotIn("追試するか", overview.summary(data))

    def test_reuse_verified_file_and_drop_on_change(self):
        self.upload()
        blocks = overview.view(self.snapshot())["blocks"]
        image, = [b for b in blocks if b["type"] == "image"]
        self.assertEqual(image["slack_file"], {"id": "F1"})
        self.assertIn("比較A", image["alt_text"])
        self.assertNotIn("result.png", str(experiments.load()))
        self.path.write_text(self.path.read_text().replace("MAE=2", "MAE=3"))
        self.assertNotIn("slack_file", str(overview.view(self.snapshot())))

    def test_multiple_pngs_do_not_select_a_figure_by_order(self):
        self.upload(("z.png", "a.PNG"))
        self.assertTrue(experiments.load()[self.key]["receipt"]["png"])
        self.assertNotIn("figure", experiments.load()[self.key])

    def test_deleted_image_keeps_text(self):
        self.upload()
        body = {"trigger_id": "t", "channel": {"id": "C1"}, "user": {"id": "U1"},
                "actions": [{"action_id": overview.LATEST, "value": "key"}]}
        self.client.views_open.return_value = {"view": {"id": "V1"}}
        self.client.views_update.side_effect = [SlackApiError("invalid", {"error": "invalid_blocks"}), None]
        with patch.object(operations.channels, "authorized", return_value=True), patch.object(operations, "research_snapshot", return_value=self.snapshot()):
            operations.open_dashboard(self.client, Mock(), body)
        fallback = self.client.views_update.call_args.kwargs["view"]
        self.assertIn("MAE=2", str(fallback))
        self.assertNotIn("slack_file", str(fallback))

    def test_details_reuse_older_figures_until_corrected(self):
        self.upload()
        (self.work / "RESEARCH.md").write_text("## 今の問い\n誤差")
        for i in range(14):
            ledger.record(self.work, "C1", f"run{i}", "MAE=1")
        data = self.snapshot()
        self.assertNotIn(self.key, [r["id"] for r in data["rows"]])
        self.assertIn("slack_file", str(overview.view(data, details=True)))
        self.path.write_text(self.path.read_text().replace("MAE=2", "MAE=2\n<!-- correction -->"))
        self.assertNotIn("slack_file", str(overview.view(self.snapshot(), details=True)))

    def test_failed_experiment_only_links_to_its_original_thread(self):
        (self.folder / "result.json").write_text('{"exit_code":1}')
        url = "https://lab.slack.com/archives/C1/p1001"
        self.path.write_text(self.path.read_text().replace("- 結果", f"- スレッド：{url}\n- 結果"))
        self.assertIn(url, str(overview.view(self.snapshot(), details=True)))
        self.path.write_text(self.path.read_text().replace("C1/p1001", "C2/p1001"))
        self.assertNotIn("再開方法", str(overview.view(self.snapshot(), details=True)))

    def test_changes_use_titles_only_in_the_private_view(self):
        state = self.work / "state"
        _, save = records.differences(state, "view", self.snapshot())
        save()
        self.path.write_text(self.path.read_text().replace("MAE=2", "MAE=3"))
        current = self.snapshot()
        changed, _ = records.differences(state, "view", current)
        self.assertIn("更新した実験　比較A", [b["text"]["text"] for b in overview.view(current, changed=changed)["blocks"]])
        self.assertNotIn("比較A", overview.summary(current, changed))
        self.assertNotIn("更新した実験", canvas._markdown(self.client, "C1", current))

    def test_unavailable_png_leaves_comparison_in_canvas(self):
        self.upload()
        self.client.files_info.side_effect = [PermissionError(), {"file": {
            "id": "F2", "channels": ["C1"], "permalink": "https://lab.slack.com/docs/F2"}}]
        self.assertIn("https://", self.publish())
        self.assertNotIn("![", str(self.client.canvases_edit.call_args))
        self.assertIn("MAE=2", str(self.client.canvases_edit.call_args))

    def test_reuse_link_and_render_same_figure_without_mentions(self):
        self.upload()
        first = self.publish()
        self.assertIn("https://lab.slack.com/files/U1/F2", first)
        self.assertIn("![実測図](https://lab.slack.com/files/U1/F1)", str(self.client.canvases_edit.call_args))
        self.path.write_text(self.path.read_text().replace("比較A", "<!channel> ![x](https://example.org/image)"))
        self.assertEqual(first, self.publish())
        self.client.canvases_create.assert_called_once_with(title="研究の現在地", channel_id="C1")
        change, = self.client.canvases_edit.call_args.kwargs["changes"]
        for stale in ("F1", "<!channel>", "![x]"):
            self.assertNotIn(stale, str(change))

    def test_unconfirmed_creation_is_not_retried_or_edited(self):
        self.client.canvases_create.side_effect = TimeoutError
        for _ in range(2):
            self.assertNotIn("https://", self.publish())
        self.client.canvases_create.assert_called_once()
        self.client.canvases_edit.assert_not_called()

    def test_changed_scope_or_shared_canvas_is_not_updated(self):
        self.client.files_info.side_effect = None
        info = {"id": "F2", "groups": ["C1", "C2"], "permalink": "https://lab.slack.com/files/U1/F2"}
        self.client.files_info.return_value = {"file": info}
        self.assertNotIn("https://", self.publish())
        info["groups"] = ["C1"]
        canvas.publish(self.client, "C1", "key", self.snapshot(), Mock(side_effect=PermissionError))
        self.client.canvases_edit.assert_not_called()
