"""一時作業場に置いた短い CPU 処理を、開始確認から終了報告まで通す。"""

import io
import json
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from unittest import mock

from PIL import Image
from slack_sdk.errors import SlackApiError

from bot_case import config, install_venv, require_local_socket
from src import controls, experiment_records, experiment_runner, experiments, figures, gpu
from src import memory, model_updates, profiles, registry, reply_records, request_tools, sessions
from src import threadstate
from src.experiment_history import History


class ExperimentTest(unittest.TestCase):
    key = "C1:100.1"
    run_key = "C1:200.2"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = self.root / "work"
        self.work.mkdir()
        self.notebook = self.work / "EXPERIMENTS.sqlite3"
        self.script = self.work / "sum.py"
        self.script.write_text(
            "import sys\n"
            "with open('started.txt', 'a') as f: print(sys.argv[1], file=f)\n"
            "print('sum =', sum(range(int(sys.argv[1]))))\n"
        )
        channels = self.root / "channels.toml"
        channels.write_text(f'lab = {{profile = "research", work_dir = "{self.work}"}}\n')
        self.enterContext(mock.patch.object(profiles, "CHANNELS_FILE", channels))
        self.enterContext(mock.patch.object(threadstate, "THREADS_FILE", self.root / "threads.sqlite3"))
        self.enterContext(threadstate.running())
        self.enterContext(mock.patch.multiple(config, ALLOWED_USER_IDS={"U1", "U2"}, CLI_ENV={"LANG": "C.UTF-8"}))
        self.info = {"id": "C1", "name": "lab", "is_member": True, "is_ext_shared": False}
        self.scope = controls.scope(profiles.from_info(self.info))
        self.client = mock.Mock(spec=["chat_postMessage", "chat_postEphemeral", "chat_update", "chat_getPermalink",
                                      "conversations_info", "conversations_replies", "conversations_history",
                                      "auth_test", "files_upload_v2"])
        self.client.files_upload_v2.return_value = {"ok": True, "files": [{"id": "F1"}]}
        self.client.conversations_info.return_value = {"channel": self.info}
        self.client.chat_postMessage.side_effect = lambda **kw: {"ts": f"200.{self.client.chat_postMessage.call_count}"}
        self.client.chat_update.side_effect = lambda channel, ts, **kw: {"ok": True, "channel": channel, "ts": ts}
        self.client.chat_getPermalink.side_effect = lambda channel, message_ts: {
            "permalink": f"https://example.invalid/archives/{channel}/p{message_ts.replace('.', '')}"
        }
        self.idle = self.enterContext(mock.patch.object(gpu, "idle_gpu"))
        self.idle.return_value = "GPU-00000000-0000-0000-0000-000000000001"
        # モデルが実際に資料や図を取得するときだけローカルソケットを開く。
        self.serve_reader = request_tools.serve_reader
        self.reader = self.enterContext(mock.patch.object(request_tools, "serve_reader", return_value=nullcontext()))
        self.turn = self.enterContext(mock.patch("src.isolated.run_once", return_value=("分析結果", "report-session", False)))
        self.post = self.enterContext(mock.patch("src.slack_delivery.post_reply", return_value="300.1"))

    def preview(self, index=-1, *, key=None, owner="U1", title="合計を確認", **extra):
        args = {"title": title, "command": "python sum.py 5", "gpu_index": index, **extra}
        experiments.preview(self.client, key or self.key, owner, "opus", "high", self.scope, args)

    def press(self, *, owner="U1", channel="C1", thread=None, ts=None, nonce=None, dismiss=False,
              action_ts=None):
        cards = [(i, call.kwargs) for i, call in enumerate(self.client.chat_postMessage.call_args_list, 1)
                 if call.kwargs.get("blocks") and call.kwargs["blocks"][-1]["type"] == "actions"]
        number, card = cards[-1]
        action = "experiment_dismiss" if dismiss else "experiment_start"
        button = next(b for b in card["blocks"][-1]["elements"] if b["action_id"] == action)
        key = sessions.thread_key(channel, thread or card["thread_ts"])
        experiments.respond(self.client, key, owner, ts or f"200.{number}",
                            {**button, "value": nonce or button["value"], "action_ts": action_ts})

    def current_run(self, key=None):
        return threadstate.get(key or self.run_key)["experiment"]

    def pending_cards(self):
        return threadstate.get(self.key)["experiment_cards"]

    def updated_card(self):
        return self.client.chat_update.call_args.kwargs

    def wait_for_exit(self, key=None, code=0):
        run = self.current_run(key)
        folder = self.root / "experiments" / run["id"]
        deadline = time.monotonic() + 5
        while experiment_runner.inspect_run(folder)[0] == "running" and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(experiment_runner.inspect_run(folder), ("finished", code))
        return folder

    def run_to_exit(self, **options):
        self.preview(**options)
        self.press()
        return self.wait_for_exit()

    @staticmethod
    def write_exit(folder, output):
        folder.mkdir(parents=True)
        (folder / "runner.lock").touch()
        (folder / "output.log").write_text(output)
        (folder / "returncode").write_text("0\n")

    def simulate_launch(self, output):
        """終了後の処理を試す場合は、子プロセスと同じ形式の記録を作る。"""
        def finish(folder, *_):
            self.write_exit(folder, output)

        self.launch = self.enterContext(mock.patch.object(experiment_runner, "launch", side_effect=finish))

    def simulate_exit(self, output="sum = 10\n", **options):
        self.simulate_launch(output)
        return self.run_to_exit(**options)

    @contextmanager
    def running_experiment(self, code=0):
        self.script.write_text(
            "import time\nfrom pathlib import Path\n"
            "for _ in range(500):\n"
            "    if Path('finish').exists(): break\n"
            "    time.sleep(0.01)\n"
            "else: raise SystemExit(1)\n"
            f"raise SystemExit({code})\n"
        )
        self.preview()
        self.press()
        try:
            yield
        finally:
            (self.work / "finish").touch()
            self.wait_for_exit(code=code)

    def poll(self, *, recover=False):
        experiments.poll(self.client, lambda fn, *args: fn(*args), recover=recover)

    def assert_report_model(self, model, effort):
        _, profile, usage, _ = self.turn.call_args.args
        self.assertEqual((usage.model, profile.effort), (config.MODELS[model]["id"], effort))

    def propose_next(self):
        proposal = {"title": "再測定", "command": "python sum.py 6", "gpu_index": -1}
        self.enterContext(mock.patch.object(request_tools, "read_requests", return_value=[
            {"name": "propose_experiment", "arguments": proposal}
        ]))

    def assert_not_started(self):
        self.assertFalse(threadstate.experiments())
        self.assertFalse((self.root / "experiments").exists())
        self.assertFalse((self.work / "started.txt").exists())

    def assert_started(self, number, expected):
        """実験名だけの親投稿と、そのスレッドに届いた1行の見込みを確認する。"""
        posts = self.client.chat_postMessage.call_args_list
        self.assertEqual(len(posts), number + 1)
        parent, estimate = (call.kwargs for call in posts[number - 1:])
        self.assertNotIn("thread_ts", parent)
        self.assertEqual(parent["text"], expected)
        self.assertEqual((estimate["channel"], estimate["thread_ts"]), ("C1", f"200.{number}"))
        self.assertRegex(estimate["text"], r"\A[^\r\n]+\Z")
        self.assertNotIn("{eta}", estimate["text"])
        self.assertNotIn("見込み", str(self.updated_card()))
        return estimate["text"]

    def test_report_estimate_uses_the_models_total_time_and_message(self):
        self.enterContext(mock.patch.object(config, "SCHEDULE_TIMEZONE", "UTC"))
        now = self.enterContext(mock.patch.object(time, "time", return_value=86340))  # 23:59
        estimate = experiments.experiment_run.report_estimate
        run = dict(started=now(), report_seconds=120, start_message="{eta}に結果を表で送るよ。")
        self.assertEqual(estimate(run), "01/02 00:01ごろに結果を表で送るよ。")
        now.return_value += 90
        self.assertEqual(estimate(run), "1分以内に結果を表で送るよ。")
        now.return_value += 30
        self.assertIsNone(estimate(run))
        self.assertEqual(estimate(dict(run, started=now())), "00:03ごろに結果を表で送るよ。")
        self.assertIsNone(estimate(dict(started=now(), estimated_seconds=190)))  # 旧カードは測定時間のみ

    def test_recent_timings_only_include_own_measurements_and_verified_reports(self):
        past = dict(owner="U1", channel="C1", scope=self.scope, title="合計を確認", command="python sum.py 5",
                    gpu_index=-1, started=100, ended=150, phase="sent", code=0, model="sol", effort="medium")
        threadstate.update("C1:99.1", experiment=dict(past, figure={"code": "描画用コード"}))
        threadstate.update("C1:230.1", experiment=dict(past, title="再測定", started=230, ended=250, gpu_index=2))
        threadstate.update("C1:98.1", experiment=dict(past, owner="U2"))
        threadstate.update("C1:97.1", experiment=dict(past, code=1))
        threadstate.update("C1:96.1", experiment=dict(past, scope="other"))
        threadstate.update("C2:95.1", experiment=dict(past, channel="C2"))

        record = dict(provider="claude", model="claude-opus-4-8", effort="high", duration_seconds=40,
                      experiment=True, success=True, channel="C1")
        with (self.root / "usage.jsonl").open("w") as log:
            for thread, ts, changes in [("99.1", "220.0", {}), ("230.1", "500.0", {"experiment": False}),
                                        ("230.1", "600.0", {"success": False})]:
                reply_records.register("C1", thread, ts, ts)
                print(json.dumps(record | changes | {"reply_id": ts}), file=log)
        timings = experiments.experiment_run.recent_timings("C1", "U1", self.scope)
        self.assertEqual(json.loads(timings), [
            dict(title="再測定", measurement_seconds=20, gpu_index=2, figure=False),
            dict(title="合計を確認", measurement_seconds=50, gpu_index=-1, figure=True,
                 report_seconds=120, model="claude-opus-4-8", effort="high"),
        ])

    def test_disabling_new_experiments_blocks_pending_cards_and_keeps_the_current_report(self):
        with self.running_experiment():
            self.preview(index=0, key="C1:101.1")
            self.idle.reset_mock()
            profiles.CHANNELS_FILE.write_text(
                f'lab = {{profile = "research", work_dir = "{self.work}", experiments = false}}\n')
            self.press()
            with self.assertRaisesRegex(ValueError, "開始が無効"):
                self.preview(index=0)
            self.idle.assert_not_called()
            self.assertEqual(list(threadstate.experiments()), [self.run_key])
        self.poll()
        self.post.assert_called_once()
        self.assertNotIn("propose_experiment", self.turn.call_args.args[0])

    def test_start_card_timeout_retries_only_the_display_while_running(self):
        update = self.client.chat_update
        update.side_effect = [TimeoutError(), {"ts": "200.1"}, {"ts": "200.1"}]
        with self.running_experiment():
            # 元カードの更新を待たず、新しいスレッドに見込みが届く。
            self.assert_started(2, "▶︎合計を確認")
            self.press()
            self.poll(recover=True)
            self.assertEqual(update.call_count, 1)
            due = self.current_run()["start_card"]["retry_at"]
            with mock.patch.object(experiments.time, "time", return_value=due + 1):
                self.poll(recover=True)
                self.poll()
            self.assertEqual(update.call_count, 2)
            self.assertEqual(update.call_args_list[0], update.call_args_list[1])
            self.assertEqual(self.client.chat_postMessage.call_count, 3)
            self.assertNotIn("start_card", self.current_run())
        self.poll()
        self.assertIn("結果を見る", update.call_args.kwargs["text"])
        self.post.assert_called_once()

    def test_estimate_timeout_never_reposts_or_interrupts_the_report(self):
        self.client.chat_postMessage.side_effect = [{"ts": "200.1"}, {"ts": "200.2"}, TimeoutError()]
        with self.running_experiment():
            self.press()
            self.poll(recover=True)
            self.poll()
            self.assert_started(2, "▶︎合計を確認")
        self.poll(recover=True)
        self.poll()
        self.assertEqual(self.client.chat_postMessage.call_count, 3)
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[1:3], ("C1", "200.2"))
        self.assertIn("結果を見る", self.updated_card()["text"])

    def test_rate_limited_estimate_retries_the_reply_without_restarting(self):
        posts = self.client.chat_postMessage
        posts.side_effect = [{"ts": "200.1"}, {"ts": "200.2"},
                             SlackApiError("limit", {"error": "ratelimited"}), {"ts": "200.3"}]
        with (mock.patch.object(experiment_runner, "launch", wraps=experiment_runner.launch) as launch,
              self.running_experiment()):
            self.client.chat_update.assert_called_once()
            self.assertEqual(self.updated_card()["ts"], "200.1")
            self.assertIn("/p2002|▶︎合計を確認>", self.updated_card()["text"])
            self.press()
            self.poll(recover=True)
            self.assertEqual(posts.call_count, 3)
            due = self.current_run()["start_card"]["retry_at"]
            with mock.patch.object(experiments.time, "time", return_value=due + 1):
                self.poll(recover=True)
                self.poll()
            launch.assert_called_once()
            self.client.chat_update.assert_called_once()
            self.assertEqual(posts.call_count, 4)
            self.assertEqual(posts.call_args_list[2], posts.call_args_list[3])
            self.assertEqual(posts.call_args.kwargs["thread_ts"], "200.2")
            self.assertNotIn("start_card", self.current_run())
        self.poll()
        self.post.assert_called_once()

    def test_queued_start_card_retry_cannot_replace_a_result(self):
        self.client.chat_update.side_effect = [TimeoutError(), {"ts": "200.1"}]
        queued = mock.Mock()
        with self.running_experiment():
            due = self.current_run()["start_card"]["retry_at"]
            with mock.patch.object(experiments.time, "time", return_value=due + 1):
                experiments.poll(self.client, queued)
            queued.assert_called_once()
        self.poll()
        fn, *args = queued.call_args.args
        fn(*args)
        self.assertEqual(self.client.chat_update.call_count, 2)
        self.assertEqual(self.client.chat_postMessage.call_count, 3)
        self.assertIn("結果を見る", self.updated_card()["text"])

    def test_restart_during_result_card_update_retains_the_unsent_proposal(self):
        self.simulate_exit()
        self.client.chat_update.side_effect = KeyboardInterrupt
        self.propose_next()
        with self.assertRaises(KeyboardInterrupt):
            self.poll()
        self.client.chat_update.side_effect = lambda channel, ts, **kw: {"channel": channel, "ts": ts}
        self.poll(recover=True)
        self.poll(recover=True)
        self.turn.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(self.client.chat_postMessage.call_count, 4)
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["text"], "次の実験案\n再測定\nCPUのみ")
        self.assertNotIn("followup", self.current_run())

    def test_recovered_followup_cannot_replace_a_newer_proposal(self):
        self.simulate_exit()
        self.propose_next()
        with (mock.patch.object(self.client, "chat_update", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.poll()
        queued = mock.Mock()
        experiments.poll(self.client, queued, recover=True)
        self.preview(key=self.run_key, title="本人の新案")
        pending = threadstate.get(self.run_key)["experiment_cards"]
        fn, *args = queued.call_args.args
        fn(*args)
        self.poll(recover=True)
        self.assertEqual(threadstate.get(self.run_key)["experiment_cards"], pending)
        self.assertNotIn("followup", self.current_run())
        self.assertEqual(self.client.chat_postMessage.call_count, 4)
        self.post.assert_called_once()

    def test_revoked_memory_during_figure_check_stops_image_text_and_followup(self):
        report = dict(text="分析結果", image={"name": "plot"}, memory={"team": "T1"}, followup={"title": "再測定"})
        run = dict(id="demo", channel="C1", owner="U1", scope=self.scope, title="合計", phase="sending", report=report)

        def verify(*args):
            check.side_effect = PermissionError()
            return b"png"

        with mock.patch.object(memory, "check") as check, mock.patch.object(figures, "reviewed_png", side_effect=verify):
            experiments._deliver(self.client, self.run_key, run)
        self.client.files_upload_v2.assert_not_called()
        self.client.chat_postMessage.assert_not_called()
        self.post.assert_called_once()
        self.assertIn("古い分析の送信を止めました", self.post.call_args.args[3])
        self.assertNotIn("artifact", self.current_run())
        self.assertNotIn("followup", self.current_run())

    def test_access_revoked_after_report_stops_followup_and_error_notice(self):
        self.simulate_exit()
        estimate = self.assert_started(2, "▶︎合計を確認")
        self.assertEqual(estimate, "結果の報告見込み　まだ見積もれません。")

        def revoke(*args, **kwargs):
            config.ALLOWED_USER_IDS.remove("U1")
            return "300.1"

        self.post.side_effect = revoke
        self.propose_next()
        with self.assertLogs(experiments.log):
            self.poll()
        self.post.assert_called_once()
        self.assertEqual(self.client.chat_postMessage.call_count, 3)

    def test_preview_launch_and_notebook_use_the_same_argv(self):
        python = install_venv(self.work)
        expected = [str(python), "-E", "-s", "sum.py", "5", "--label", "test 1"]
        self.preview(command="python sum.py 5 --label 'test 1'")
        self.assertEqual(self.pending_cards()["U1"]["values"]["execution"], shlex.join(expected))
        self.assertNotIn("sum.py", str(self.client.chat_postMessage.call_args.kwargs))
        with mock.patch.object(experiment_runner, "launch", wraps=experiment_runner.launch) as launch:
            self.press()
        self.wait_for_exit()
        self.assertEqual(launch.call_args.args[2], expected)
        self.poll()
        with closing(sqlite3.connect(self.notebook)) as db:
            saved, = db.execute("SELECT command FROM experiments").fetchone()
        self.assertEqual(shlex.split(saved), expected)
        self.assertIn(saved, self.turn.call_args.args[0])

    def finish_with_plot(self, *, revise=False, revoke=False):
        self.require_reader()
        output = "".join("METRIC " + json.dumps(dict(name=name, value=value, unit=unit)) + "\n"
                         for ms, score in [(10, 81), (15, 84), (40, 90)]
                         for name, value, unit in [("latency", ms, "ms"), ("accuracy", score, "%")])
        # 実際に修正するときだけ描画し、ほかは画像の受け渡しと配信を確かめる。
        original = figures.draw
        self.drawn = []

        def draw(*args, **kwargs):
            if revise:
                png, digest = original(*args, **kwargs)
            else:
                buf = io.BytesIO()
                Image.new("RGB", (60, 30), "blue").save(buf, "PNG")
                png, digest = buf.getvalue(), figures.source_digest(args[0], args[1]["code"])
            if revoke:
                config.ALLOWED_USER_IDS.remove("U1")
            self.drawn.append(png)
            return png, digest

        def analyze(prompt, profile, usage, env):
            root = profile.request_dir
            ctx = json.loads((root / "context.json").read_text())

            def call(name, **args):
                return request_tools._call(root, ctx, name, args, env[request_tools.READER_KEY])

            code = ("ax = fig.subplots()\nax.scatter(metrics['m1']['values'], metrics['m2']['values'])"
                    "\nax.set(xlabel='Latency (ms)', ylabel='Accuracy (%)')")
            if revise:
                # 作図からは実験の作業場と Slack の認証情報が見えない。
                code = (f"import os\nassert not os.path.exists({str(self.script)!r})\n"
                        "assert 'SLACK_BOT_TOKEN' not in os.environ\n" + code)
            draft = code
            if revise:
                draft += ("\nprint('draft debug')"
                          "\nassert paper.contrast_ratio('black') == 21"
                          "\nax.plot([10,15],[81,84],color='blue',label='A')"
                          "\nax.errorbar([15,40],[84,90],yerr=1,fmt='-',color='blue',label='B')"
                          "\npaper.finalize_figure(fig, ax)")
            preview = call("render_figure", code=draft)
            if not preview["isError"]:
                selected = json.loads(preview["content"][0]["text"])["id"]
                if revise:
                    self.first = preview
                    self.last = call("render_figure", code=code + (
                        "\nax.set_xticks([10, 40], ['Fast', 'Slow'])"
                        "\npaper.finalize_figure(fig, ax)"
                        "\nassert all(t.get_fontsize() >= font_pt for t in ax.get_xticklabels())"
                    ))
                    self.stale = call("attach_figure", id=selected)
                    selected = json.loads(self.last["content"][0]["text"])["id"]
                call("attach_figure", id=selected)
            return "正解率は81%から90%に上がりました。", "report-session", False

        self.turn.side_effect = analyze
        self.simulate_exit(output, title="速度と精度を比較", question="正解率が90%に届くか")
        with mock.patch.object(figures, "draw", side_effect=draw):
            self.poll()
            self.poll(recover=True)

    def require_reader(self):
        require_local_socket(self.root)
        self.reader.side_effect = self.serve_reader

    def test_report_defaults_to_the_current_thread_and_keeps_the_notebook_factual(self):
        self.require_reader()
        self.client.auth_test.return_value = {"user_id": "UB", "bot_id": "BB"}
        self.client.conversations_history.return_value = {"messages": [
            dict(ts="90.1", bot_id="BB", text="別の実験から DOI:10.1234/test"),
        ]}
        self.client.conversations_replies.return_value = {"messages": [
            dict(ts="200.2", user="UB", bot_id="BB", text="▶︎合計を確認"),
            dict(ts="201.1", thread_ts="200.2", user="U1", text="合計の判定基準を12以上に変更します"),
            dict(ts="201.2", thread_ts="200.2", user="U1", text="途中の相談", edited={"ts": "203.2"}),
            dict(ts="203.1", thread_ts="200.2", user="U1", text="途中の相談"),
            dict(ts="203.3", thread_ts="200.2", user="U1", text="<@UB> 合計を確認して"),
        ]}
        responses = {}

        def analyze(prompt, profile, usage, env):
            root = profile.request_dir
            ctx = json.loads((root / "context.json").read_text())
            token = env[request_tools.READER_KEY]
            responses["other_channel"] = request_tools._call(root, ctx, "read_thread", {"thread": "C2:100.1"}, token)
            responses["thread"] = request_tools._call(root, ctx, "read_thread", {}, token)
            responses["timings"] = request_tools._call(root, ctx, "read_experiment_timings", {}, token)
            responses["guide"] = request_tools._call(root, ctx, "read_research_guide", {"topic": "literature-review"}, token)
            responses["papers"] = request_tools._call(root, ctx, "read_paper_history", {"scope": "channel"}, token)
            responses["prompt"] = profile.prompt
            with mock.patch.object(config, "ALLOWED_USER_IDS", {"U2"}):
                responses["revoked"] = request_tools._call(root, ctx, "read_thread", {}, token)
            return "合計は10です。", None, False

        self.turn.side_effect = analyze
        self.simulate_exit(question="合計は9以上か")
        threadstate.set_watch(self.run_key, "202.1", enabled=False)
        self.poll()
        self.assertTrue(responses["other_channel"]["isError"])
        self.assertTrue(responses["revoked"]["isError"])
        timing, = json.loads(responses["timings"]["content"][0]["text"])
        self.assertEqual(timing["title"], "合計を確認")
        self.assertNotIn("report_seconds", timing)  # 今回の報告はまだ投稿前。
        self.assertIn("literature-review", responses["prompt"])
        self.assertIn("research-evaluation", responses["prompt"])
        self.assertFalse(responses["guide"]["isError"])
        papers = json.loads(responses["papers"]["content"][0]["text"])
        self.assertEqual(papers["posts"][0]["ids"], ["doi:10.1234/test"])
        self.assertNotIn("別の実験から", str(papers))
        self.client.conversations_replies.assert_called_once_with(channel="C1", ts="200.2", limit=100)
        self.client.conversations_history.assert_called_once()  # 文献 ID の取得だけ
        result = json.loads(responses["thread"]["content"][0]["text"])
        self.assertEqual(result["thread_key"], self.run_key)
        self.assertIn("12以上", result["messages"][-2]["text"])
        self.assertIn("合計を確認して", result["messages"][-1]["text"])
        self.assertNotIn("途中の相談", str(result["messages"]))
        for path in (threadstate.THREADS_FILE, self.notebook):
            with self.subTest(db=path.name), closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertNotIn("12以上", "".join(db.iterdump()))

    def test_report_checks_past_measurements_and_uses_only_visible_discussion_in_this_research(self):
        self.require_reader()
        self.client.auth_test.return_value = {"user_id": "UB", "bot_id": "BB"}
        past = dict(id="older", channel="C1", owner="U2", scope=self.scope, title="候補数の比較",
                    question="精度はどう変わるか", command="python sum.py 3", digest="older-script",
                    gpu_index=-1, uuid=None, phase="sent", started=91, ended=95, code=0)
        folder = self.root / "experiments" / past["id"]
        self.write_exit(folder, 'METRIC {"name":"accuracy","value":83,"unit":"%"}\n'
                                'METRIC {"name":"user@example.org","value":13,"unit":"s"}\n')
        experiment_records.record(self.work, "C1:90.1", past, folder, code=0, finished=True)
        threadstate.update("C1:90.1", experiment=past)
        threadstate.update("C1:91.1", experiment=dict(past, scope="old"))
        threadstate.update("C1:92.1", experiment=dict(past, owner="removed"))
        threadstate.update("C2:93.1", experiment=dict(past, channel="C2"))
        threadstate.set_watch("C1:90.1", "93.1", enabled=False)
        threadstate.set_watch("C1:90.1", "94.1", enabled=True)
        self.client.conversations_history.return_value = {"messages": [
            dict(ts="90.1", user="U2", text="候補数の比較", reply_count=3),
            dict(ts="91.1", user="U1", text="以前の作業場の基準", reply_count=1),
        ]}
        self.client.conversations_replies.return_value = {"messages": [
            dict(ts="92.2", thread_ts="90.1", user="U1", text="基準は80% user@example.org"),
            dict(ts="93.2", thread_ts="90.1", user="U1", text="停止中の基準"),
            dict(ts="94.2", thread_ts="90.1", user="U2", text="本人用の基準", is_ephemeral=True),
        ]}
        results = {}

        def analyze(prompt, profile, usage, env):
            root = profile.request_dir
            ctx = json.loads((root / "context.json").read_text())

            def call(tool, **args):
                return request_tools._call(root, ctx, tool, args, env[request_tools.READER_KEY])

            results["guide"] = call("read_research_guide", topic="research-evaluation")
            results["notes"] = call("search_experiments", query="精度")
            results["past"] = call("read_metrics", thread_key="C1:90.1")
            results["current"] = call("read_metrics")
            results["search"] = call("search_slack", query="基準")
            results["thread"] = call("read_thread", thread="C1:90.1")
            for key in ("C1:91.1", "C1:92.1", "C2:93.1"):
                results[key] = call("read_metrics", thread_key=key)
            with mock.patch.dict(self.info, is_ext_shared=True):
                results["moved"] = call("search_experiments")
                results["shared"] = call("search_slack", query="基準")
            (folder / "output.log").write_text("記録の変更")
            results["mismatch"] = call("read_metrics", thread_key="C1:90.1")
            return "前回83%、今回90%です。", None, False

        def data(name):
            self.assertFalse(results[name]["isError"], name)
            return json.loads(results[name]["content"][0]["text"])

        self.turn.side_effect = analyze
        self.simulate_exit('METRIC {"name":"accuracy","value":90,"unit":"%"}\n', question="精度はどう変わるか")
        self.poll()
        self.assertFalse(results["guide"]["isError"])
        record = json.loads((self.root / "usage.jsonl").read_text().splitlines()[-1])
        self.assertEqual(record["guide_reads"][0]["skill"], "research-evaluation")
        self.assertEqual([row["thread_key"] for row in data("notes")["matches"]], ["C1:90.1"])
        self.assertEqual(data("past")["rows"][0]["value"], 83)
        self.assertEqual(data("past")["command"], past["command"])
        self.assertIn("incomplete", data("past"))
        self.assertNotIn("user@example.org", str(data("past")))
        self.assertEqual(data("current")["rows"][0]["value"], 90)
        for name, field in (("search", "matches"), ("thread", "messages")):
            post, = data(name)[field]
            self.assertEqual((post["user"], post["text"]), ("依頼者", "基準は80% ［省略］"))
        for name in ("C1:91.1", "C1:92.1", "C2:93.1", "moved", "shared", "mismatch"):
            self.assertTrue(results[name]["isError"], name)
        self.assertEqual([c.kwargs["ts"] for c in self.client.conversations_replies.call_args_list], ["90.1", "90.1"])

    def test_nightly_history_checks_the_cutoff_and_rechecks_past_outputs_before_saving(self):
        run = dict(id="past", channel="C1", owner="U2", scope=self.scope, title="旧方式",
                   question="精度は十分か", command="python sum.py 3", digest="script",
                   gpu_index=-1, uuid=None, phase="sent", started=91, ended=95, code=0)
        key = "C1:90.1"
        folder = self.root / "experiments" / run["id"]
        self.write_exit(folder, 'METRIC {"name":"accuracy","value":83,"unit":"%"}\n')
        experiment_records.record(self.work, key, run, folder, code=0, finished=True)
        threadstate.update(key, experiment=run)
        hidden = {"C1:91.1": dict(ended=96), "C1:92.1": dict(phase="recording"),
                  "C1:93.1": dict(phase="retry"), "C1:94.1": dict(owner="removed"),
                  "C1:95.1": dict(scope="other"), "C2:90.1": {}}
        history = History(self.work, "C1", self.scope, until=95)
        self.assertFalse(history.used)
        for other, changes in hidden.items():
            threadstate.update(other, experiment=dict(run, **changes))
            with self.assertRaises(ValueError):
                history.metrics(thread_key=other)
        self.assertEqual([r["thread_key"] for r in history.search()["matches"]], [key])
        self.assertTrue(history.used)
        page = history.metrics(thread_key=key, metric="ACCU")
        self.assertEqual([r["value"] for r in page["rows"]], [83])
        self.assertFalse({"command", "permalink", "output_sha256"} & page.keys())
        self.assertTrue(history.valid())
        with mock.patch.object(config, "ALLOWED_USER_IDS", {"U1"}):
            self.assertFalse(history.valid())
        (folder / "output.log").write_text("変更済み")
        self.assertFalse(history.valid())

    def test_report_can_page_through_measurements_with_shared_memory(self):
        self.require_reader()
        output = "".join(f'step\nMETRIC {{"name":"accuracy","value":{n},"unit":"%"}}\n'
                         for n in (90, 91, 98, 92, 92)) + "x" * 13000
        pages = []

        def analyze(prompt, profile, usage, env):
            root = profile.request_dir
            ctx = json.loads((root / "context.json").read_text())
            # 作図用に読み取った後でノートだけが変わっても、報告に別の値を渡さない。
            with closing(sqlite3.connect(self.notebook)) as db, db:
                db.execute("UPDATE metrics SET value=999 WHERE line_no=6")
            for _ in range(2):
                after = pages[-1]["next_after_line"] if pages else 0
                result = request_tools._call(root, ctx, "read_metrics", {"after_line": after, "limit": 3},
                                             env[request_tools.READER_KEY])
                pages.append(json.loads(result["content"][0]["text"]))
            return "ピークは3点目です。", "report-session", False

        self.turn.side_effect = analyze
        self.simulate_exit(output, question="どこにピークがある？")
        shared = memory.Context("C1", "U1", self.scope, shared=True)
        with mock.patch.object(memory, "prepare", return_value=shared):
            self.poll()
        prompt = self.turn.call_args.args[0]
        self.assertNotIn("METRIC ", prompt)
        self.assertIn('"first_max_line": 6', prompt)
        first, second = pages
        self.assertEqual(first["next_after_line"], 6)
        self.assertNotIn("next_after_line", second)
        self.assertEqual([(r["line_no"], r["value"]) for r in first["rows"] + second["rows"]],
                         [(2, 90), (4, 91), (6, 98), (8, 92), (10, 92)])

    def assert_upload(self, extension, signature):
        sent = self.client.files_upload_v2.call_args.kwargs
        self.assertEqual((sent["channel"], sent["thread_ts"]), ("C1", "200.2"))
        self.assertTrue(sent["filename"].endswith(extension))
        self.assertTrue(sent["file"].startswith(signature))

    def test_only_the_revised_preview_is_uploaded_and_only_the_owner_can_request_its_pdf(self):
        if not shutil.which("bwrap") or subprocess.run(
            ["bwrap", "--unshare-all", "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
             "--symlink", "usr/lib64", "/lib64", "/usr/bin/true"], capture_output=True
        ).returncode:
            self.skipTest("この環境では作図用の隔離プロセスを起動できません。")
        self.finish_with_plot(revise=True)
        self.client.files_upload_v2.assert_called_once()
        self.assert_upload(".png", b"\x89PNG\r\n\x1a\n")
        self.assertTrue(self.stale["isError"])
        first_info = json.loads(self.first["content"][0]["text"])
        self.assertIn("白黒", " ".join(first_info["warnings"]))
        self.assertNotIn("draft debug", str(first_info))
        self.assertNotIn("warnings", json.loads(self.last["content"][0]["text"]))
        # プレビューを2回作り、送信時は再描画せず最後に確認した原寸 PNG を使う。
        first, last = self.drawn
        self.assertNotEqual(first, last)
        for preview, png in ((self.first, first), (self.last, last)):
            self.assertEqual(preview["content"][1], {
                "type": "image", "mimeType": "image/png", "data": figures.thumbnail(png)})
        self.assertEqual(self.client.files_upload_v2.call_args.kwargs["file"], last)
        self.post.assert_called_once()
        paper = {"width_mm": 120, "font_pt": 9}
        for owner, scope in (("U2", self.scope), ("U1", "other")):
            with self.subTest(owner=owner, scope=scope), self.assertRaises(ValueError):
                experiments.publish_figure(self.client, self.run_key, owner, scope, paper)
        self.client.files_upload_v2.assert_called_once()
        experiments.publish_figure(self.client, self.run_key, "U1", self.scope, paper)
        self.assertEqual(self.client.files_upload_v2.call_count, 2)
        self.assert_upload(".pdf", b"%PDF-")
        self.assertIn("幅 120 mm、文字 9 pt", self.client.files_upload_v2.call_args.kwargs["title"])
        pdf = self.client.files_upload_v2.call_args.kwargs["file"]
        self.assertIn(b"/FontFile2", pdf)
        media = re.search(rb"/MediaBox\s*\[\s*0 0 ([\d.]+)", pdf)
        self.assertAlmostEqual(float(media[1]) * 25.4 / 72, paper["width_mm"], places=3)

    def test_tampered_measurements_are_not_published(self):
        self.finish_with_plot()
        self.client.files_upload_v2.assert_called_once()
        with closing(sqlite3.connect(self.notebook)) as db, db:
            changed = db.execute("UPDATE metrics SET value=999 WHERE thread_key=?", (self.run_key,))
            self.assertEqual(changed.rowcount, 6)
        with mock.patch.object(figures, "draw") as draw, self.assertRaises(ValueError):
            experiments.publish_figure(self.client, self.run_key, "U1", self.scope, {})
        draw.assert_not_called()
        self.client.files_upload_v2.assert_called_once()

    def test_custom_figure_must_be_previewed_before_attachment(self):
        self.require_reader()
        self.script.write_text(
            "from PIL import Image\nfrom pathlib import Path\nimport os\n"
            "for name in ('a', 'b'):\n"
            "    Image.new('RGB', (60, 30), 'red' if name=='a' else 'blue').save("
            "Path(os.environ['RESEARCH_FIGURE_DIR']) / (name+'.png'))\n"
        )

        def select(prompt, profile, usage, env):
            folder = profile.request_dir
            ctx = json.loads((folder / "context.json").read_text())
            token = env[request_tools.READER_KEY]
            self.unseen = request_tools._call(folder, ctx, "attach_figure", {"id": "f2"}, token)
            preview = request_tools._call(folder, ctx, "view_figure", {"id": "f2"}, token)
            selected = json.loads(preview["content"][0]["text"])["id"]
            request_tools._call(folder, ctx, "attach_figure", {"id": selected}, token)
            return "比較例を示します。", "session", False

        self.turn.side_effect = select
        self.run_to_exit()
        self.poll()
        self.poll(recover=True)
        self.client.files_upload_v2.assert_called_once()
        self.assertTrue(self.unseen["isError"])
        self.assert_upload(".png", b"\x89PNG")
        with Image.open(io.BytesIO(self.client.files_upload_v2.call_args.kwargs["file"])) as image:
            self.assertEqual(image.getpixel((0, 0)), (0, 0, 255))

    def test_uncertain_plot_upload_keeps_the_text_and_is_not_retried(self):
        self.client.files_upload_v2.side_effect = TimeoutError
        with self.assertLogs(experiments.log, level="ERROR"):
            self.finish_with_plot()
        self.client.files_upload_v2.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[1:3], ("C1", "200.2"))
        self.assertIn("81%から90%", self.post.call_args.args[3])
        self.assertIn("図の添付を確認できませんでした", self.post.call_args.args[3])
        self.assertNotIn("figure", self.current_run())

    def test_access_revoked_while_drawing_stops_the_figure_too(self):
        with self.assertLogs(experiments.log, "ERROR"):
            self.finish_with_plot(revoke=True)
        self.assertEqual(len(self.drawn), 1)
        self.client.files_upload_v2.assert_not_called()
        self.post.assert_not_called()
        self.assertEqual(self.current_run()["phase"], "unconfirmed")

    def test_only_the_owner_can_start_the_latest_card_once(self):
        self.preview(question="元の条件")
        old = self.pending_cards()["U1"]
        self.preview(title="▶︎条件を変更", question="新しい条件", command="python sum.py 6")
        closed = self.updated_card()
        self.assertEqual(closed["ts"], old["ts"])
        self.assertIn("差し替え済み", closed["text"])
        self.assertEqual([b["type"] for b in closed["blocks"]], ["section"])
        card = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(card["text"], "実験案\n条件を変更\n新しい条件\nCPUのみ")
        self.assertEqual([b["text"]["text"] for b in card["blocks"][:3]], ["実験案", "条件を変更", "新しい条件"])
        token = card["blocks"][-1]["elements"][0]["value"]
        self.client.chat_update.reset_mock()
        # 元のボタンと、現在のボタンを別人・別の投稿から押した場合を確認する。
        for override in (dict(ts=old["ts"], nonce=old["token"]), dict(nonce=old["token"]), dict(owner="U2"),
                         dict(thread="101.1"), dict(channel="C2"), dict(ts="999.1")):
            with self.subTest(**override):
                click = {"nonce": token, **override}
                self.press(**click)
                self.press(dismiss=True, **click)
                self.assert_not_started()
                self.client.chat_postEphemeral.assert_not_called()
                self.client.chat_update.assert_not_called()
        # 旧投稿の廃止済みボタンが遅れて届いても、開始権は消費しない。
        experiments.respond(self.client, self.key, "U1", "200.2", {"action_id": "experiment_details", "value": token})
        self.client.chat_postEphemeral.assert_not_called()
        self.press(nonce=token)
        self.press(nonce=token)
        self.wait_for_exit("C1:200.3")
        self.assert_started(3, "▶︎条件を変更")
        self.assertEqual(list(threadstate.experiments()), ["C1:200.3"])
        self.idle.assert_not_called()
        self.assertEqual((self.work / "started.txt").read_text(), "6\n")

    def test_private_and_legacy_criteria_stay_private_on_retry(self):
        for question, legacy in (("照合先は <@U123456789> に確認", False), ("以前の条件", True)):
            with self.subTest(legacy=legacy):
                self.preview(2, question=question)
                if legacy:
                    with threadstate.edit(self.key) as state:
                        card = state["experiment_cards"]["U1"]
                        card.pop("action")
                        card["values"].pop("source_thread")
                else:
                    self.assertNotIn(question, str(self.client.chat_postMessage.call_args.kwargs))
                self.idle.side_effect = gpu.Busy(self.idle.return_value, "使用中")
                self.press()
                self.assertEqual(self.pending_cards()["U1"]["values"]["source_thread"], self.key)
                self.assertNotIn(question, str(self.updated_card()))
                buttons = self.updated_card()["blocks"][-1]["elements"]
                self.assertEqual([b["text"]["text"] for b in buttons], ["開始", "取り消す"])
                self.press(dismiss=True)
                self.idle.side_effect = None
                self.assert_not_started()

    def test_unconfirmed_replacement_disables_both_versions(self):
        self.preview()
        old = self.pending_cards()["U1"]
        self.client.chat_postMessage.side_effect = TimeoutError()
        with self.assertLogs(controls.log), self.assertRaises(controls.CardDeliveryError):
            self.preview(command="python sum.py 6")
        self.assertIn("取り下げ", self.updated_card()["text"])
        self.assertFalse(self.pending_cards())
        self.press(ts=old["ts"], nonce=old["token"])
        self.press()
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assert_not_started()

    def test_busy_gpu_in_revised_proposal_keeps_only_the_new_start(self):
        self.preview()
        old = self.pending_cards()["U1"]
        self.idle.side_effect = gpu.Busy(self.idle.return_value, "使用中")
        # 旧投稿の表示を閉じられなくても、有効な開始ボタンは新しい案だけ。
        with (mock.patch.object(self.client, "chat_update", side_effect=TimeoutError()),
              self.assertLogs(experiments.log, "WARNING")):
            self.preview(2, command="python sum.py 6", question="合計が12を超えれば採用します。")
        card = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("共有GPU 2", card["text"])
        self.assertIn("合計が12を超えれば採用します。", card["text"])
        self.assertIn("使用中", card["text"])
        self.assertNotIn(self.idle.return_value, card["text"])
        token = card["blocks"][-1]["elements"][0]["value"]
        self.press(ts=old["ts"], nonce=old["token"])
        self.press(nonce=token, action_ts="201.1")
        self.assertEqual(self.updated_card()["text"], card["text"])
        self.assertEqual(self.updated_card()["ts"], "200.2")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.idle.side_effect = None
        self.poll(recover=True)
        self.press(nonce=token, action_ts="201.1")
        self.assert_not_started()
        with mock.patch.object(experiment_runner, "launch") as launch:
            self.press(nonce=token, action_ts="201.2")
            self.press(nonce=token, action_ts="201.3")
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[2][-1], "6")
        self.assertEqual(launch.call_args.args[3], self.idle.return_value)

    def test_unidentified_gpu_invalidates_previous_start(self):
        self.preview()
        self.idle.side_effect = ValueError("機器不明")
        with self.assertRaises(ValueError):
            self.preview(2)
        self.assertIn("取り下げ", self.updated_card()["text"])
        self.press()
        self.assert_not_started()

    def test_existing_output_is_not_reported_as_a_new_experiment(self):
        self.preview()
        token = self.pending_cards()["U1"]["token"]
        folder = self.root / "experiments" / token
        self.write_exit(folder, "previous run")
        self.press()
        self.poll(recover=True)
        self.assertFalse((self.work / "started.txt").exists())
        self.turn.assert_not_called()
        self.post.assert_not_called()
        self.assertIn("開始していません", self.updated_card()["text"])

    def test_script_replaced_while_recording_never_starts(self):
        record = experiment_records.record

        def replace_script(*args):
            record(*args)
            self.script.write_text("print('changed')\n")

        self.preview()
        with mock.patch.object(experiment_records, "record", side_effect=replace_script):
            self.press()
        self.assertIn("changed", self.script.read_text())
        self.assertFalse((self.root / "experiments").exists())
        with closing(sqlite3.connect(self.notebook)) as db:
            self.assertEqual(db.execute("SELECT status FROM experiments").fetchone(), ("not_started",))
        self.assertIn("実行ファイル", self.updated_card()["text"])

    def test_gpu_taken_during_recording_requires_a_fresh_click_and_reuses_the_thread(self):
        self.preview(2)
        record = experiment_records.record

        def take_gpu(*args):
            record(*args)
            self.idle.side_effect = gpu.Busy(self.idle.return_value, "使用中")

        with mock.patch.object(experiment_records, "record", side_effect=take_gpu):
            self.press(action_ts="201.1")
        self.assert_not_started()
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["text"], "▶︎合計を確認")
        with closing(sqlite3.connect(self.notebook)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM experiments").fetchone(), (0,))
        self.idle.side_effect = None
        self.poll(recover=True)
        self.press(action_ts="201.1")
        self.assert_not_started()
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda t: self.press(action_ts=t), ["202.1", "202.2"]))
        self.wait_for_exit()
        self.assertEqual((self.work / "started.txt").read_text(), "5\n")
        self.assert_started(2, "▶︎合計を確認")

    def test_transient_access_checks_only_allow_a_fresh_click_on_the_same_card(self):
        self.preview()
        info = {"channel": self.info}
        # 最初の照会時、親投稿直後、ノート作成後の順に障害が起きる。
        for count in (1, 2, 3):
            self.client.conversations_info.side_effect = [info] * (count - 1) + [TimeoutError()]
            self.press(action_ts=f"201.{count}")
            self.assert_not_started()
            self.assertIn("U1", self.pending_cards())
            self.assertIn("もう一度", self.updated_card()["text"])
        self.client.conversations_info.side_effect = None
        self.press(action_ts="201.3")
        self.assert_not_started()
        self.press(action_ts="201.4")
        self.wait_for_exit()
        self.assert_started(2, "▶︎合計を確認")
        self.assertEqual((self.work / "started.txt").read_text(), "5\n")

    def test_recovery_registers_an_already_launched_experiment_without_restarting_it(self):
        self.simulate_launch("ok")
        self.preview()
        with mock.patch.object(sessions, "register", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.press()
        self.assertFalse(sessions.is_registered(self.run_key))
        self.poll(recover=True)
        self.poll()
        self.launch.assert_called_once()
        self.assertTrue(sessions.is_registered(self.run_key))
        self.post.assert_called_once()

    def test_failed_thread_registration_keeps_the_estimate_and_report(self):
        with (mock.patch.object(sessions, "register", side_effect=sqlite3.OperationalError("busy")),
              self.assertLogs("src.sessions", level="WARNING")):
            self.simulate_exit()
            self.assert_started(2, "▶︎合計を確認")
            self.poll()
        self.poll(recover=True)
        self.launch.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(self.current_run()["phase"], "sent")

    def test_busy_notebook_during_cancel_only_retries_the_provisional_record(self):
        self.preview(2)
        self.idle.side_effect = [self.idle.return_value, gpu.Busy(self.idle.return_value, "使用中")]
        with mock.patch.object(experiment_runner, "launch") as start:
            with mock.patch.object(experiment_records, "cancel_start", side_effect=experiment_records.NotebookBusy):
                self.press()
            due = self.current_run()["cancel_pending"]["retry_at"]
            with mock.patch.object(experiments.time, "time", return_value=due + 1):
                self.poll(recover=True)
                self.poll()
            self.press()
            start.assert_not_called()
        self.assertFalse(sessions.is_registered(self.run_key))
        self.assertNotIn("cancel_pending", self.current_run())
        self.turn.assert_not_called()
        with closing(sqlite3.connect(self.notebook)) as db:
            self.assertEqual(db.execute("SELECT status FROM experiments").fetchall(), [("not_started",)])

    def test_expired_cpu_and_busy_gpu_cards_close_without_starting(self):
        for gpu_index in (-1, 2):
            with self.subTest(gpu_index=gpu_index):
                self.idle.side_effect = gpu.Busy(self.idle.return_value, "使用中")
                self.preview(gpu_index)
                created = self.pending_cards()["U1"]["values"]["at"]
                self.client.chat_update.reset_mock()
                with mock.patch.object(experiments.time, "time", return_value=created + 3601):
                    self.poll()
                    self.poll(recover=True)
                    self.press()
                self.client.chat_update.assert_called_once()
                self.assertIn("期限切れ", self.updated_card()["text"])
                self.assertFalse(self.pending_cards())
                self.assert_not_started()

    def test_unstarted_parent_closes_on_dismissal_replacement_or_expiry(self):
        for reason in ("dismiss", "expire", "replace"):
            with self.subTest(reason=reason):
                self.idle.side_effect = None
                self.preview(2)
                self.idle.side_effect = [self.idle.return_value, gpu.Busy(self.idle.return_value, "使用中")]
                self.press()
                card = self.pending_cards()["U1"]
                parent = card["values"]["parent_ts"]
                key = sessions.thread_key("C1", parent)
                self.assertFalse(sessions.is_registered(key))
                if reason == "dismiss":
                    self.press(dismiss=True)
                elif reason == "replace":
                    self.preview()
                else:
                    with mock.patch.object(experiments.time, "time", return_value=card["values"]["at"] + 3601):
                        self.poll(recover=True)
                        self.poll()
                updates = [c.kwargs["text"] for c in self.client.chat_update.call_args_list if c.kwargs["ts"] == parent]
                self.assertEqual(updates, ["▶︎合計を確認（未開始）"])
                self.assertTrue(threadstate.get(key)["mentions_only"])
                self.assert_not_started()

    def test_parent_post_can_only_be_retried_when_slack_did_not_accept_it(self):
        self.preview()
        self.client.chat_postMessage.side_effect = [SlackApiError("limit", {"error": "ratelimited"}), TimeoutError()]
        self.press(action_ts="201.1")
        self.assertIn("U1", self.pending_cards())
        with self.assertLogs(experiments.log, level="ERROR"):
            self.press(action_ts="201.2")
        self.press(action_ts="201.3")
        self.assertFalse(self.pending_cards())
        self.assertEqual(self.client.chat_postMessage.call_count, 3)
        self.assert_not_started()

    def test_failed_closure_only_retries_the_display(self):
        for reason in ("取り消しました", "期限切れ", "開始していません"):
            with self.subTest(reason=reason):
                self.preview()
                created = self.pending_cards()["U1"]["values"]["at"]
                with (mock.patch.object(self.client, "chat_update", side_effect=TimeoutError()),
                      self.assertLogs(controls.log, "WARNING")):
                    if reason == "期限切れ":
                        with mock.patch.object(experiments.time, "time", return_value=created + 3601):
                            self.poll()
                    elif reason == "開始していません":
                        with mock.patch.object(experiments.experiment_run, "start", side_effect=ValueError("変更済み")):
                            self.press()
                    else:
                        self.press(dismiss=True)
                self.assertIn(reason, self.pending_cards()["U1"]["result"])
                self.poll(recover=True)
                self.press()
                self.assertIn(reason, self.updated_card()["text"])
                self.assertFalse(self.pending_cards())
                self.assert_not_started()

    def test_busy_does_not_extend_ttl_and_dismiss_still_works(self):
        for dismiss in (False, True):
            with self.subTest(dismiss=dismiss):
                self.preview(2)
                created = self.pending_cards()["U1"]["values"]["at"]
                self.idle.side_effect = gpu.Busy(self.idle.return_value, "使用中")
                with mock.patch.object(experiments.time, "time", return_value=created + 3500):
                    self.press()
                    self.assertIn("U1", self.pending_cards())
                    if dismiss:
                        self.press(dismiss=True)
                self.idle.side_effect = None
                when = created + (3501 if dismiss else 3601)
                with mock.patch.object(experiments.time, "time", return_value=when):
                    self.press()
                self.assert_not_started()
                self.assertFalse(self.pending_cards())

    def test_changed_device_or_interpreter_invalidates_the_start(self):
        for resource in ("gpu", "python"):
            with self.subTest(resource=resource):
                self.preview(2 if resource == "gpu" else -1)
                if resource == "gpu":
                    self.idle.return_value = "GPU-other"
                else:
                    install_venv(self.work)
                self.press()
                self.assert_not_started()
                self.assertFalse(self.pending_cards())

    def test_another_run_already_reserved_the_same_gpu(self):
        self.preview(2)
        threadstate.update("C2:100.2", experiment={"uuid": self.idle.return_value, "phase": "starting"})
        with mock.patch.object(threadstate, "experiments", side_effect=AssertionError("全履歴を読み込んだ")):
            self.press()
        self.assertNotIn(self.key, threadstate.experiments())
        self.assertIn("使用中", self.updated_card()["text"])
        self.assertFalse((self.root / "experiments").exists())
        self.assertIn("U1", self.pending_cards())
        self.info["is_member"] = False
        self.press()
        self.assertFalse(self.pending_cards())
        self.assertFalse((self.root / "experiments").exists())

    def test_long_research_notes_retain_the_criterion_for_conversation_and_report(self):
        self.require_reader()
        research = self.work / "AGENTS.md"
        threshold = "正答率95%以上なら採用"
        research.write_text("解説" * 1300 + threshold + "例" * 1800)
        self.assertIn(threshold, experiments.research_context(self.work))
        research.write_text("解説" * 3400 + "\n## 判定基準\n" + threshold + "\n" + "例" * 1800)
        context = experiments.research_context(self.work)
        self.assertIn("## 判定基準", context)
        self.assertIn("元ファイル", context)

        def analyze(prompt, profile, usage, env):
            directory = profile.request_dir
            ctx = json.loads((directory / "context.json").read_text())
            self.assertTrue(ctx["research_notes"])
            self.assertNotIn(threshold, str(ctx) + prompt)
            token = env[request_tools.READER_KEY]

            def read(**args):
                reply = request_tools._call(directory, ctx, "read_research_note", args, token)
                return json.loads(reply["content"][0]["text"])

            with self.assertRaises(ValueError):
                request_tools._call(directory, ctx, "read_research_note", {"name": "RESEARCH.md"}, token)
            self.assertIn(threshold, read(offset=read()["next_offset"])["text"])
            return "基準を確認しました。", "session", False

        self.turn.side_effect = analyze
        self.simulate_exit()
        self.poll()
        self.assertIn("基準を確認しました。", self.post.call_args.args[3])
        research.write_text("例" * 45000)
        self.assertIn("128 KiB", experiments.research_context(self.work))

    def test_completed_run_is_reported_once_and_next_confirmation_creates_a_thread(self):
        question = "合計が12を超える最小の範囲を確かめる"
        unknown = "この範囲では初めて測るので、報告時刻はまだ分からないよ。"

        def analyze(prompt, profile, usage, env):
            directory = profile.request_dir
            context = json.loads((directory / "context.json").read_text())
            proposal = {"title": "範囲を変更", "command": "python sum.py 6", "gpu_index": -1, "question": question,
                        "start_message": unknown}
            request_tools._call(directory, context, "propose_experiment", proposal)
            return "合計は10です。", "report-session", False

        sessions.save(self.key, "manual-session")
        self.turn.side_effect = analyze
        research = self.work / "AGENTS.md"
        shutil.copyfile(registry.TEMPLATES / research.name, research)
        self.assertEqual(experiments.research_context(self.work), "")
        research.write_text("暫定の基準")
        self.assertIn("暫定の基準", experiments.research_context(self.work))
        self.enterContext(mock.patch.object(config, "SCHEDULE_TIMEZONE", "UTC"))
        folder = self.run_to_exit(report_seconds=300, start_message="合計と次に試す範囲を{eta}に伝えるよ。")
        estimate = self.assert_started(2, "▶︎合計を確認")
        eta = time.strftime("%H:%M", time.gmtime(self.current_run()["started"] + 300 + 30))
        self.assertRegex(estimate, rf"^合計と次に試す範囲を(?:\d{{2}}/\d{{2}} )?{eta}ごろに伝えるよ。$")
        self.assertNotIn("伝えるよ", str(self.updated_card()))
        research.write_text("# 研究の問い\n合計の下限を決める\n" + "詳細\n" * 9000 + "\n# 現在地\n合意した下限は12")
        self.poll(recover=True)
        self.poll()
        self.turn.assert_called_once()
        # 開始後の変更を、長いファイルの先頭の問いと末尾の現在地から確認できる。
        docs = json.loads(self.turn.call_args.args[0].rsplit("\n", 1)[1])["研究全体の資料"]
        self.assertNotIn("RESEARCH.md", docs)
        material = docs["AGENTS.md"]
        self.assertIn("合計の下限を決める", material)
        self.assertIn("合意した下限は12", material)
        self.assertLess(len(material), len(research.read_text()))
        self.assertIn("結果を見る", self.updated_card()["text"])
        self.assertNotIn("見込み", self.updated_card()["text"])
        profile = self.turn.call_args.args[1]
        self.assertTrue(profile.transient)
        self.assertTrue({"Bash", "Edit", "Write"}.issubset(json.loads(profile.settings)["permissions"]["deny"]))
        self.assertEqual(sessions.get(self.key)["claude"]["id"], "manual-session")
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[1:3], ("C1", "200.2"))
        self.assertEqual("合計は10です。", self.post.call_args.args[3])
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["text"], "次の実験案\n範囲を変更\n" + question + "\nCPUのみ")
        self.assertEqual((self.work / "started.txt").read_text(), "5\n")
        self.turn.side_effect = None
        self.press()
        new_key = "C1:200.5"
        self.assertTrue(sessions.is_registered(new_key))
        self.assertNotEqual(folder, self.wait_for_exit(new_key))
        self.assertEqual(self.assert_started(5, "▶︎範囲を変更"), unknown)
        self.poll()
        self.assertEqual(json.loads(self.turn.call_args.args[0].rsplit("\n", 1)[1])["確かめたいこと"], question)
        self.assertEqual(self.post.call_args.args[1:3], ("C1", "200.5"))
        self.assertEqual((self.work / "started.txt").read_text(), "5\n6\n")
        self.assertEqual(self.current_run()["id"], folder.name)

    def test_locked_notebook_retries_only_the_completion_for_module_output(self):
        self.script.write_text(
            "import os\nfrom pathlib import Path\n"
            "out = Path(os.environ['AGENT_EXPERIMENT_DIR'])\n"
            "(out / 'metrics.json').write_text('42')\n"
            """print('METRIC {"name":"count","value":42,"unit":"1"}')\n"""
        )
        launch = self.enterContext(mock.patch.object(experiment_runner, "launch", wraps=experiment_runner.launch))
        folder = self.run_to_exit(command="python -m sum")
        self.assertEqual((folder / "outputs/metrics.json").read_text(), "42")
        with closing(sqlite3.connect(self.notebook)) as db:
            # 別の書き込み中は終了記録を保留し、解除後に測定値だけを取り込む。
            db.execute("BEGIN IMMEDIATE")
            connect = sqlite3.connect
            with mock.patch.object(sqlite3, "connect", side_effect=lambda *a, **kw: connect(*a, **(kw | {"timeout": 0}))):
                self.poll()
            self.turn.assert_not_called()
            self.post.assert_not_called()
            db.rollback()
            self.retry_delivery()
            launch.assert_called_once()
            self.turn.assert_called_once()
            self.post.assert_called_once()
            self.assertEqual(db.execute("SELECT status FROM experiments").fetchall(), [("succeeded",)])
            self.assertEqual(db.execute("SELECT name, value FROM metrics").fetchall(), [("count", 42)])
        self.client.files_upload_v2.assert_not_called()

    def test_model_approval_before_start_during_run_and_after_exit(self):
        def approve(model, effort):
            changes = {"C1": {"id": model, "effort": effort}}
            model_updates._save_decision({"channels": changes}, changes)

        self.preview()
        original = self.pending_cards()
        approve("sol", "medium")
        self.assertEqual(self.pending_cards(), original)
        with mock.patch.object(experiment_runner, "launch") as launch:
            self.press()
        self.assertEqual(threadstate.get(self.run_key)["model"], "sol")
        approve("astra", "high")
        self.write_exit(launch.call_args.args[0], "sum = 10\n")
        approve("opus", "low")
        self.poll()
        self.assert_report_model("astra", "high")
        self.assertEqual(threadstate.get(self.run_key)["model"], "opus")
        launch.assert_called_once()

    def test_running_process_is_not_analyzed_or_replaced(self):
        with self.running_experiment(code=7):
            # 不正なリンク先を読まず、実験の失敗自体は報告できる。
            private = self.root / "private"
            private.write_text("他の研究の記録")
            (self.work / "AGENTS.md").symlink_to(private)
            threadstate.update(self.run_key, model="astra", effort="medium")
            self.poll(recover=True)
            self.turn.assert_not_called()
            self.post.assert_not_called()
            with self.assertRaises(ValueError):
                self.preview(key=self.run_key)
        style = memory.Context("C1", "U1", self.scope, style=[{"内容": "気軽に話して"}])
        self.turn.return_value = ("測定前に止まったよ。", None, False)
        with mock.patch.object(memory, "prepare", return_value=style) as prepare:
            self.poll()
        prepare.assert_called_once_with(self.client, "U1", "C1", self.scope, include_style=True)
        self.assertIn("気軽に話して", self.turn.call_args.args[1].turn_input(""))
        prompt = self.turn.call_args.args[0]
        self.assertNotIn("他の研究の記録", prompt)
        record = json.loads(prompt.rsplit("\n", 1)[1])
        self.assertEqual(set(record["起動時に設定した出力先の環境変数"]), {"AGENT_EXPERIMENT_DIR", "RESEARCH_FIGURE_DIR"})
        self.assertEqual(self.post.call_args.args[3], "測定前に止まったよ。")
        with closing(sqlite3.connect(self.notebook)) as db:
            self.assertEqual(db.execute("SELECT exit_code FROM experiments").fetchone(), (7,))
        self.assert_report_model("astra", "medium")

    def test_lost_exit_record_is_reported_without_rerunning(self):
        folder = self.simulate_exit()
        (folder / "returncode").rename(folder / "returncode.tmp")
        self.poll(recover=True)
        self.poll(recover=True)
        self.turn.assert_not_called()
        self.post.assert_called_once()
        self.assertIn("確認できません", self.post.call_args.args[3])
        self.launch.assert_called_once()

    def test_one_broken_record_does_not_interrupt_recovery_or_repeat_submissions(self):
        report = {"text": "結果"}
        for key in ("C1:1.1", "C1:2.2", "C1:3.3"):
            run = {"phase": "sending", "report": report} if key != "C1:2.2" else {"phase": "retry"}
            threadstate.update(key, experiment=run)
        submit = mock.Mock()
        with self.assertLogs(experiments.log, level="ERROR"):
            experiments.poll(self.client, submit, recover=True)
            experiments.poll(self.client, submit)
        self.assertEqual([call.args[2] for call in submit.call_args_list], ["C1:1.1", "C1:3.3"])

    def test_retry_before_recording_rechecks_the_exit_status(self):
        folder = self.simulate_exit()
        self.client.conversations_info.side_effect = TimeoutError
        self.poll()
        self.client.conversations_info.side_effect = None
        (folder / "returncode").write_text("7\n")
        with self.assertLogs(experiments.log, level="ERROR"):
            self.retry_delivery()
        self.assertEqual(self.current_run()["phase"], "unconfirmed")
        self.turn.assert_not_called()
        self.post.assert_not_called()
        self.launch.assert_called_once()

    def retry_delivery(self):
        run = self.current_run()
        self.assertEqual(run["phase"], "retry")
        with mock.patch.object(experiments.time, "time", return_value=run["retry_at"] + 1):
            self.poll(recover=True)
            self.poll()

    def test_resume_unsent_report_after_restart_rechecks_access(self):
        self.simulate_exit()
        self.client.conversations_info.side_effect = [{"channel": self.info}, KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.poll()
        self.client.conversations_info.side_effect = None
        self.info["is_member"] = False
        with self.assertLogs(experiments.log, "ERROR"):
            self.poll(recover=True)
        self.turn.assert_called_once()
        self.post.assert_not_called()
        self.assertEqual(self.current_run()["phase"], "unconfirmed")

    def test_report_retry_only_sends_the_remaining_chunks(self):
        self.simulate_exit()
        head = "あ" * config.SLACK_CHUNK
        self.turn.return_value = (head + "残り", None, False)
        self.post.side_effect = ["201.1", SlackApiError("limit", {"error": "ratelimited"}), "201.2"]
        self.poll()
        self.client.chat_update.assert_called_once()
        self.retry_delivery()
        self.assertIn("/p2011|結果を見る>", self.updated_card()["text"])
        first, rejected, last = self.post.call_args_list
        self.assertEqual([c.args[3] for c in (first, rejected, last)], [head, "残り", "残り"])
        self.assertEqual(rejected.kwargs["reply_id"], last.kwargs["reply_id"])
        self.assertNotIn("footer", first.kwargs)
        self.assertEqual(rejected.kwargs["footer"], last.kwargs["footer"])
        self.assertNotEqual(first.kwargs["metadata"], last.kwargs["metadata"])
        self.turn.assert_called_once()
        self.assertEqual(self.current_run()["phase"], "sent")

    def test_restart_recognizes_own_report_in_same_thread_and_restores_reply_record(self):
        self.simulate_exit()
        self.post.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.poll()
        metadata = self.post.call_args.kwargs["metadata"]
        self.client.auth_test.return_value = {"bot_id": "B1"}
        message = {"ts": "300.1", "thread_ts": "200.2", "bot_id": "B1", "channel": "C1",
                   "metadata": metadata}
        wrong = [message | {"ts": "299.1"} | change for change in (
            {"thread_ts": "100.1"}, {"channel": "C2"}, {"bot_id": "B2"}, {"metadata": {}})]
        self.client.conversations_replies.side_effect = [
            {"messages": wrong, "response_metadata": {"next_cursor": "page2"}},
            {"messages": [message]},
        ]
        with mock.patch("src.reply_records.register") as register:
            self.poll(recover=True)
            self.poll(recover=True)
            register.assert_called_once_with("C1", "200.2", "300.1", self.post.call_args.kwargs["reply_id"])
        self.assertEqual(self.client.conversations_replies.call_args.kwargs["cursor"], "page2")
        self.assertIn("/p3001|結果を見る>", self.updated_card()["text"])
        self.assertEqual(self.current_run()["phase"], "sent")
        self.turn.assert_called_once()
        self.post.assert_called_once()

    def test_timeout_rechecks_receipt_but_missing_history_never_triggers_another_post(self):
        self.simulate_exit()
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
        self.assertEqual(self.current_run()["phase"], "unconfirmed")
        self.post.assert_called_once()
        self.turn.assert_called_once()

    def test_figure_retry_stops_if_measurements_changed_while_locked(self):
        with mock.patch.object(experiment_records, "figure_data", side_effect=experiment_records.NotebookBusy):
            self.finish_with_plot()
        with closing(sqlite3.connect(self.notebook)) as db, db:
            db.execute("UPDATE metrics SET value=999 WHERE thread_key=?", (self.run_key,))
        with self.assertLogs(experiments.log, "ERROR"):
            self.retry_delivery()
        self.client.files_upload_v2.assert_not_called()
        self.post.assert_called_once()
        self.turn.assert_called_once()

    def test_figure_lock_wait_is_bounded(self):
        with mock.patch.object(experiment_records, "figure_data", side_effect=experiment_records.NotebookBusy):
            self.finish_with_plot()
            self.retry_delivery()
            with self.assertLogs(experiments.log, "ERROR"):
                self.retry_delivery()
        self.client.files_upload_v2.assert_not_called()
        self.post.assert_called_once()
        self.assertIn("図の添付を確認できませんでした", self.post.call_args.args[3])
        self.turn.assert_called_once()

    def test_retry_first_checks_the_saved_figure_then_only_retries_text_after_upload(self):
        self.post.side_effect = [SlackApiError("limit", {"error": "rate_limited"}), "201.1"]
        with mock.patch.object(experiment_records, "figure_data", side_effect=experiment_records.NotebookBusy):
            self.finish_with_plot()
        self.client.files_upload_v2.assert_not_called()
        self.post.assert_not_called()
        self.retry_delivery()
        self.retry_delivery()
        self.client.files_upload_v2.assert_called_once()
        self.assertEqual(self.client.files_upload_v2.call_args.kwargs["file"], self.drawn[0])
        self.assertEqual(len(self.drawn), 1)
        self.turn.assert_called_once()
        self.assertEqual(self.post.call_count, 2)
        self.assertIn("figure", self.current_run())

    def interrupt_analysis(self):
        folder = self.simulate_exit('sum = 10\nMETRIC {"name":"sum","value":10,"unit":"1"}\n')
        self.turn.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.poll()
        self.turn.reset_mock(side_effect=True)
        self.post.assert_not_called()
        self.assertEqual(self.current_run()["phase"], "reporting")
        return folder

    def test_interrupted_analysis_rereads_verified_measurements_and_delivers_once(self):
        self.interrupt_analysis()
        threadstate.update(self.run_key, model="astra", effort="medium")
        ledger = self.notebook
        before = ledger.read_bytes()
        self.poll(recover=True)
        self.poll(recover=True)
        self.turn.assert_called_once()
        prompt = self.turn.call_args.args[0]
        self.assert_report_model("opus", "high")
        self.assertIn("sum = 10", prompt)
        self.assertIn('"first_max_line": 2', prompt)
        self.assertEqual(before, ledger.read_bytes())
        self.launch.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args[3], "分析結果")
        self.assertEqual(self.current_run()["phase"], "sent")

    def test_analysis_does_not_resume_if_the_log_or_exit_code_changed(self):
        folder = self.interrupt_analysis()
        interrupted = self.current_run()
        for name, changed in (("output.log", "別の内容"), ("returncode", "7\n")):
            with self.subTest(name=name):
                threadstate.update(self.run_key, experiment=interrupted)
                path = folder / name
                original = path.read_bytes()
                path.write_text(changed)
                try:
                    with self.assertLogs(experiments.log, level="ERROR"):
                        self.poll(recover=True)
                finally:
                    path.write_bytes(original)
                self.turn.assert_not_called()
                self.post.assert_not_called()
                self.assertEqual(self.current_run()["phase"], "unconfirmed")

    def test_a_second_analysis_interruption_never_starts_a_third_attempt(self):
        self.interrupt_analysis()
        self.turn.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.poll(recover=True)
        self.poll(recover=True)
        self.turn.assert_called_once()
        self.post.assert_not_called()
        self.assertEqual(self.current_run()["phase"], "unconfirmed")
