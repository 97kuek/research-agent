"""一時作業場に置いた短い CPU 処理を、開始確認から終了報告まで通す。"""

import base64
import json
import os
import re
import shlex
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest import mock

from slack_sdk.errors import SlackApiError

with (mock.patch.dict(os.environ, SLACK_BOT_TOKEN="test", SLACK_APP_TOKEN="test", ALLOWED_USER_IDS="test"),
      mock.patch("dotenv.load_dotenv"), mock.patch("dotenv.dotenv_values", return_value={})):
    from src import config, controls, experiment_runner, experiments, figures, gpu, profiles, request_tools, sessions, threadstate


class ExperimentTest(unittest.TestCase):
    key = "C1:100.1"
    run_key = "C1:200.2"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.root / "work"
        self.work.mkdir()
        self.script = self.work / "sum.py"
        self.script.write_text(
            "import sys\n"
            "with open('started.txt', 'a') as f: print(sys.argv[1], file=f)\n"
            "print('sum =', sum(range(int(sys.argv[1]))))\n"
        )
        channels = self.root / "channels.toml"
        channels.write_text(f'lab = {{profile = "research", work_dir = "{self.work}"}}\n')
        self.enterContext(mock.patch.object(profiles, "CHANNELS_FILE", channels))
        self.enterContext(mock.patch.object(threadstate, "THREADS_FILE", self.root / "threads.json"))
        self.enterContext(mock.patch.object(sessions, "SESSIONS_FILE", self.root / "sessions.json"))
        self.enterContext(mock.patch.multiple(config, ALLOWED_USER_IDS={"U1", "U2"}, CLI_ENV={"LANG": "C.UTF-8"}))
        self.info = {"id": "C1", "name": "lab", "is_member": True}
        self.scope = controls.scope(profiles.from_info(self.info))
        self.client = mock.Mock(spec=["chat_postMessage", "chat_postEphemeral", "chat_update", "chat_getPermalink",
                                      "conversations_info", "conversations_replies", "auth_test", "files_upload_v2"])
        self.client.files_upload_v2.return_value = {"ok": True, "files": [{"id": "F1"}]}
        self.client.conversations_info.return_value = {"channel": self.info}
        self.client.chat_postMessage.side_effect = lambda **kw: {"ts": f"200.{self.client.chat_postMessage.call_count}"}
        self.client.chat_update.side_effect = lambda channel, ts, **kw: {"ok": True, "channel": channel, "ts": ts}
        self.client.chat_getPermalink.side_effect = lambda channel, message_ts: {
            "permalink": f"https://example.invalid/archives/{channel}/p{message_ts.replace('.', '')}"
        }
        self.idle = self.enterContext(mock.patch.object(gpu, "idle_gpu"))
        self.idle.return_value = gpu.GPU("GPU-00000000-0000-0000-0000-000000000001", 2, "GPU 2 空き")
        self.turn = mock.Mock(return_value=("分析結果", "report-session", False))
        self.post = mock.Mock(return_value="300.1")

    def preview(self, index=-1, *, key=None, owner="U1", title="合計を確認", **extra):
        args = {"title": title, "command": "python sum.py 5", "gpu_index": index, **extra}
        experiments.preview(self.client, key or self.key, owner, "opus", "high", self.scope, args)

    def press(self, *, owner="U1", channel="C1", thread=None, ts=None, nonce=None, dismiss=False, details=False,
              action_ts=None):
        cards = [(i, call.kwargs) for i, call in enumerate(self.client.chat_postMessage.call_args_list, 1)
                 if call.kwargs.get("blocks") and call.kwargs["blocks"][-1]["type"] == "actions"]
        number, card = cards[-1]
        action = "experiment_details" if details else "experiment_dismiss" if dismiss else "experiment_start"
        button = next(b for b in card["blocks"][-1]["elements"] if b["action_id"] == action)
        body = {
            "user": {"id": owner}, "channel": {"id": channel},
            "message": {"thread_ts": thread or card["thread_ts"], "ts": ts or f"200.{number}"},
            "actions": [{**button, "value": nonce or button["value"], "action_ts": action_ts}],
        }
        experiments.respond(self.client, body)

    def wait_for_exit(self, key=None, code=0):
        run = threadstate.get(key or self.run_key)["experiment"]
        folder = self.root / "experiments" / run["id"]
        deadline = time.monotonic() + 5
        while experiment_runner.inspect_run(folder)[0] == "running" and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(experiment_runner.inspect_run(folder), ("finished", code))
        return folder

    def poll(self, *, recover=False):
        experiments.poll(self.client, self.turn, self.post, lambda fn, *args: fn(*args), recover=recover)

    def assert_not_started(self):
        self.assertFalse(threadstate.experiments())
        self.assertFalse((self.root / "experiments").exists())
        self.assertFalse((self.work / "started.txt").exists())

    def assert_parent(self, number, expected):
        parent = self.client.chat_postMessage.call_args_list[number - 1].kwargs
        self.assertNotIn("thread_ts", parent)
        self.assertEqual(parent["text"], expected)
        self.assertEqual(parent["blocks"], [
            {"type": "section", "text": {"type": "plain_text", "text": expected, "emoji": False}},
        ])
        self.assertEqual(self.client.chat_postMessage.call_count, number)

    def test_only_the_owner_and_matching_button_can_start_once(self):
        self.preview()
        self.assertNotIn("sum.py", str(self.client.chat_postMessage.call_args))
        for override in (dict(owner="U2"), dict(thread="101.1"), dict(channel="C2"),
                         dict(ts="999.1"), dict(nonce="wrong")):
            self.press(**override)
        self.assert_not_started()
        self.client.chat_update.assert_not_called()
        self.press()
        self.press()
        self.wait_for_exit()
        self.assertEqual(list(threadstate.experiments()), [self.run_key])
        self.assert_parent(2, "▶︎合計を確認")
        self.assertEqual((self.work / "started.txt").read_text(), "5\n")
        self.client.chat_update.assert_called_once()
        update = self.client.chat_update.call_args.kwargs
        self.assertEqual(update["text"], "<https://example.invalid/archives/C1/p2002|▶︎合計を確認>")
        self.assertEqual(update["blocks"][0]["text"]["text"], update["text"])
        self.idle.assert_not_called()

    def test_missing_permalink_keeps_start_confirmation_on_the_card(self):
        self.client.chat_getPermalink.side_effect = TimeoutError
        self.preview()
        self.press()
        self.wait_for_exit()
        self.assert_parent(2, "▶︎合計を確認")
        self.assertEqual(self.client.chat_update.call_args.kwargs["text"], "合計を確認\n開始しました。")
        self.client.chat_getPermalink.side_effect = None
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.invalid/result"}
        self.poll()
        self.assertIn("<https://example.invalid/result|結果を見る>", self.client.chat_update.call_args.kwargs["text"])

    def test_report_replaces_estimate_on_original_card_without_an_extra_message(self):
        self.preview(estimated_seconds=900, title="条件 A & B")
        self.press()
        self.wait_for_exit()
        start = self.client.chat_update.call_args.kwargs
        self.assertIn("終了見込み", start["text"])
        self.poll()
        self.poll(recover=True)
        self.assertEqual(self.client.chat_update.call_count, 2)
        update = self.client.chat_update.call_args.kwargs
        self.assertEqual((update["channel"], update["ts"]), ("C1", start["ts"]))
        self.assertEqual(update["text"], "▶︎条件 A &amp; B\n<https://example.invalid/archives/C1/p3001|結果を見る>")
        self.assertEqual(update["blocks"][0]["text"]["text"], update["text"])
        self.assertEqual(len(update["blocks"]), 1)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.post.assert_called_once()
        self.assertNotIn("result_card", threadstate.get(self.run_key)["experiment"])

    def test_report_link_falls_back_to_experiment_thread_even_without_estimate(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        self.client.chat_getPermalink.side_effect = TimeoutError()
        self.poll()
        update = self.client.chat_update.call_args.kwargs
        self.assertIn("<https://example.invalid/archives/C1/p2002|結果を見る>", update["text"])

    def test_finished_card_clears_timing_even_when_no_link_is_available(self):
        self.client.chat_getPermalink.side_effect = SlackApiError("unavailable", {"error": "message_not_found"})
        self.preview(estimated_seconds=600)
        self.press()
        self.wait_for_exit()
        self.poll()
        update = self.client.chat_update.call_args.kwargs
        self.assertNotIn("終了見込み", update["text"])
        self.assertIn("終了報告は実験スレッド", update["text"])
        self.assertEqual(update["blocks"][0]["text"]["type"], "plain_text")

    def test_fast_experiment_cannot_finish_the_card_before_start_update_returns(self):
        updates = []

        def update(channel, ts, text, **kw):
            if "終了見込み" in text:
                self.wait_for_exit()
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(self.poll).result(timeout=3)
            updates.append(text)
            return {"ts": ts, "channel": channel}

        self.client.chat_update.side_effect = update
        self.preview(estimated_seconds=120)
        self.press()
        self.poll()
        self.assertEqual(len(updates), 2)
        self.assertIn("終了見込み", updates[0])
        self.assertIn("結果を見る", updates[1])

    def test_card_retry_only_edits_the_existing_message_and_honors_access(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        self.client.chat_update.side_effect = TimeoutError()
        self.poll()
        run = threadstate.get(self.run_key)["experiment"]
        self.assertEqual(run["phase"], "sent")
        self.assertNotIn("report", run)
        due = run["result_card"]["retry_at"]
        self.poll(recover=True)
        self.assertEqual(self.client.chat_update.call_count, 2)
        self.info["is_member"] = False
        with mock.patch.object(experiments.time, "time", return_value=due), self.assertLogs(experiments.log):
            self.poll()
        self.assertEqual(self.client.chat_update.call_count, 2)
        self.assertNotIn("result_card", threadstate.get(self.run_key)["experiment"])
        self.post.assert_called_once()
        self.turn.assert_called_once()

    def test_restart_after_delivery_retries_card_only_and_does_not_replace_deleted_cards(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        self.client.chat_update.side_effect = [KeyboardInterrupt(), TimeoutError(),
                                               SlackApiError("deleted", {"error": "message_not_found"})]
        with self.assertRaises(KeyboardInterrupt):
            self.poll()
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "sent")
        self.poll(recover=True)
        pending = threadstate.get(self.run_key)["experiment"]["result_card"]
        with mock.patch.object(experiments.time, "time", return_value=pending["retry_at"]), self.assertLogs(experiments.log):
            self.poll()
        self.poll(recover=True)
        updates = self.client.chat_update.call_args_list[1:]
        self.assertEqual([call.kwargs["ts"] for call in updates], ["200.1"] * 3)
        self.assertTrue(all("結果を見る" in call.kwargs["text"] for call in updates))
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.post.assert_called_once()
        self.turn.assert_called_once()
        self.assertNotIn("result_card", threadstate.get(self.run_key)["experiment"])

    def test_restart_during_result_card_update_retains_the_unsent_proposal(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        proposal = {"title": "再測定", "command": "python sum.py 6", "gpu_index": -1}
        self.client.chat_update.side_effect = KeyboardInterrupt
        with mock.patch.object(request_tools, "read_requests", return_value=[
            {"name": "propose_experiment", "arguments": proposal}
        ]), self.assertRaises(KeyboardInterrupt):
            self.poll()
        self.client.chat_update.side_effect = lambda channel, ts, **kw: {"channel": channel, "ts": ts}
        self.poll(recover=True)
        self.poll(recover=True)
        self.turn.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(self.client.chat_postMessage.call_count, 3)
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["text"], proposal["title"])
        self.assertNotIn("followup", threadstate.get(self.run_key)["experiment"])

    def test_access_revoked_after_report_stops_followup_and_error_notice(self):
        self.preview()
        self.press()
        self.wait_for_exit()

        def revoke(*args, **kwargs):
            config.ALLOWED_USER_IDS.remove("U1")
            return "300.1"

        self.post.side_effect = revoke
        proposal = {"title": "再測定", "command": "python sum.py 6", "gpu_index": -1}
        with mock.patch.object(request_tools, "read_requests", return_value=[
            {"name": "propose_experiment", "arguments": proposal}
        ]), self.assertLogs(experiments.log):
            self.poll()
        self.post.assert_called_once()
        self.assertEqual(self.client.chat_postMessage.call_count, 2)

    @mock.patch.object(config, "SCHEDULE_TIMEZONE", "UTC")
    def test_start_card_uses_actual_start_time_and_shows_the_next_date(self):
        start = datetime.fromisoformat("2028-12-31T23:55:00+00:00").timestamp()
        with mock.patch.object(experiments.time, "time", return_value=start - 900):
            self.preview(estimated_seconds=600)
        with mock.patch.object(experiments.time, "time", return_value=start):
            self.press()
        self.wait_for_exit()
        self.assert_parent(2, "▶︎合計を確認")
        self.client.chat_update.assert_called_once()
        update = self.client.chat_update.call_args.kwargs
        self.assertEqual(update["text"], "<https://example.invalid/archives/C1/p2002|▶︎合計を確認>\n終了見込み　01/01 00:05ごろ")
        self.assertEqual(update["blocks"][0]["text"]["text"], update["text"])

    @mock.patch.object(config, "SCHEDULE_TIMEZONE", "Asia/Tokyo")
    def test_finish_estimate_uses_last_three_matching_successes(self):
        start = datetime.fromisoformat("2028-12-31T06:00:00+00:00").timestamp()
        run = dict(started=start, owner="U1", channel="C1", scope=self.scope, command="python sum.py 5",
                   digest="abc", uuid="GPU-1", gpu_index=2, estimated_seconds=30)
        other = {**run, "started": start - 600, "ended": start - 60, "code": 0, "phase": "sent"}
        for field, value in dict(owner="U2", channel="C2", scope="other", command="python sum.py 6", digest="def",
                                 uuid="GPU-2", gpu_index=3, code=1, started=start, ended=start + 1).items():
            threadstate.update(f"C1:{field}", experiment={**other, field: value})
        self.assertEqual(experiments._finish_estimate(run), "1分以内")
        for days, minutes in ((1, 30), (3, 10), (2, 90), (4, 5)):
            end = start - days * 86400
            threadstate.update(f"C1:{days}", experiment={**other, "started": end - minutes * 60, "ended": end})
        self.assertEqual(experiments._finish_estimate(run), "15:30ごろ")

    def test_existing_title_prefix_is_not_duplicated(self):
        self.preview(title="▶︎合計を確認")
        self.press()
        self.wait_for_exit()
        self.assert_parent(2, "▶︎合計を確認")

    def test_estimate_failure_does_not_change_the_start_result(self):
        self.preview(estimated_seconds=600)
        with mock.patch.object(experiments, "_finish_estimate", side_effect=OSError), self.assertLogs(experiments.log):
            self.press()
        self.wait_for_exit()
        self.assert_parent(2, "▶︎合計を確認")
        self.assertEqual(self.client.chat_update.call_args.kwargs["text"],
                         "<https://example.invalid/archives/C1/p2002|▶︎合計を確認>")

    def test_only_the_requester_can_open_details_without_starting_or_dismissing(self):
        self.preview(2, question="合計が10になるか")
        card = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(card["text"], "合計を確認")
        self.assertEqual(card["blocks"][0]["text"]["text"], card["text"])
        self.assertEqual([b["text"]["text"] for b in card["blocks"][1]["elements"]], ["開始", "取り消す", "詳細"])
        for token in ("合計が10になるか", "GPU", "sum.py", "実行ファイル"):
            self.assertNotIn(token, str(card))
        for override in (dict(owner="U2"), dict(thread="101.1"), dict(channel="C2"),
                         dict(ts="999.1"), dict(nonce="wrong")):
            self.press(details=True, **override)
        self.client.chat_postEphemeral.assert_not_called()
        self.press(details=True)
        detail = self.client.chat_postEphemeral.call_args.kwargs
        self.assertEqual((detail["channel"], detail["thread_ts"], detail["user"]), ("C1", "100.1", "U1"))
        for token in ("合計が10になるか", "GPU 2 空き", "sum.py", "実行ファイル"):
            self.assertIn(token, detail["text"])
        self.client.chat_update.assert_not_called()
        self.assert_not_started()
        self.press(dismiss=True)
        self.press(details=True)
        self.client.chat_postEphemeral.assert_called_once()
        self.assert_not_started()

    def test_preview_launch_and_notebook_use_the_same_argv(self):
        python = self.work / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(Path(sys.executable).resolve())
        expected = [str(python), "-E", "-s", "sum.py", "5", "--label", "test 1"]
        self.preview(command="python sum.py 5 --label 'test 1'")
        self.press(details=True)
        card = self.client.chat_postEphemeral.call_args.kwargs["blocks"][0]["text"]["text"]
        self.assertIn(shlex.join(expected), card)
        with mock.patch.object(experiment_runner, "launch", wraps=experiment_runner.launch) as launch:
            self.press()
        self.wait_for_exit()
        self.assertEqual(launch.call_args.args[2], expected)
        self.poll()
        with closing(sqlite3.connect(self.work / "EXPERIMENTS.sqlite3")) as db:
            saved, = db.execute("SELECT command FROM experiments").fetchone()
        self.assertEqual(shlex.split(saved), expected)
        self.assertIn(saved, self.turn.call_args.args[3])

    def test_recorded_command_only_runs_after_approval_and_checks_the_script_again(self):
        python = self.work / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(Path(sys.executable).resolve())
        command = shlex.join([str(python), "-E", "-s", "-m", "sum", "4"])
        self.preview(command=command)
        self.press(details=True)
        self.assertIn(command, self.client.chat_postEphemeral.call_args.kwargs["text"])
        self.assert_not_started()
        self.script.write_text(self.script.read_text() + "\n# edited\n")
        self.press()
        self.assert_not_started()
        self.assertIn("実行ファイルが変わりました", self.client.chat_update.call_args.kwargs["text"])
        self.preview(command=command)
        self.press()
        self.wait_for_exit("C1:200.3")
        self.assertEqual((self.work / "started.txt").read_text(), "4\n")
        self.assertEqual(threadstate.get("C1:200.3")["experiment"]["command"], command)

    def test_new_interpreter_after_preview_requires_another_confirmation(self):
        self.preview()
        python = self.work / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(Path(sys.executable).resolve())
        self.press()
        self.assert_not_started()
        self.assertIn("Python", self.client.chat_update.call_args.kwargs["text"])

    def test_parent_thread_links_start_finish_and_measurement_to_the_output_line(self):
        self.script.write_text(
            "import json, sys\n"
            "print('start')\n"
            "total = sum(range(int(sys.argv[1])))\n"
            "print('METRIC', json.dumps(dict(name='sum', value=total, unit='1')))\n"
        )
        self.turn.return_value = ('METRIC {"name":"sum","value":999,"unit":"1"}', "session", False)
        self.preview()
        self.press()
        self.client.chat_getPermalink.assert_called_once_with(channel="C1", message_ts="200.2")
        link = "https://example.invalid/archives/C1/p2002"
        self.assertIn(link, self.client.chat_update.call_args.kwargs["text"])
        ledger = self.work / "EXPERIMENTS.sqlite3"
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT thread_key, permalink, status, exit_code FROM experiments").fetchall(),
                             [(self.run_key, link, "running", None)])
            self.assertEqual(db.execute("SELECT count(*) FROM metrics").fetchone(), (0,))
            folder = self.wait_for_exit()
            self.poll()
            rows = db.execute("""
                SELECT status, exit_code, output_log, line_no, name, value, unit, raw_line
                FROM experiments JOIN metrics USING (thread_key) WHERE thread_key=?
            """, (self.run_key,)).fetchall()
        output = folder / "output.log"
        self.assertEqual(rows, [("succeeded", 0, str(output), 2, "sum", 10, "1", output.read_text().splitlines()[1])])
        self.client.files_upload_v2.assert_not_called()

    def finish_with_plot(self):
        self.script.write_text(
            "import json\n"
            "for value in (81, 84, 90):\n"
            "    print('METRIC', json.dumps(dict(name='accuracy', value=value, unit='%')))\n"
        )

        context = {}

        def analyze(client, channel, thread, prompt, resume, model, profile, on_event, env, continues):
            directory = profile.request_dir
            context.update(json.loads((directory / "context.json").read_text()))
            request_tools._call(directory, context, "plot_metrics", {"kind": "line", "metrics": ["m1"]})
            return "正解率は81%から90%に上がりました。", "report-session", False

        self.turn.side_effect = analyze
        self.preview(title="正解率の推移", question="正解率が90%に届くか")
        self.press()
        self.wait_for_exit()
        self.poll()
        self.poll(recover=True)
        return context

    def require_reader(self):
        try:
            with socket.socket(socket.AF_UNIX) as probe:
                probe.bind(str(self.root / "probe.sock"))
        except PermissionError:
            self.skipTest("この環境ではローカルソケットを開けません。")

    def test_report_reads_only_its_own_experiment_thread_and_keeps_the_notebook_factual(self):
        self.require_reader()
        self.client.auth_test.return_value = {"user_id": "UB", "bot_id": "BB"}
        self.client.conversations_replies.return_value = {"messages": [
            dict(ts="200.2", user="UB", bot_id="BB", text="▶︎合計を確認"),
            dict(ts="201.1", thread_ts="200.2", user="U1", text="合計の判定基準を12以上に変更します"),
        ]}
        responses = []

        def analyze(client, channel, thread, prompt, resume, model, profile, usage, env, continues):
            root = profile.request_dir
            ctx = json.loads((root / "context.json").read_text())
            token = env[request_tools.READER_KEY]
            # CLI が手元のツール定義を書き換えても、依頼元の別スレッドは選べない。
            chat = dict(ctx, report=False, improvements=False, timezone="UTC")
            responses.append(request_tools._call(root, chat, "read_thread", {"thread": self.key}, token))
            responses.append(request_tools._call(root, ctx, "read_thread", {}, token))
            with mock.patch.object(config, "ALLOWED_USER_IDS", {"U2"}):
                responses.append(request_tools._call(root, ctx, "read_thread", {}, token))
            return "合計は10です。", None, False

        self.turn.side_effect = analyze
        self.preview(question="合計は9以上か")
        self.press()
        self.wait_for_exit()
        self.poll()
        self.assertIn("read_thread", self.turn.call_args.args[3])
        self.assertEqual([r["isError"] for r in responses], [True, False, True])
        self.client.conversations_replies.assert_called_once_with(channel="C1", ts="200.2", limit=100)
        result = json.loads(responses[1]["content"][0]["text"])
        self.assertEqual(result["thread_key"], self.run_key)
        self.assertEqual(result["messages"][-1]["user"], "依頼者")
        self.assertIn("12以上", result["messages"][-1]["text"])
        self.assertNotIn("12以上", threadstate.THREADS_FILE.read_text())
        with closing(sqlite3.connect(self.work / "EXPERIMENTS.sqlite3")) as db:
            self.assertNotIn("12以上", "".join(db.iterdump()))

    def test_report_can_page_through_measurements_outside_the_log_tail(self):
        self.require_reader()
        self.script.write_text(
            "import json\n"
            "for value in (90, 91, 98, 92, 92):\n"
            "    print('step')\n"
            "    print('METRIC', json.dumps(dict(name='accuracy', value=value, unit='%')))\n"
            "print('x' * 13000)\n"
        )
        pages = []

        def analyze(client, channel, thread, prompt, resume, model, profile, on_event, env, continues):
            requests = [
                {"jsonrpc": "2.0", "id": i, "method": "tools/call",
                 "params": {"name": "read_metrics", "arguments": {"metric": "accuracy", "unit": "%",
                                                                 "after_line": line, "limit": 3}}}
                for i, line in enumerate((0, 6))
            ]
            proc = subprocess.run(
                [sys.executable, "-I", "-m", "src.request_tools", profile.request_dir],
                input="".join(json.dumps(item) + "\n" for item in requests),
                cwd=profile.request_dir, env=env, text=True, capture_output=True, timeout=10, check=True,
            )
            for line in proc.stdout.splitlines():
                pages.append(json.loads(json.loads(line)["result"]["content"][0]["text"]))
            return "ピークは3点目です。", "report-session", False

        self.turn.side_effect = analyze
        self.preview(question="どこにピークがある？")
        self.press()
        self.wait_for_exit()
        self.poll()
        prompt = self.turn.call_args.args[3]
        self.assertNotIn("METRIC ", prompt)
        self.assertIn("read_metrics", prompt)
        self.assertIn('"first_max_line": 6', prompt)
        first, second = pages
        self.assertEqual(first["next_after_line"], 6)
        self.assertNotIn("next_after_line", second)
        self.assertEqual([(r["line_no"], r["value"]) for r in first["rows"] + second["rows"]],
                         [(2, 90), (4, 91), (6, 98), (8, 92), (10, 92)])

    def test_summaries_distinguish_peak_positions_and_use_the_first_tied_peak(self):
        for values, expected in (((90, 91, 98, 92, 92), 7), ((90, 91, 92, 98, 92), 10), ((90, 91, 98, 98, 92), 7)):
            points = [(i * 3 + 1, "accuracy", value, "%") for i, value in enumerate(values)]
            metric = figures.summary(figures.series(points))["m1"]
            self.assertEqual((metric["first_min_line"], metric["first_max_line"]), (1, expected))

    def assert_upload(self, extension, signature):
        sent = self.client.files_upload_v2.call_args.kwargs
        self.assertEqual((sent["channel"], sent["thread_ts"]), ("C1", "200.2"))
        self.assertTrue(sent["filename"].endswith(extension))
        self.assertTrue(sent["file"].startswith(signature))

    def test_plot_is_uploaded_once_and_only_the_owner_can_request_the_paper_pdf(self):
        context = self.finish_with_plot()
        self.turn.assert_called_once()
        _, _, _, prompt, _, _, profile, *_ = self.turn.call_args.args
        self.assertIn(figures.instructions(), profile.prompt)
        self.assertNotIn(figures.instructions("作図と検査"), profile.prompt)
        self.assertIn("正解率が90%に届くか", prompt)
        self.assert_parent(2, "▶︎正解率の推移")
        self.assertEqual(context["metrics"]["m1"]["count"], 3)
        self.assertIn(json.dumps(context["metrics"], ensure_ascii=False), prompt)
        self.assertNotIn("view_figure", prompt)
        self.client.files_upload_v2.assert_called_once()
        self.assert_upload(".png", b"\x89PNG\r\n\x1a\n")
        self.post.assert_called_once()
        paper = {"venue": "Test", "width_mm": 85, "font_pt": 8}
        for owner, scope in (("U2", self.scope), ("U1", "other")):
            with self.subTest(owner=owner, scope=scope), self.assertRaises(ValueError):
                experiments.publish_figure(self.client, self.run_key, owner, scope, paper)
        self.client.files_upload_v2.assert_called_once()
        notice = experiments.publish_figure(self.client, self.run_key, "U1", self.scope, paper)
        self.assertIsInstance(notice, str)
        self.assertIn("PDF", notice)
        self.assertEqual(self.client.files_upload_v2.call_count, 2)
        self.assert_upload(".pdf", b"%PDF-")
        pdf = self.client.files_upload_v2.call_args.kwargs["file"]
        media = re.search(rb"/MediaBox\s*\[\s*0 0 ([\d.]+)", pdf)
        self.assertAlmostEqual(float(media[1]) * 25.4 / 72, 85, places=3)
        self.assertNotIn(b"/Subtype /Type3", pdf)

    def test_tampered_measurements_are_not_published(self):
        self.finish_with_plot()
        self.client.files_upload_v2.assert_called_once()
        with closing(sqlite3.connect(self.work / "EXPERIMENTS.sqlite3")) as db, db:
            changed = db.execute("UPDATE metrics SET value=999 WHERE thread_key=?", (self.run_key,))
            self.assertEqual(changed.rowcount, 3)
        with self.assertRaises(ValueError):
            experiments.publish_figure(self.client, self.run_key, "U1", self.scope,
                                       {"venue": "Test", "width_mm": 85, "font_pt": 8})
        self.client.files_upload_v2.assert_called_once()

    def test_select_custom_figure_by_id_instead_of_replotting_by_record_order(self):
        self.script.write_text(
            "from PIL import Image\nfrom pathlib import Path\nimport os\n"
            "for name in ('a', 'b'):\n"
            "    Image.new('RGB', (60, 30), 'red' if name=='a' else 'blue').save("
            "Path(os.environ['RESEARCH_FIGURE_DIR']) / (name+'.png'))\n"
        )
        def select(client, channel, thread, prompt, resume, model, profile, *args):
            folder = profile.request_dir
            ctx = json.loads((folder / "context.json").read_text())
            self.assertEqual(ctx["candidates"], {"f1": "a", "f2": "b"})
            self.assertIn(json.dumps(ctx["candidates"], ensure_ascii=False), prompt)
            self.assertIn("view_figure", prompt)
            self.assertIn("attach_figure", prompt)
            self.assertIn(figures.instructions(), profile.prompt)
            self.assertEqual(json.loads(prompt.rsplit("\n", 1)[1])["図の候補"], ctx["candidates"])
            self.assertNotIn("metrics", ctx)
            with self.assertRaises(ValueError):
                request_tools._call(folder, ctx, "attach_figure", {"id": "../other.png"})
            view = request_tools._call(folder, ctx, "view_figure", {"id": "f2"})
            self.assertTrue(base64.b64decode(view["content"][0]["data"]).startswith(b"\x89PNG"))
            request_tools._call(folder, ctx, "attach_figure", {"id": "f2"})
            return "比較例を示します。", "session", False

        self.turn.side_effect = select
        self.preview()
        self.press()
        self.wait_for_exit()
        self.poll()
        self.poll(recover=True)
        self.client.files_upload_v2.assert_called_once()
        self.assert_upload(".png", b"\x89PNG")
        run = threadstate.get(self.run_key)["experiment"]
        self.assertEqual(run["artifact"]["name"], "b")
        self.assertNotIn("figure", run)
        self.assertNotIn("previews", run)

    def test_uncertain_plot_upload_keeps_the_text_and_is_not_retried(self):
        self.client.files_upload_v2.side_effect = TimeoutError
        with self.assertLogs(experiments.log, level="ERROR"):
            self.finish_with_plot()
        self.client.files_upload_v2.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[1:3], ("C1", "200.2"))
        self.assertIn("81%から90%", self.post.call_args.args[3])
        self.assertIn("図の添付を確認できませんでした", self.post.call_args.args[3])
        self.assertNotIn("figure", threadstate.get(self.run_key)["experiment"])

    def test_cancel_and_old_confirmation_cannot_start(self):
        self.preview()
        self.press(dismiss=True)
        self.press()
        self.preview()
        cards = threadstate.get(self.key)["experiment_cards"]
        cards["U1"]["values"]["at"] = 0
        threadstate.update(self.key, experiment_cards=cards)
        self.press()
        self.assert_not_started()

    def test_revised_card_uses_new_details_and_only_launches_the_new_command_once(self):
        self.preview(question="元の条件")
        self.preview(title="条件を変更", question="新しい条件", command="python sum.py 6")
        self.client.chat_postMessage.assert_called_once()
        self.client.chat_update.assert_called_once()
        revised = self.client.chat_update.call_args.kwargs
        self.assertEqual((revised["ts"], revised["text"]), ("200.1", "条件を変更"))
        token = revised["blocks"][-1]["elements"][0]["value"]
        self.press()
        self.press(dismiss=True)
        self.press(details=True)
        self.assert_not_started()
        self.client.chat_postEphemeral.assert_not_called()
        self.press(nonce=token, details=True)
        details = self.client.chat_postEphemeral.call_args.kwargs["text"]
        self.assertIn("新しい条件", details)
        self.assertIn("sum.py 6", details)
        self.press(nonce=token)
        self.press(nonce=token)
        self.wait_for_exit()
        self.assert_parent(2, "▶︎条件を変更")
        self.assertEqual((self.work / "started.txt").read_text(), "6\n")

    def test_revision_keeps_another_owners_pending_experiment(self):
        self.preview()
        self.preview(owner="U2")
        self.preview(title="新しい条件")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertEqual(self.client.chat_update.call_args.kwargs["ts"], "200.1")
        self.press(owner="U2", dismiss=True)
        self.assertEqual(self.client.chat_update.call_args.kwargs["ts"], "200.2")
        self.assertEqual(list(threadstate.get(self.key)["experiment_cards"]), ["U1"])

    def test_unconfirmed_update_disables_both_versions_and_the_next_edit_reuses_the_card(self):
        self.preview()
        self.client.chat_update.side_effect = [TimeoutError(), {"ts": "200.9"}, {"ts": "200.1"}]
        for _ in range(2):
            with self.assertLogs(controls.log), self.assertRaises(controls.CardDeliveryError):
                self.preview(command="python sum.py 6")
            token = self.client.chat_update.call_args.kwargs["blocks"][-1]["elements"][0]["value"]
            self.press()
            self.press(nonce=token)
            self.assert_not_started()
        self.preview()
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual([call.kwargs["ts"] for call in self.client.chat_update.call_args_list], ["200.1"] * 3)

    def test_deleted_legacy_card_is_replaced_only_after_slack_confirms_it_is_missing(self):
        old = dict(owner="U1", channel="C1", card="100.2", id="old")
        threadstate.update(self.key, experiment_card=old)
        self.client.chat_update.side_effect = SlackApiError("deleted", {"error": "message_not_found"})
        self.preview()
        self.assertEqual(self.client.chat_update.call_args.kwargs["ts"], "100.2")
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual(threadstate.get(self.key)["experiment_cards"]["U1"]["ts"], "200.1")

    def test_file_changed_after_preview(self):
        self.preview()
        self.script.write_text("print(99)\n")
        self.press()
        self.assert_not_started()
        self.assertIn("実行ファイル", self.client.chat_update.call_args.kwargs["text"])

    def test_existing_output_is_not_reported_as_a_new_experiment(self):
        self.preview()
        token = threadstate.get(self.key)["experiment_cards"]["U1"]["token"]
        folder = self.root / "experiments" / token
        folder.mkdir(parents=True)
        (folder / "runner.lock").touch()
        (folder / "returncode").write_text("0\n")
        (folder / "output.log").write_text("previous run")
        self.press()
        self.poll(recover=True)
        self.assertFalse((self.work / "started.txt").exists())
        self.turn.assert_not_called()
        self.post.assert_not_called()
        self.assertIn("開始していません", self.client.chat_update.call_args.kwargs["text"])

    def test_script_replaced_during_slack_request_never_starts(self):
        def replace_script(**kwargs):
            if "thread_ts" not in kwargs:
                self.script.write_text("print('changed')\n")
            return {"ts": f"200.{self.client.chat_postMessage.call_count}"}

        self.preview()
        self.client.chat_postMessage.side_effect = replace_script
        self.press()
        self.assertIn("changed", self.script.read_text())
        self.assertFalse((self.root / "experiments").exists())
        self.assertIn("実行ファイル", self.client.chat_update.call_args.kwargs["text"])

    def test_busy_card_keeps_the_same_buttons_and_needs_a_fresh_click(self):
        self.preview(2, estimated_seconds=600)
        original = self.client.chat_postMessage.call_args.kwargs
        self.idle.side_effect = gpu.Busy(self.idle.return_value.uuid, "使用中")
        self.press(action_ts="201.1")
        self.assert_not_started()
        update = self.client.chat_update.call_args.kwargs
        self.assertEqual((update["channel"], update["ts"]), ("C1", "200.1"))
        self.assertEqual(update["blocks"][-1], original["blocks"][-1])
        self.assertIn("もう一度「開始」", update["text"])
        self.assertNotIn("終了見込み", update["text"])
        self.assertNotIn("sum.py", update["text"])
        self.idle.side_effect = None
        self.poll(recover=True)
        self.press(action_ts="201.1")
        self.press(action_ts="201.0")
        self.press(action_ts="202.0", owner="U2")
        self.press(details=True)
        self.client.chat_postEphemeral.assert_called_once()
        self.assert_not_started()
        self.client.chat_postMessage.assert_called_once()
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda t: self.press(action_ts=t), ["202.1", "202.2"]))
        self.wait_for_exit()
        self.assertEqual((self.work / "started.txt").read_text(), "5\n")
        self.assert_parent(2, "▶︎合計を確認")
        self.assertIn("終了見込み", self.client.chat_update.call_args.kwargs["text"])
        self.assertFalse(threadstate.get(self.key)["experiment_cards"])

    def test_gpu_becomes_busy_while_parent_message_is_posted(self):
        device = self.idle.return_value
        self.idle.side_effect = [device, device, gpu.Busy(device.uuid, "使用中")]
        self.preview(2, estimated_seconds=600)
        self.press()
        self.assertEqual(self.idle.call_args_list, [mock.call(2)] * 3)
        self.assert_not_started()
        self.assertIn("使用中", self.client.chat_update.call_args.kwargs["text"])
        self.assertNotIn("終了見込み", self.client.chat_update.call_args.kwargs["text"])
        self.assert_parent(2, "▶︎合計を確認")
        self.idle.side_effect = None
        self.press()
        self.wait_for_exit()
        self.assert_parent(2, "▶︎合計を確認")
        self.assertEqual(self.idle.call_args_list, [mock.call(2)] * 5)
        self.assertIn("/p2002|", self.client.chat_update.call_args.kwargs["text"])
        self.assertEqual((self.work / "started.txt").read_text(), "5\n")

    def test_missing_parent_on_retry_does_not_create_another_thread_or_start(self):
        device = self.idle.return_value
        self.idle.side_effect = [device, device, gpu.Busy(device.uuid, "使用中")]
        self.preview(2)
        self.press()
        self.idle.side_effect = None
        self.client.chat_getPermalink.side_effect = SlackApiError("deleted", {"error": "message_not_found"})
        self.press()
        self.assert_parent(2, "▶︎合計を確認")
        self.assert_not_started()
        self.assertFalse(threadstate.get(self.key)["experiment_cards"])

    def test_busy_does_not_extend_ttl_and_dismiss_still_works(self):
        self.preview(2)
        created = threadstate.get(self.key)["experiment_cards"]["U1"]["values"]["at"]
        self.idle.side_effect = gpu.Busy(self.idle.return_value.uuid, "使用中")
        with mock.patch.object(experiments.time, "time", return_value=created + 3500):
            self.press()
        with mock.patch.object(experiments.time, "time", return_value=created + 3601):
            self.press()
        self.assertIn("1時間", self.client.chat_update.call_args.kwargs["text"])
        self.assertFalse(threadstate.get(self.key)["experiment_cards"])
        self.idle.side_effect = None
        self.preview(2)
        self.idle.side_effect = gpu.Busy(self.idle.return_value.uuid, "使用中")
        self.press()
        self.press(dismiss=True)
        self.idle.side_effect = None
        self.press()
        self.assert_not_started()
        self.assertFalse(threadstate.get(self.key)["experiment_cards"])

    def test_retry_checks_file_and_rejects_the_old_approval_after_changes(self):
        self.preview(2)
        self.idle.side_effect = gpu.Busy(self.idle.return_value.uuid, "使用中")
        self.press()
        self.idle.side_effect = None
        self.script.write_text("print(99)\n")
        self.press()
        self.assertIn("実行ファイル", self.client.chat_update.call_args.kwargs["text"])
        self.assertFalse(threadstate.get(self.key)["experiment_cards"])
        self.assert_not_started()

    def test_busy_or_replaced_gpu_blocks_start(self):
        for result in (ValueError("状態不明"), gpu.GPU("GPU-other", 2, "GPU 2 空き"), gpu.Busy("GPU-other", "使用中")):
            with self.subTest(result=result):
                self.idle.reset_mock()
                self.idle.side_effect = [self.idle.return_value, result]
                self.preview(2)
                self.press()
                self.assertEqual(self.idle.call_args_list, [mock.call(2), mock.call(2)])
                self.assert_not_started()
                self.assertIn("開始していません", self.client.chat_update.call_args.kwargs["text"])
                self.assertFalse(threadstate.get(self.key)["experiment_cards"])

    def test_another_run_already_reserved_the_same_gpu(self):
        self.preview(2)
        threadstate.update("C1:100.2", experiment={"uuid": self.idle.return_value.uuid, "phase": "starting"})
        self.press()
        self.assertNotIn(self.key, threadstate.experiments())
        self.assertIn("使用中", self.client.chat_update.call_args.kwargs["text"])
        self.assertFalse((self.root / "experiments").exists())
        self.assertIn("U1", threadstate.get(self.key)["experiment_cards"])
        self.info["is_member"] = False
        self.press()
        self.assertFalse(threadstate.get(self.key)["experiment_cards"])
        self.assertFalse((self.root / "experiments").exists())

    def test_recheck_channel_membership_before_start(self):
        self.preview()
        self.info["is_member"] = False
        self.press()
        self.assert_not_started()

    def test_completed_run_is_reported_once_and_next_confirmation_creates_a_thread(self):
        def analyze(client, channel, thread, prompt, resume, model, profile, on_event, env, continues):
            directory = profile.request_dir
            context = json.loads((directory / "context.json").read_text())
            proposal = {"title": "範囲を変更", "command": "python sum.py 6", "gpu_index": -1}
            request_tools._call(directory, context, "propose_experiment", proposal)
            return "合計は10です。", "report-session", False

        sessions.save(self.key, "manual-session")
        self.turn.side_effect = analyze
        self.preview()
        self.press()
        folder = self.wait_for_exit()
        self.poll(recover=True)
        self.poll()
        self.turn.assert_called_once()
        _, _, _, prompt, resume, model, profile, _, env, continues = self.turn.call_args.args
        self.assertIn("sum = 10", prompt)
        self.assertNotIn(figures.instructions(), profile.prompt)
        self.assertNotIn("attach_figure", prompt)
        self.assertEqual((resume, model, profile.effort, continues), (None, "opus", "high", 0))
        self.assertEqual(env["AGENT_THREAD"], f"experiment:{folder.name}")
        self.assertTrue({"Bash", "Edit", "Write"}.issubset(json.loads(profile.settings)["permissions"]["deny"]))
        self.assertEqual(sessions.get(self.key), "manual-session")
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[1:3], ("C1", "200.2"))
        self.assertEqual("合計は10です。", self.post.call_args.args[3])
        usage = json.loads((self.root / "usage.jsonl").read_text())
        self.assertEqual(self.post.call_args.kwargs["reply_id"], usage["reply_id"])
        self.assertNotIn("sum.py", str(self.client.chat_postMessage.call_args))
        self.press(details=True)
        self.assertIn("-E -s sum.py 6", self.client.chat_postEphemeral.call_args.kwargs["text"])
        self.assertEqual((self.work / "started.txt").read_text(), "5\n")
        self.turn.side_effect = None
        self.press()
        new_key = "C1:200.4"
        self.assertTrue(sessions.is_registered(new_key))
        self.assertNotEqual(folder, self.wait_for_exit(new_key))
        self.assert_parent(4, "▶︎範囲を変更")
        self.poll()
        self.assertEqual(self.post.call_args.args[1:3], ("C1", "200.4"))
        self.assertEqual((self.work / "started.txt").read_text(), "5\n6\n")
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["id"], folder.name)

    def test_report_usage_and_next_proposal_follow_the_experiment_thread_at_exit(self):
        self.script.write_text(
            "import time\nfrom pathlib import Path\n"
            "for _ in range(500):\n"
            "    if Path('finish').exists(): break\n"
            "    time.sleep(0.01)\n"
        )
        self.preview()
        self.press()
        try:
            threadstate.update(self.key, model="haiku", effort="low")
            threadstate.update(self.run_key, model="astra", effort="medium")
        finally:
            (self.work / "finish").touch()
        self.wait_for_exit()
        queue = []
        experiments.poll(self.client, self.turn, self.post, lambda fn, *args: queue.append((fn, args)))
        threadstate.update(self.run_key, model="sonnet", effort="high")
        proposal = {"title": "再測定", "command": "python sum.py 6", "gpu_index": -1}
        with mock.patch.object(request_tools, "read_requests", return_value=[
            {"name": "propose_experiment", "arguments": proposal}
        ]):
            (finish, args), = queue
            finish(*args)
        self.turn.assert_called_once()
        model, profile = self.turn.call_args.args[5:7]
        self.assertEqual((model, profile.effort), ("astra", "medium"))
        usage = json.loads((self.root / "usage.jsonl").read_text())
        self.assertEqual((usage["model"], usage["effort"]), (config.MODELS["astra"]["id"], "medium"))
        self.assertIn("Astra", self.post.call_args.kwargs["footer"])
        state = threadstate.get(self.run_key)
        self.assertEqual((state["model"], state["effort"]), ("sonnet", "high"))
        original = state["experiment"]
        self.assertEqual((original["model"], original["effort"]), ("opus", "high"))
        next_run = state["experiment_cards"]["U1"]["values"]
        self.assertEqual((next_run["model"], next_run["effort"]), ("astra", "medium"))

    def test_failed_analysis_keeps_its_usage_and_reply_id_without_rerunning_the_experiment(self):
        self.turn.side_effect = FileNotFoundError("private")
        self.preview()
        self.press()
        self.wait_for_exit()
        self.poll()
        self.poll()
        self.post.assert_called_once()
        self.assertIn("自動分析に失敗", self.post.call_args.args[3])
        record = json.loads((self.root / "usage.jsonl").read_text())
        self.assertEqual(record["reply_id"], self.post.call_args.kwargs["reply_id"])
        self.assertTrue(record["experiment"])
        self.assertEqual((record["success"], record["failure"], record["total_tokens"]), (False, "unavailable", None))
        self.assertNotIn("private", str(record))
        self.assertEqual((self.work / "started.txt").read_text(), "5\n")

    def test_invalid_proposal_preserves_the_analysis_and_its_usage(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        with mock.patch.object(request_tools, "read_requests", side_effect=ValueError):
            self.poll()
        self.assertIn("分析結果", self.post.call_args.args[3])
        record = json.loads((self.root / "usage.jsonl").read_text())
        self.assertEqual(self.post.call_args.kwargs["reply_id"], record["reply_id"])
        self.assertTrue(record["success"])

    def test_running_process_is_not_analyzed_or_replaced(self):
        self.script.write_text(
            "from pathlib import Path\n"
            "import time\n"
            "for _ in range(300):\n"
            "    if Path('finish').exists(): break\n"
            "    time.sleep(0.01)\n"
            "raise SystemExit(7)\n"
        )
        self.preview()
        self.press()
        try:
            self.poll(recover=True)
            self.turn.assert_not_called()
            self.post.assert_not_called()
            with self.assertRaises(ValueError):
                self.preview(key=self.run_key)
        finally:
            (self.work / "finish").touch()
            self.wait_for_exit(code=7)
        self.poll()
        self.assertEqual(self.post.call_args.args[3], "実験に失敗しました。\n分析結果")
        with closing(sqlite3.connect(self.work / "EXPERIMENTS.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT exit_code FROM experiments").fetchone(), (7,))

    def test_lost_exit_record_is_reported_without_rerunning(self):
        self.preview()
        self.press()
        folder = self.wait_for_exit()
        (folder / "returncode").rename(folder / "returncode.tmp")
        self.poll(recover=True)
        self.poll(recover=True)
        self.turn.assert_not_called()
        self.post.assert_called_once()
        self.assertIn("確認できません", self.post.call_args.args[3])
        self.assertEqual((self.work / "started.txt").read_text(), "5\n")

    def test_one_broken_record_does_not_interrupt_recovery_or_repeat_submissions(self):
        report = {"text": "結果"}
        for key in ("C1:1.1", "C1:2.2", "C1:3.3"):
            run = {"phase": "sending", "report": report} if key != "C1:2.2" else {"phase": "retry"}
            threadstate.update(key, experiment=run)
        submit = mock.Mock()
        with self.assertLogs(experiments.log, level="ERROR"):
            experiments.poll(self.client, self.turn, self.post, submit, recover=True)
            experiments.poll(self.client, self.turn, self.post, submit)
        self.assertEqual([call.args[2] for call in submit.call_args_list], ["C1:1.1", "C1:3.3"])

    def test_retry_before_recording_rechecks_the_exit_status(self):
        self.preview()
        self.press()
        folder = self.wait_for_exit()
        self.client.conversations_info.side_effect = TimeoutError
        self.poll()
        self.client.conversations_info.side_effect = None
        (folder / "returncode").write_text("7\n")
        with self.assertLogs(experiments.log, level="ERROR"):
            self.retry_delivery()
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "unconfirmed")
        self.turn.assert_not_called()
        self.post.assert_not_called()
        self.assertEqual((self.work / "started.txt").read_text(), "5\n")

    def test_recover_a_temporary_slack_failure_before_writing_results(self):
        self.preview()
        self.press()
        threadstate.update(self.run_key, effort="medium")
        self.wait_for_exit()
        self.client.conversations_info.side_effect = TimeoutError
        self.poll()
        run = threadstate.get(self.run_key)["experiment"]
        self.assertEqual(run["phase"], "retry")
        threadstate.update(self.run_key, model="sol", effort="high")
        self.client.conversations_info.side_effect = None
        with mock.patch.object(experiments.time, "time", return_value=run["retry_at"] + 1):
            self.poll()
        self.post.assert_called_once()
        self.turn.assert_called_once()
        self.assertEqual((self.turn.call_args.args[5], self.turn.call_args.args[6].effort), ("opus", "medium"))
        self.assertEqual((self.work / "started.txt").read_text(), "5\n")

    def test_replaced_log_is_never_given_to_the_model(self):
        self.preview()
        self.press()
        folder = self.wait_for_exit()
        (folder / "output.log").rename(folder / "original")
        (folder / "output.log").symlink_to(self.script)
        with self.assertLogs(experiments.log, level="ERROR"):
            self.poll()
        self.turn.assert_not_called()
        self.assertIn("自動分析を保留", self.post.call_args.args[3])

    def test_revocation_during_analysis_prevents_delivery(self):
        def revoke(*args):
            config.ALLOWED_USER_IDS.remove("U1")
            return "分析結果", None, False

        self.preview()
        self.press()
        self.wait_for_exit()
        self.turn.side_effect = revoke
        with self.assertLogs(experiments.log, level="ERROR"):
            self.poll()
        self.turn.assert_called_once()
        self.post.assert_not_called()
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "unconfirmed")

    def retry_delivery(self):
        run = threadstate.get(self.run_key)["experiment"]
        self.assertEqual(run["phase"], "retry")
        with mock.patch.object(experiments.time, "time", return_value=run["retry_at"] + 1):
            self.poll(recover=True)
            self.poll()

    def test_preflight_outage_recovers_the_saved_answer_and_next_card_without_running_again(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        next_run = {"title": "もう一度比較", "command": "python sum.py 6", "gpu_index": -1}
        self.client.conversations_info.side_effect = [{"channel": self.info}, TimeoutError()]
        with mock.patch.object(request_tools, "read_requests", return_value=[
            {"name": "propose_experiment", "arguments": next_run}
        ]):
            self.poll()
        saved = threadstate.get(self.run_key)["experiment"]["report"]
        self.assertEqual(saved["text"], "分析結果")
        self.assertNotIn("receipt", saved)
        self.post.assert_not_called()
        self.client.conversations_info.side_effect = TimeoutError()
        for _ in range(4):
            self.retry_delivery()
        self.client.conversations_info.side_effect = None
        self.retry_delivery()
        self.poll(recover=True)
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[1:], ("C1", "200.2", saved["text"]))
        for field in ("footer", "reply_id"):
            self.assertEqual(self.post.call_args.kwargs[field], saved[field])
        self.assertEqual(self.client.chat_postMessage.call_count, 3)
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["text"], next_run["title"])
        self.turn.assert_called_once()
        self.assertEqual((self.work / "started.txt").read_text(), "5\n")
        self.assertNotIn("report", threadstate.get(self.run_key)["experiment"])

    def test_resume_unsent_report_after_restart_rechecks_access(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        self.client.conversations_info.side_effect = [{"channel": self.info}, KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.poll()
        self.client.conversations_info.side_effect = None
        self.info["is_member"] = False
        with self.assertLogs(experiments.log, "ERROR"):
            self.poll(recover=True)
        self.turn.assert_called_once()
        self.post.assert_not_called()
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "unconfirmed")

    def test_report_retry_only_sends_the_remaining_chunks(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        head = "あ" * config.SLACK_CHUNK
        self.turn.return_value = (head + "残り", None, False)
        self.post.side_effect = ["201.1", SlackApiError("limit", {"error": "ratelimited"}), "201.2"]
        self.poll()
        self.client.chat_update.assert_called_once()
        self.retry_delivery()
        self.assertIn("/p2011|結果を見る>", self.client.chat_update.call_args.kwargs["text"])
        first, rejected, last = self.post.call_args_list
        self.assertEqual([c.args[3] for c in (first, rejected, last)], [head, "残り", "残り"])
        self.assertNotIn("footer", first.kwargs)
        self.assertEqual(rejected.kwargs["reply_id"], last.kwargs["reply_id"])
        self.assertNotEqual(first.kwargs["metadata"], last.kwargs["metadata"])
        self.turn.assert_called_once()
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "sent")

    def test_restart_recognizes_own_report_in_same_thread_and_restores_ratings(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        self.post.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.poll()
        metadata = self.post.call_args.kwargs["metadata"]
        self.client.auth_test.return_value = {"bot_id": "B1"}
        message = {"ts": "300.1", "thread_ts": "200.2", "bot_id": "B1", "channel": "C1",
                   "metadata": metadata, "blocks": [{"type": "context_actions"}]}
        wrong = [message | {"ts": "299.1"} | change for change in (
            {"thread_ts": "100.1"}, {"channel": "C2"}, {"bot_id": "B2"}, {"metadata": {}},
            {"bot_id": None, "user": "U1"}, {"hidden": True})]
        self.client.conversations_replies.side_effect = [
            {"messages": wrong, "response_metadata": {"next_cursor": "page2"}},
            {"messages": [message]},
        ]
        with mock.patch("src.ratings.register") as register:
            self.poll(recover=True)
            self.poll(recover=True)
            register.assert_called_once_with("C1", "200.2", "300.1", self.post.call_args.kwargs["reply_id"])
        self.assertEqual(self.client.conversations_replies.call_args.kwargs["cursor"], "page2")
        self.assertIn("/p3001|結果を見る>", self.client.chat_update.call_args.kwargs["text"])
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "sent")
        self.turn.assert_called_once()
        self.post.assert_called_once()

    def test_timeout_rechecks_receipt_but_missing_history_never_triggers_another_post(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        self.post.side_effect = TimeoutError()
        self.client.auth_test.return_value = {"bot_id": "B1"}
        self.client.conversations_replies.side_effect = TimeoutError()
        self.poll()
        self.client.conversations_replies.side_effect = None
        self.client.conversations_replies.return_value = {"messages": [
            {"bot_id": "B1", "thread_ts": "200.2", "ts": "300.1", "text": "分析結果"}
        ]}
        with self.assertLogs(experiments.log, "ERROR"):
            for _ in range(4):
                self.retry_delivery()
        self.client.chat_update.assert_called_once()
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "unconfirmed")
        self.post.assert_called_once()
        self.turn.assert_called_once()

    def test_post_retry_after_a_successful_figure_does_not_upload_it_again(self):
        self.post.side_effect = [SlackApiError("limit", {"error": "rate_limited"}), "201.1"]
        self.finish_with_plot()
        self.retry_delivery()
        self.client.files_upload_v2.assert_called_once()
        self.turn.assert_called_once()
        self.assertEqual(self.post.call_count, 2)
        self.assertIn("figure", threadstate.get(self.run_key)["experiment"])

    def test_recover_unsent_figure_and_text_after_rejected_connection(self):
        self.client.files_upload_v2.side_effect = [ConnectionRefusedError(), {"ok": True, "files": [{"id": "F1"}]}]
        self.finish_with_plot()
        self.post.assert_not_called()
        self.retry_delivery()
        first, second = self.client.files_upload_v2.call_args_list
        self.assertEqual(first.kwargs["file"], second.kwargs["file"])
        self.turn.assert_called_once()
        self.post.assert_called_once()
        self.assertNotIn("図の添付を確認できませんでした", self.post.call_args.args[3])
        self.assertIn("figure", threadstate.get(self.run_key)["experiment"])

    def test_refused_connection_can_retry_without_a_receipt_check(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        self.post.side_effect = [ConnectionRefusedError(), "201.1"]
        self.poll()
        self.retry_delivery()
        self.client.conversations_replies.assert_not_called()
        self.turn.assert_called_once()
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "sent")

    def test_failed_post_is_not_retried_after_restart(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        self.post.side_effect = TimeoutError
        with self.assertLogs(experiments.log, level="ERROR"):
            self.poll()
        self.poll(recover=True)
        self.turn.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "unconfirmed")

    def interrupt_analysis(self):
        self.script.write_text(self.script.read_text() + """print('METRIC {"name":"sum","value":10,"unit":"1"}')\n""")
        self.preview()
        self.press()
        folder = self.wait_for_exit()
        self.turn.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.poll()
        self.turn.reset_mock(side_effect=True)
        self.post.assert_not_called()
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "reporting")
        return folder

    def test_interrupted_analysis_rereads_verified_measurements_and_delivers_once(self):
        self.interrupt_analysis()
        threadstate.update(self.run_key, model="astra", effort="medium")
        ledger = self.work / "EXPERIMENTS.sqlite3"
        before = ledger.read_bytes()
        self.poll(recover=True)
        self.poll(recover=True)
        self.turn.assert_called_once()
        prompt = self.turn.call_args.args[3]
        self.assertEqual((self.turn.call_args.args[5], self.turn.call_args.args[6].effort), ("opus", "high"))
        self.assertIn("sum = 10", prompt)
        self.assertIn('"first_max_line": 2', prompt)
        self.assertEqual(before, ledger.read_bytes())
        self.assertEqual((self.work / "started.txt").read_text(), "5\n")
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[3], "分析結果")
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "sent")

    def test_interruption_between_notebook_commit_and_analysis_keeps_the_measurements(self):
        self.interrupt_analysis()
        run = threadstate.get(self.run_key)["experiment"]
        threadstate.update(self.run_key, experiment={**run, "phase": "recording"})
        self.poll(recover=True)
        self.turn.assert_called_once()
        self.assertIn('"first_max_line": 2', self.turn.call_args.args[3])
        self.post.assert_called_once()

    def test_analysis_does_not_resume_if_log_no_longer_matches_the_notebook(self):
        folder = self.interrupt_analysis()
        (folder / "output.log").write_text("別の内容")
        with self.assertLogs(experiments.log, level="ERROR"):
            self.poll(recover=True)
        self.turn.assert_not_called()
        self.post.assert_not_called()
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "unconfirmed")

    def test_analysis_does_not_resume_if_exit_status_changed(self):
        folder = self.interrupt_analysis()
        (folder / "returncode").write_text("7\n")
        with self.assertLogs(experiments.log, level="ERROR"):
            self.poll(recover=True)
        self.turn.assert_not_called()
        self.post.assert_not_called()
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "unconfirmed")

    def test_a_second_analysis_interruption_never_starts_a_third_attempt(self):
        self.interrupt_analysis()
        self.turn.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.poll(recover=True)
        self.poll(recover=True)
        self.turn.assert_called_once()
        self.post.assert_not_called()
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "unconfirmed")

    def test_sending_interruption_never_repeats_analysis_or_delivery(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        self.post.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.poll()
        self.poll(recover=True)
        self.turn.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "unconfirmed")

    def test_incomplete_exit_record_never_resumes_analysis_or_delivery(self):
        self.preview()
        self.press()
        self.wait_for_exit()
        run = threadstate.get(self.run_key)["experiment"]
        for phase in ("reporting", "sending"):
            with self.subTest(phase=phase):
                threadstate.update(self.run_key, experiment={**run, "phase": phase})
                self.poll(recover=True)
                self.poll()
                self.assertEqual(threadstate.get(self.run_key)["experiment"]["phase"], "unconfirmed")
                self.turn.assert_not_called()
                self.post.assert_not_called()
