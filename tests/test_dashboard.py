"""週次の期間、公開する情報、送信先と多重配送の防止を確認する。"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from support import AssistantTestCase

from research_agent.application.dashboard import compare
from research_agent.infrastructure.entrypoints import operations, schedule
from research_agent.infrastructure.slack import dashboard
from research_agent.infrastructure.storage import profiles, traces
from research_agent.infrastructure.storage.jobs import Jobs


class UsageTest(unittest.TestCase):
    def test_interventions_and_successful_report_times_exclude_automatic_and_legacy_data(self):
        end = datetime(2026, 12, 21)
        base = {"finished_at": (end - timedelta(days=1)).astimezone().isoformat(), "outcome": "success"}
        rows = [{**base, "interaction": k} for k in ("approved", "rejected", "answer", "correction", "other", "unclassified", "initial")]
        rows += [{**base, "interaction": "correction", flag: True} for flag in ("resumed", "background")]
        rows += [{**base, "report": True, "duration_ms": 5000}, {**base, "outcome": "failed", "report": True, "duration_ms": 12000},
                 {**base, "outcome": "skipped", "interaction": "answer"}, {**base, "interaction": "private"},
                 {**base, "finished_at": (end - timedelta(days=8)).astimezone().isoformat()}]
        week, previous = compare(end.date(), rows)
        self.assertEqual(previous.intervention_summary, "未計測")
        self.assertEqual(week.report_ms, [5000])
        self.assertEqual(week.intervention_summary, "承認 1 件　却下 1 件　追加投稿 4 件")
        page = json.dumps(dashboard.view(week, previous, {}), ensure_ascii=False)
        self.assertIn(week.intervention_summary, page)
        self.assertIn(week.report_time, page)
        self.assertNotIn("private", page)
        self.assertEqual(operations._week(week, {})["自動報告の処理時間中央値"], week.report_time)

    def test_report_receipts_count_experiments_not_turns_or_files(self):
        end = datetime(2026, 12, 21)
        base = {"status": "completed", "finished": (end - timedelta(days=1)).timestamp(), "notified": True}
        receipt = {"png": True, "mentioned": True, "verified": True}
        rows = [
            {**base, "receipt": receipt},
            {**base, "receipt": dict.fromkeys(receipt, False), "status": "failed", "exit_code": 1},
            {**base, "receipt": {**receipt, "verified": "private"}},
            {**base, "receipt": receipt, "notified": False, "delivery": "partial"},
            {**base, "receipt": receipt, "status": "stopped"},
            {**base, "finished": (end - timedelta(days=8)).timestamp()},
        ]
        week, previous = compare(end.date(), [], iter(rows))
        self.assertEqual(week.report_summary, {"計測した報告": "2 / 4 件", "PNG添付": "1 件", "メンション": "1 件",
                                               "内容を確認できなかった報告": "1 件", "配信未確認": "1 件",
                                               "完了時のメンション": "1 / 1 件", "失敗・中断時のメンション": "0 / 1 件"})
        self.assertEqual(previous.report_summary["計測した報告"], "未計測")
        self.assertEqual(operations._week(week, {})["自動報告の配信"], week.report_summary)
        page = json.dumps(dashboard.view(week, previous, {}), ensure_ascii=False)
        self.assertIn("計測した報告　2 / 4 件（前週 未計測）", page)
        self.assertIn("PNG添付　1 件（前週 —）", page)
        self.assertNotIn("<html", page)
        self.assertNotIn("private", page)

    def test_no_image_is_distinct_from_no_measurement(self):
        now = datetime(2026, 12, 21)
        item = {"status": "completed", "finished": now.timestamp(), "notified": True,
                "receipt": {"verified": True, "mentioned": False, "png": False}}
        week, previous = compare((now + timedelta(days=1)).date(), [], [item])
        self.assertEqual(week.report_summary["PNG添付"], "0 件")
        self.assertEqual(previous.report_summary["計測した報告"], "対象なし")

    def test_missing_labels_are_not_zero_corrections(self):
        end = datetime(2026, 12, 21)
        row = {"finished_at": (end - timedelta(days=1)).astimezone().isoformat(), "outcome": "success"}
        week, _ = compare(end.date(), [{**row, "interaction": k} for k in ("approved", "unclassified", "unclassified")])
        self.assertIn("追加投稿 2 件", week.intervention_summary)
        self.assertIn("承認 1", week.intervention_summary)
        self.assertNotIn("修正依頼", week.intervention_summary)
        self.assertNotIn("未分類", week.intervention_summary)

    def test_legacy_approval_is_counted_once_without_inferring_other_interactions(self):
        base = {"finished_at": datetime(2026, 12, 20).astimezone().isoformat(), "outcome": "success", "approval": "approved"}
        rows = [base, {**base, "approval": "rejected"}, {**base, "interaction": "approved"},
                {**base, "report": True}, {**base, "resumed": True}, {**base, "outcome": "skipped"}, {**base, "approval": "answer"}]
        week, _ = compare(datetime(2026, 12, 21).date(), rows)
        self.assertEqual(week.interactions, {"approved": 2, "rejected": 1})

    def test_local_weeks_and_model_totals(self):
        end = datetime(2026, 12, 21)
        records = [{"finished_at": (end - timedelta(days=days)).astimezone().isoformat(),
                    "outcome": "success", "duration_ms": days * 1000, "report": days == 1}
                   for days in [0, 1, 7, 14, 15]]
        records[1]["runs"] = [{"model": "opus", "tools": {"Bash": 2, "sensitive": 4}, "tokens": {"input": 1, "output": 2, "cache": 3}},
                              {"model": "sensitive", "tools": {}, "tokens": None}]
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(traces, "TRACE_FILE", Path(folder) / "usage"):
            for row in records:
                traces.append({"schema": 1, "private": "sensitive", **row})
            with traces.TRACE_FILE.open("ab") as file:
                file.write(b'{"broken":')
            week, previous = compare(end.date(), traces.records())
        self.assertEqual(week.days.total(), 2)
        self.assertEqual(week.reports, 1)
        self.assertEqual(week.response_time, "4.0 秒")
        self.assertEqual(previous.days.total(), 1)
        self.assertEqual(week.measured_runs, 1)
        self.assertEqual(week.tokens.total(), 6)
        self.assertEqual(week.tools.total(), 6)
        self.assertEqual(week.models.total(), 2)
        text = dashboard.summary(week, previous, {})
        page = json.dumps(dashboard.view(week, previous, {}), ensure_ascii=False)
        self.assertNotIn("sensitive", text + page)
        self.assertIn("前週比 +1 件", text)
        self.assertIn("Bash", page)
        chart = dashboard.blocks(week, previous)[0]["chart"]
        for series, total in zip(chart["series"], [2, 1], strict=True):
            self.assertEqual([d["label"] for d in series["data"]], chart["axis_config"]["categories"])
            self.assertEqual(sum(d["value"] for d in series["data"]), total)


class DeliveryTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.store = Jobs(self.folder / "jobs.sqlite3")
        self.store.initialize()
        self.writer = self.enterContext(mock.patch.object(operations.runner, "write_without_tools", return_value="週の振り返り"))
        self.slot = datetime(2026, 12, 21, 8)
        profiles.CHANNELS_FILE.write_text('[arbitrary]\nprofile="research"\noperations=true\n[other]\nprofile="research"\n')
        self.client.users_conversations.return_value = {"channels": [{"id": "C1", "name": "arbitrary"}, {"id": "C2", "name": "other"}]}

    def test_only_enabled_channel_once_and_no_baseline_counts(self):
        self.client.conversations_info.return_value = {"channel": {"name": "arbitrary", "is_member": True}}
        self.store.seed("nightly_review", self.slot - timedelta(days=6))
        self.store.claim("example", "2026-12-14T00:00")
        self.store.finish("example", "2026-12-14T00:00", "private")
        self.assertEqual(self.store.outcomes((self.slot - timedelta(days=7)).date(), self.slot.date()), {"failed": 1})
        with mock.patch.object(schedule, "store", self.store):
            jobs = [job for job in schedule.initialize(self.client, self.slot - timedelta(minutes=1)) if job.id == "usage_dashboard"]
            for _ in range(2):
                schedule.tick(self.client, jobs, self.slot, lambda action: action())
        self.client.files_upload_v2.assert_not_called()
        args = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(args["channel"], "C1")
        self.assertIn("定期実行 1 件・失敗 1 件", self.client.chat_postMessage.call_args.kwargs["text"])
        self.assertEqual(self.posts(), ["週の振り返り"])
        self.assertEqual(args["blocks"][-1]["elements"][0]["action_id"], dashboard.WEEK)
        self.assertEqual(args["blocks"][-1]["elements"][1]["action_id"], dashboard.LATEST)
        self.writer.assert_called_once()
        self.assertNotIn("private", self.writer.call_args.args[0])
        self.assertNotIn("private", json.dumps(args))

    def test_a_crash_after_the_weekly_post_never_repeats_the_delivery(self):
        self.client.conversations_info.return_value = {"channel": {"name": "arbitrary", "is_member": True}}
        self.enterContext(mock.patch.object(operations.replies, "reply", side_effect=SystemExit))
        with mock.patch.object(schedule, "store", self.store):
            jobs = schedule.initialize(self.client, self.slot - timedelta(minutes=1))
            with self.assertRaises(SystemExit):
                schedule.tick(self.client, jobs, self.slot, lambda action: action())
            jobs = schedule.initialize(self.client, self.slot)
            schedule.tick(self.client, jobs, self.slot, lambda action: action())
        self.assertEqual(self.client.chat_postMessage.call_count, 1)
        self.client.files_upload_v2.assert_not_called()
        self.assertEqual(self.store.last_result("usage_dashboard"), ("2026-12-21T08:00", "unknown"))
        self.assertEqual(self.store.outcomes(self.slot.date(), (self.slot + timedelta(days=1)).date()), {"unknown": 1})

    def test_default_schedule_survives_restarts_at_both_deadlines(self):
        self.client.conversations_info.return_value = {"channel": {"name": "arbitrary", "is_member": True}}
        self.enterContext(mock.patch.object(schedule.nightly, "targets", return_value={"nightly_review:test": None}))
        midnight = self.slot.replace(hour=0)
        self.store.seed("nightly_review", midnight - timedelta(days=1))
        with (mock.patch.object(schedule, "store", self.store),
              mock.patch.object(schedule.nightly, "run_once", return_value=0) as review):
            for due in (midnight, self.slot):
                for offset in (-1, 0, 1):
                    now = due + timedelta(seconds=offset)
                    jobs = schedule.initialize(self.client, now)
                    schedule.tick(self.client, jobs, now, lambda action: action())
                    self.assertEqual(review.call_count, int(now >= midnight))
                    self.assertEqual(self.client.chat_postMessage.call_count, int(now >= self.slot))
        review.assert_called_once_with(self.client, "2026-12-21", "nightly_review:test")
        self.assertIn("2026/12/14", self.client.chat_postMessage.call_args.kwargs["text"])

    def test_partial_delivery_and_lost_receipt_have_distinct_results(self):
        self.client.conversations_info.return_value = {"channel": {"name": "arbitrary", "is_member": True}}
        for failure, expected in ((ValueError(), "partial"), (TimeoutError(), "unknown")):
            with mock.patch.object(operations.replies, "reply", side_effect=failure):
                self.assertEqual(operations.publish(self.client, self.store, self.slot), expected)

    def test_dashboard_opens_for_authorized_users_only_and_rechecks_the_channel(self):
        body = {"channel": {"id": "C1"}, "trigger_id": "t", "user": {"id": "U1"},
                "actions": [{"action_id": dashboard.WEEK, "value": "2025-01-13"}]}
        ack = mock.Mock()
        self.client.views_open.return_value = {"view": {"id": "V1"}}
        self.client.conversations_info.return_value = {"channel": {"name": "arbitrary", "is_member": True}}
        with mock.patch.object(operations.channels, "ALLOWED_USER_IDS", {"U1"}):
            self.assistant.on_dashboard_button(ack, {**body, "user": {"id": "denied"}}, self.client)
            ack.assert_called_once()
            self.client.views_open.assert_not_called()
            self.assistant.on_dashboard_button(ack, body, self.client)
            self.assertIn("2025/01/06", str(self.client.views_update.call_args))
            body["actions"] = [{"action_id": dashboard.LATEST}]
            self.assistant.on_dashboard_button(ack, body, self.client)
            self.assertIn("途中集計", str(self.client.views_update.call_args))
            self.client.conversations_info.return_value = {"channel": {"name": "other", "is_member": True}}
            self.assistant.on_dashboard_button(ack, body, self.client)
            self.assertNotIn("途中集計", str(self.client.views_update.call_args))
            self.assertIn("運用チャンネル", str(self.client.views_update.call_args))
        self.writer.assert_not_called()
        self.client.chat_postMessage.assert_not_called()

    def test_no_destination_is_not_a_delivery(self):
        with mock.patch.object(operations, "destinations", return_value=set()), mock.patch.object(schedule, "store", self.store):
            jobs = [job for job in schedule.builtins(self.client) if job.id == "usage_dashboard"]
            schedule.tick(self.client, jobs, self.slot, lambda fn: fn())
        self.assertEqual(self.store.last_result("usage_dashboard")[1], "no_target")
        self.client.chat_postMessage.assert_not_called()

    def test_renamed_channel_and_opt_out(self):
        self.client.conversations_info.return_value = {"channel": {"name": "other", "is_member": True}}
        operations.publish(self.client, self.store, self.slot)
        profiles.CHANNELS_FILE.write_text('[arbitrary]\nprofile="research"\n')
        operations.publish(self.client, self.store, self.slot)
        self.client.users_conversations.assert_called_once()
        self.client.files_upload_v2.assert_not_called()
