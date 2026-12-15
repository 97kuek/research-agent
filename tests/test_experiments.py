"""長い実験の観測を、プロバイダー共通のスレッド通知まで確かめる。"""

import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

from support import AssistantTestCase, die
from test_plan import created, updated

from research_agent.application.ports import ModelResult
from research_agent.infrastructure.cli import runner as runner_module
from research_agent.infrastructure.cli.activity import ClaudeProgress
from research_agent.infrastructure.entrypoints import notifications
from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.settings.contracts import EXPERIMENT_DIR_ENV, EXPERIMENT_WRAPPER, LEDGER_FILE
from research_agent.infrastructure.storage import approvals, experiments, profiles, sessions, threadstate


class ExperimentTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.event = {"channel": "C1", "ts": "200.1", "thread_ts": "100.1", "user": "U1"}
        self.job_dir = self.profile.work_dir.resolve() / "outbox" / "100.1" / ".experiments" / "C1" / "200.1"
        self.reports = []
        self.report_error = None

    def notify(self):
        def on_finish(client, record, report):
            if self.report_error:
                raise self.report_error
            self.reports.append((record["channel"], record["thread_ts"], record["user"], report))
        notifications.notify_ready(self.client, on_finish)

    def ledger(self):
        return (self.profile.work_dir.resolve() / LEDGER_FILE).read_text()

    def reported(self):
        """実験の報告を頼んだ依頼の 1 行目（assistant は定型の通知を出さない）。"""
        return [report.splitlines()[0] for *_, report in self.reports]

    def test_both_clis_receive_the_same_instructions_and_notify_the_requester(self):
        self.profile = profiles.load("research", {"work_dir": str(self.profile.work_dir)})
        self.client.conversations_replies.return_value = {"messages": [{"ts": "100.1", "user": "U1", "text": "実験A"}]}
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.slack.com/archives/C1/p1001"}
        observed = []

        def runner(prompt, session, model, profile, on_event, env=None):
            observed.append((prompt, profile.prompt))
            self.assertEqual(env[EXPERIMENT_DIR_ENV], str(self.job_dir))
            self.job_dir.mkdir(parents=True, exist_ok=True)
            (self.job_dir / "watch.json").write_text(json.dumps({"name": "実験 A"}))
            return ModelResult("実験を始めたよ", f"{model}-session")

        with (
            mock.patch.object(runner_module, "run_claude", runner),
            mock.patch.object(runner_module, "run_codex", runner),
        ):
            self.dispatch.run_turn(self.client, self.event, "実験Aを回して", "sonnet")
            sessions.SESSIONS_FILE.unlink()
            self.dispatch.run_turn(self.client, self.event, "実験Aを回して", "sol")
            # 2 回目は登録済みの実験を案内する。実験の手順は共通で、段取りツールだけを実行先に合わせる。
            hint = "\n\n" + prompts.NEW_THREAD_HINT.format(names="「実験 A」")
            self.assertNotIn(hint, observed[0][0])
            self.assertEqual(observed[0][0], observed[1][0].replace(hint, ""))
            claude_plan, codex_plan = prompts.PLAN_TOOL["claude"], prompts.PLAN_TOOL["codex"]
            self.assertIn(codex_plan, observed[1][1])
            self.assertNotIn(claude_plan, observed[1][1])
            self.assertEqual(observed[0][1], observed[1][1].replace(codex_plan, claude_plan))
            self.notify()
            self.assertEqual(self.reports, [])
            (self.job_dir / "result.json").write_text('{"exit_code": 0}')
            self.notify()
            self.notify()
        self.client.chat_postMessage.assert_not_called()
        [(channel, thread_ts, user, report)] = self.reports
        self.assertEqual((channel, thread_ts, user), ("C1", "100.1", "U1"))
        self.assertIn("実験「実験 A」", report)

    def test_partial_result_and_slack_failure_are_retried(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text(json.dumps({"name": "<@U2>"}))
        result = self.job_dir / "result.json"
        result.write_text('{"exit_code":')
        experiments.watch(**self.event, folder=self.job_dir)
        self.notify()
        self.assertEqual(self.reports, [])
        result.write_text('[' * 1100 + '0' + ']' * 1100)
        self.notify()
        self.assertEqual(self.reports, [])
        result.write_text('{"exit_code": 7}')
        self.report_error = RuntimeError("could not start")
        self.notify()
        self.report_error = None
        self.notify()
        self.notify()
        self.assertEqual(len(self.reports), 1)
        text = self.reports[0][3]
        self.assertNotIn("<@U2>", text)
        self.assertIn("終了コード 7", text)
        # 報告を頼み直しても、台帳には 1 回だけ書く。リンクが取れなければ、そう書く
        ledger = self.ledger()
        self.assertEqual(ledger.count("\n## "), 1)
        self.assertIn("名前なし", ledger)
        self.assertIn("- スレッド：（リンクなし）", ledger)
        self.assertIn("終了コード 7\n- 結果：\n", ledger)

    def test_assistant_restart_saves_an_experiment_before_clearing_the_interrupted_request(self):
        def start_experiment_and_crash(on_event):
            self.job_dir.mkdir(parents=True)
            (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
            die()

        self.during_claude = start_experiment_and_crash
        self.killed_in(self.request)
        self.during_claude = lambda on_event: None
        take = threadstate.take_unfinished_turns

        def take_and_crash(*args):
            take(*args)
            die()

        with mock.patch.object(threadstate, "take_unfinished_turns", take_and_crash):
            self.killed_in(self.start_assistant)
        self.start_assistant()
        (self.job_dir / "result.json").write_text('{"exit_code": 0}')
        self.notify()
        self.assertEqual(self.reported(), ["【実験の終了】実験「実験 A」が終了コード 0 で終わった。結果のファイルとログを確かめる。Slack の報告文は、コードを見ていない報告役が、あなたの書く材料と図から書く。"])

    def test_failed_report_still_delivers_the_exit_code_once(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        (self.job_dir / "result.json").write_text('{"exit_code":7}')
        experiments.watch(**self.event, folder=self.job_dir)
        with mock.patch.object(runner_module, "run", return_value=ModelResult("モデルの実行失敗", failed=True)) as run:
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notifications._running["C1:100.1:200.1"].join(5)
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            run.assert_called_once()
        self.assertEqual(len(self.posts()), 1)
        self.assertIn("終了コード 7", self.posts()[0])
        self.assertIn("モデルの実行失敗", self.posts()[0])

    def test_finished_experiment_is_reported_by_the_thread_model_once(self):
        # 実験を始めたのは Codex。終わったら、終わったことだけを投稿し、その投稿を依頼として同じセッションにまとめさせる
        def start(prompt, session, model, profile, on_event, env=None):
            self.job_dir.mkdir(parents=True, exist_ok=True)
            (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
            return ModelResult("実験を始めました", "codex-session")

        reports = []

        def report(prompt, session, model, profile, on_event, env=None):
            reports.append((prompt, session, model))
            return ModelResult("結果・考察・次のアクション", session)

        with mock.patch.object(runner_module, "run_codex", start):
            sessions.select_model("C1:100.1", "astra")
            self.dispatch.run_turn(self.client, self.event, "実験Aを回して", "astra")
        (self.job_dir / "result.json").write_text('{"exit_code": 143}')
        with mock.patch.object(runner_module, "run_codex", report):
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            for thread in threading.enumerate():
                if thread.name.startswith("experiment-"):
                    thread.join(5)
        self.client.chat_postMessage.assert_not_called()
        [(prompt, session, model)] = reports
        self.assertEqual((session, model), ("codex-session", "sol"))
        self.assertIn("【実験の終了】実験「実験 A」が終了コード 143", prompt)
        self.assertIn("次のアクション", prompt)
        self.assertEqual(self.posts()[-1], "結果・考察・次のアクション")

    def test_posted_report_is_not_repeated_if_saving_the_receipt_fails(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
        (self.job_dir / "result.json").write_text('{"exit_code": 0}')
        experiments.watch(**self.event, folder=self.job_dir)
        key = "C1:100.1:200.1"
        with mock.patch.object(experiments, "mark_notified", return_value=False):
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notifications._running[key].join(5)
        self.notify()
        self.assertEqual(self.posts(), ["返答"])
        self.assertTrue(experiments.load()[key]["notified"])

    def test_failed_delivery_reuses_the_saved_report_after_restart(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
        (self.job_dir / "result.json").write_text('{"exit_code": 0}')
        experiments.watch(**self.event, folder=self.job_dir)
        key = "C1:100.1:200.1"
        with mock.patch("research_agent.infrastructure.slack.replies.reply", side_effect=RuntimeError("Slack")):
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notifications._running[key].join(5)
        self.assertIn("report", experiments.load()[key])
        self.assertEqual(len(self.runs()), 1)
        with mock.patch.object(notifications, "notifications", notifications.Notifications()):
            self.notify()
            self.notify()
        self.assertEqual(self.posts(), ["返答"])
        self.assertEqual(self.reports, [])
        self.assertTrue(experiments.load()[key]["notified"])
        self.assertNotIn("report", experiments.load()[key])

    def test_restart_during_report_keeps_one_ledger_entry_and_a_pending_notification(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
        (self.job_dir / "result.json").write_text('{"exit_code": 0}')
        experiments.watch(**self.event, folder=self.job_dir)
        worker = mock.Mock()
        dispatch = mock.Mock(return_value=worker)
        with mock.patch.object(notifications, "notifications", notifications.Notifications()):
            notifications.notify_ready(self.client, dispatch)
            notifications.notify_ready(self.client, dispatch)
            dispatch.assert_called_once()
        with mock.patch.object(notifications, "notifications", notifications.Notifications()):
            self.notify()
            self.notify()
        self.assertEqual(len(self.reports), 1)
        self.assertEqual(self.ledger().count("\n## "), 1)

    def test_stopped_experiment_is_not_reported(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
        experiments.watch(**self.event, folder=self.job_dir)
        (self.job_dir / "stopped.json").write_text('{"stopped": 1}')
        (self.job_dir / "result.json").write_text('{"exit_code": 143}')
        self.notify()
        self.notify()
        self.assertEqual(self.reports, [])
        self.assertEqual(json.loads(experiments.STATE_FILE.read_text()), {"C1:100.1:200.1": {"notified": True, "name": "実験 A", "status": "stopped", "exit_code": 143}})
        self.assertIn("実験 A\n", self.ledger())
        self.assertIn("、止めた\n", self.ledger())

    def test_finished_experiment_is_added_to_the_workspace_ledger(self):
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.slack.com/archives/C1/p1001"}
        for ts, name in (("200.1", "実験 A"), ("201.1", "実験 B")):
            folder = self.job_dir.parent / ts
            folder.mkdir(parents=True)
            (folder / "watch.json").write_text(json.dumps({"name": name}))
            experiments.watch(**{**self.event, "ts": ts}, folder=folder)
            (folder / "result.json").write_text('{"exit_code": 0}')
            self.notify()
        ledger = self.ledger()
        self.assertTrue(ledger.startswith("# 実験台帳\n"))
        self.assertEqual(ledger.count("\n## "), 2)
        self.assertLess(ledger.index("実験 A"), ledger.index("実験 B"))
        self.assertIn("- スレッド：https://example.slack.com/archives/C1/p1001\n", ledger)
        self.assertIn("終了コード 0", ledger)
        self.assertIn("EXPERIMENTS.md", self.reports[0][3])

    def test_concurrent_launches_and_retry_execute_only_once(self):
        self.job_dir.mkdir(parents=True)
        result = self.job_dir / "result.json"
        counter = self.folder / "counter"
        command = ["/bin/sh", EXPERIMENT_WRAPPER, result, "--", "/bin/sh", "-c", 'echo once >> "$1"; sleep 0.1; exit 7', "sh", counter]
        children = [subprocess.Popen(command, stderr=subprocess.DEVNULL) for _ in range(8)]
        self.assertEqual(sorted(p.wait(timeout=5) for p in children), [7] + [75] * 7)
        self.assertEqual(subprocess.run(command, stderr=subprocess.DEVNULL).returncode, 75)
        self.assertEqual(counter.read_text(), "once\n")
        self.assertEqual(json.loads(result.read_text()), {"exit_code": 7})

    def test_approval_keeps_original_directory_and_one_record(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        approval_id = approvals.request("C1:100.1", "train", "実験")
        self.request()
        key = "C1:100.1:200.1"
        self.assertEqual(experiments.load()[key]["status"], "pending")

        def launch(prompt, session, model, profile, on_event, env):
            self.assertEqual(env[EXPERIMENT_DIR_ENV], str(self.job_dir))
            (self.job_dir / "started.json").write_text('{"started":1234}')
            return ModelResult("開始")

        with mock.patch.object(runner_module, "run_claude", launch):
            self.assistant.answer_approval(self.client, {**self.event, "ts": "201.1"}, "opus", None, True, [approval_id])
        self.assertEqual(list(experiments.load()), [key])
        self.assertEqual(experiments.load()[key]["status"], "running")
        (self.job_dir / "result.json").write_text('{"exit_code":0}')
        self.notify()
        self.assertEqual(experiments.load()[key]["status"], "completed")
        self.assertEqual(len(self.reports), 1)

    def test_withdrawn_launch_is_closed_only_when_no_replacement_is_pending(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        key = "C1:100.1:200.1"
        command = f"/bin/sh {EXPERIMENT_WRAPPER} {self.job_dir}/result.json -- train"
        with mock.patch.dict(os.environ, {EXPERIMENT_DIR_ENV: str(self.job_dir)}):
            first = approvals.request("C1:100.1", command, "実験")
            approvals.withdraw_requests("C1:100.1", [first])
            self.assertFalse((self.job_dir / "started.json").exists())
            replacement = approvals.request("C1:100.1", command + " --new", "実験")
            self.request()
            self.assertEqual(experiments.load()[key]["approval_ids"], [replacement])
            approvals.withdraw_requests("C1:100.1", [replacement])
            self.request()
        self.assertEqual(experiments.load()[key]["status"], "stopped")
        self.notify()
        self.assertFalse(self.reports)

    def test_rejecting_the_last_approval_closes_only_unstarted_experiments(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        ids = [approvals.request("C1:100.1", command, "実験") for command in ("prepare", "train")]
        self.request()
        key = "C1:100.1:200.1"
        for i, approval_id in enumerate(ids):
            self.assistant.answer_approval(self.client, {**self.event, "ts": f"20{i + 1}.1"}, "opus", None, False, [approval_id])
            self.assertEqual(experiments.load()[key]["status"], "pending" if i == 0 else "stopped")
        self.notify()
        self.assertEqual(self.reports, [])
        result = subprocess.run(["/bin/sh", EXPERIMENT_WRAPPER, self.job_dir / "result.json", "--", "true"], stderr=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 75)
        self.assertEqual([r["approval"] for r in self._read("traces.jsonl")], [None, "rejected", "rejected"])

    def test_launch_uses_the_scope_confirmed_after_approval(self):
        self.job_dir.mkdir(parents=True)
        watch = self.job_dir / "watch.json"
        watch.write_text('{"name":"全体の比較"}')
        experiments.watch(**self.event, folder=self.job_dir)
        watch.write_text('{"name":"前半の照合"}')
        (self.job_dir / "started.json").write_text('{"started":1234}')
        self.notify()
        watch.write_text('{"name":"開始後の変更"}')
        (self.job_dir / "result.json").write_text('{"exit_code":0}')
        self.notify()
        self.assertIn("前半の照合", self.ledger())
        self.assertIn("前半の照合", self.reported()[0])

    def test_restart_only_monitors_a_started_experiment(self):
        def launch(on_event):
            self.job_dir.mkdir(parents=True)
            (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
            (self.job_dir / "started.json").write_text('{"started":1234}')
            die()

        self.during_claude = launch
        self.killed_in(self.request)
        self.during_claude = lambda _: None
        self.start_assistant()
        self.assertEqual(len(self.runs()), 1)
        self.notify()
        self.assertEqual(self.reports, [])
        (self.job_dir / "result.json").write_text('{"exit_code":7}')
        self.notify()
        self.notify()
        self.assertEqual(len(self.reports), 1)
        self.assertEqual(experiments.load()["C1:100.1:200.1"]["status"], "failed")

    @unittest.skipUnless(sys.platform == "linux", "Linux の flock が必要")
    def test_absent_result_is_a_failure_only_after_lock_release(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name":"実験 A"}')
        with subprocess.Popen(["/bin/sh", EXPERIMENT_WRAPPER, self.job_dir / "result.json", "--", "/bin/sh", "-c", "echo ready; read line"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            self.assertEqual(child.stdout.readline(), b"ready\n")
            experiments.watch(**self.event, folder=self.job_dir)
            self.notify()
            self.assertEqual(self.reports, [])
            child.kill()
            child.communicate(timeout=5)
        self.notify()
        self.assertIn("実験の中断", self.reported()[0])
        self.assertIsNone(experiments.load()["C1:100.1:200.1"]["exit_code"])

    def test_wrapper_records_exit_code_from_a_real_command(self):
        wrapper = Path(__file__).resolve().parents[1] / "bin" / "agent-experiment"
        self.job_dir.mkdir(parents=True)
        result = subprocess.run(["/bin/sh", wrapper, self.job_dir / "result.json", "--", "/bin/sh", "-c", "exit 7"])
        self.assertEqual(result.returncode, 7)
        self.assertEqual(json.loads((self.job_dir / "result.json").read_text()), {"exit_code": 7})

    def run_plan(self, events, *, model="sonnet", ts="200.1", user="U1", is_error=False):
        def runner(prompt, session, model, profile, on_event, env=None):
            progress = ClaudeProgress()
            for event in events:
                on_event(progress.translate(event) if model == "sonnet" else event)
            return ModelResult("実験の進捗", "session-1", failed=is_error)

        with mock.patch.object(runner_module, "run_claude" if model == "sonnet" else "run_codex", runner):
            self.dispatch.run_turn(self.client, {**self.event, "ts": ts, "user": user}, "実験を進めて", model)
        self.notify()

    def notifications(self):
        return [call.kwargs["text"] for call in self.client.chat_postMessage.call_args_list if call.kwargs["text"].startswith("<@")]

    def test_claude_notifies_the_original_requester_when_the_last_step_finishes(self):
        self.run_plan([*created("1", "準備"), *created("2", "実行"), *created("3", "結果確認"), *updated("1", "completed")])
        self.run_plan([*updated("2", "completed")], ts="201.1", user="U2")
        self.assertEqual(self.notifications(), [])
        self.run_plan([*updated("3", "completed")], ts="202.1", user="U2")
        self.assertEqual(self.notifications(), ["<@U1> 段取りの手順がすべて終わりました。"])

    def test_codex_notifies_once_after_repeated_completed_snapshots(self):
        pending = {str(i): {"subject": str(i), "status": "pending"} for i in range(1, 5)}
        done = {key: {**item, "status": "completed"} for key, item in pending.items()}
        self.run_plan([{"type": "progress", "tasks": pending}, {"type": "progress", "tasks": done}, {"type": "progress", "tasks": done}], model="sol")
        self.notify()
        self.assertEqual(self.notifications(), ["<@U1> 段取りの手順がすべて終わりました。"])

    def test_codex_notifies_when_the_last_update_also_removes_a_cancelled_step(self):
        pending = {str(i): {"subject": str(i), "status": "pending"} for i in range(1, 5)}
        done = {key: {**step, "status": "completed"} for key, step in pending.items() if key != "3"}
        self.run_plan([{"type": "progress", "tasks": pending}], model="sol")
        self.run_plan([{"type": "progress", "tasks": done}], model="sol", ts="201.1", user="U2")
        self.assertEqual(self.notifications(), ["<@U1> 段取りの手順がすべて終わりました。"])

    def test_codex_does_not_notify_when_only_the_unfinished_step_was_removed(self):
        done = {str(i): {"subject": "試す", "status": "completed"} for i in range(1, 4)}
        pending = {**done, "4": {"subject": "試す", "status": "pending"}}
        self.run_plan([{"type": "progress", "tasks": pending}, {"type": "progress", "tasks": done}], model="sol")
        self.assertEqual(self.notifications(), [])

    def test_background_experiment_waits_for_exit_and_sends_only_one_notice(self):
        self.job_dir.mkdir(parents=True)
        (self.job_dir / "watch.json").write_text('{"name": "実験 A"}')
        self.run_plan([*created("1", "準備"), *created("2", "実行"), *created("3", "記録"), *updated("1", "completed")])
        self.run_plan([*updated("2", "completed"), *updated("3", "completed")], ts="201.1")
        self.assertEqual(self.notifications(), [])
        (self.job_dir / "result.json").write_text('{"exit_code": 0}')
        self.notify()
        self.notify()
        self.assertEqual(self.notifications(), [])
        self.assertEqual(len(self.reports), 1)

    def test_deleting_a_step_or_failing_a_turn_does_not_signal_completion(self):
        self.run_plan([*created("1", "準備"), *created("2", "実行"), *created("3", "記録"), *created("4", "検証")])
        self.run_plan([*(event for i in (1, 2, 3) for event in updated(str(i), "completed")), *updated("4", "deleted")], ts="201.1")
        self.run_plan([*(event for i in (5, 6, 7) for event in created(str(i), "再試行"))], ts="202.1")
        self.run_plan([*(event for i in (5, 6, 7) for event in updated(str(i), "completed"))], ts="203.1", is_error=True)
        self.run_plan([], ts="204.1")
        self.assertEqual(self.notifications(), [])

    def test_pending_approval_defers_completion_notification(self):
        self.run_plan([*created("1", "準備"), *created("2", "実行"), *created("3", "記録")])
        approvals.request("C1:100.1", "test command", "確認が必要")
        self.run_plan([*(event for i in (1, 2, 3) for event in updated(str(i), "completed"))], ts="201.1")
        self.assertEqual(self.notifications(), [])
        approvals.approve("C1:100.1")
        self.run_plan([], ts="202.1", user="U2")
        self.assertEqual(self.notifications(), ["<@U1> 段取りの手順がすべて終わりました。"])

    def test_appended_verification_step_must_finish_before_notifying(self):
        events = [*created("1", "準備"), *created("2", "実行"), *created("3", "記録")]
        events.extend(event for i in (1, 2, 3) for event in updated(str(i), "completed"))
        self.run_plan([*events, *created("4", "追加検証")])
        self.assertEqual(self.notifications(), [])
        self.run_plan(updated("4", "completed"), ts="201.1", user="U2")
        self.assertEqual(self.notifications(), ["<@U1> 段取りの手順がすべて終わりました。"])

    def test_rejecting_an_approval_discards_the_deferred_notice(self):
        pending_id = approvals.request("C1:100.1", "test command", "確認が必要")
        events = [event for i in (1, 2, 3) for event in created(str(i), "実験")]
        events.extend(event for i in (1, 2, 3) for event in updated(str(i), "completed"))
        self.run_plan(events)
        self.assistant.answer_approval(self.client, {**self.event, "ts": "201.1"}, "sonnet", None, approve=False, ids=[pending_id])
        self.notify()
        self.assertEqual(self.notifications(), [])
