"""0時の予定から研究の現在地まで。架空の実験、Slack とモデルを使う。"""

import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

from bot_case import MIDNIGHT, NightlyCase, config, require_local_socket
from src import controls, experiment_records, experiments, memory, profiles, registry, request_tools
from src.memory_store import Store
from src import nightly_changes, replies, research_memory, research_review, review_card, scheduler, threadstate


class ResearchReviewTest(NightlyCase):
    def setUp(self):
        super().setUp()
        self.work = registry.create("C1", "lab")
        self.agents = self.work / "AGENTS.md"
        self.scope = controls.scope(profiles.load("research", dict(work_dir=self.work)))
        self.info = dict(id="C1", name="lab", is_member=True, is_private=False, is_ext_shared=False)
        self.client.conversations_info.return_value = dict(channel=self.info)
        proposal = dict(kind="lesson", action="add", instruction="評価時に標本数を示す。", reason="差の解釈に必要。")
        result = dict(evidence=["m1"], open="別の標本でも再現するか。", question="この問いをここで区切りますか？", proposal=proposal)
        self.turn.return_value = (json.dumps(result), None, False)

    def evidence(self, day=0, metrics=None):
        key, rid = f"C1:9.{day}", f"run{day}"
        folder = threadstate.THREADS_FILE.parent / "experiments" / rid
        folder.mkdir(parents=True)
        (folder / "runner.lock").touch()
        (folder / "returncode").write_text("0\n")
        rows = [json.dumps(dict(name=name, value=value, unit="%")) for name, value in
                (metrics if metrics is not None else [("accuracy", 91)])]
        (folder / "output.log").write_text("非公開の本文\n" + "".join(f"METRIC {row}\n" for row in rows))
        ended = MIDNIGHT + 86400 * day - 60
        run = dict(id=rid, title="正解率を確認", command="python train.py", digest="0" * 64, uuid=None,
                   gpu_index=-1, channel="C1", owner="U1", scope=self.scope, phase="sent",
                   started=ended - 10, code=0, ended=ended, question="正解率は90%以上か")
        experiment_records.record(self.work, key, run, folder, code=0, finished=True)
        threadstate.update(key, experiment=run)

    def test_note_rounds_only_the_display_and_keeps_small_differences_and_sources(self):
        for value, unit, expected in ((-0.987654321, "pp", "-0.99 pp"), (40.0, "%", "40 %"),
                                      (0.30000000000000004, "s", "0.3 s"), (-0.0, "1", "0"),
                                      (0.00271828, "s", "0.00272 s"), (-0.000012345, "1", "-1.23e-05"),
                                      (2**63 - 1, "1", "9223372036854775807"), (1e80, "1", "1e+80")):
            with self.subTest(value=value):
                point = dict(name="score", value=value, unit=unit, line_no=7)
                note = research_review._note({"m1": ("C1:9.0", point)}, ["m1"], {})
                self.assertIn(f"score　{expected}（実験ノート C1:9.0、ログ 7 行目）", note)
                self.assertEqual(point["value"], value)

    def test_night_preserves_late_comparisons_and_sources_even_when_metrics_need_paging(self):
        require_local_socket(self.work)
        rows = [(f"score_{i}", i) for i in range(75)] + [("baseline", 80), ("variant", 87), ("TOP5ACCURACY", 2)]
        rows += [("curve", value) for value in [10, 2, 99] + [12] * 100]
        self.evidence(metrics=rows)
        with patch.object(experiment_records, "MAX_FIGURE_POINTS", 10):
            runs, _ = experiment_records.nightly_evidence(self.work, "C1", after=0, until=MIDNIGHT,
                                                         allowed={"U1"}, scope=self.scope)
        materials, facts = research_review._materials({}, runs)
        self.assertEqual(len(facts), 81)
        self.assertEqual([p["value"] for _, p in facts.values() if p["name"] == "curve"], [10, 2, 99, 12])
        self.assertNotIn("TOP5ACCURACY", str(materials))
        self.assertNotIn("statistic", facts["m77"][1])

        def review(prompt, profile, usage, env):
            self.assertIn("read_metrics", prompt)
            context = json.loads((profile.request_dir / "context.json").read_text())
            self.assertEqual({t["name"] for t in request_tools._tools(context)}, {"read_metrics", "search_experiments"})
            self.assertNotIn("非公開の本文", str(context))

            token = env[request_tools.READER_KEY]

            def read(**args):
                reply = request_tools._call(profile.request_dir, context, "read_metrics", args, token)
                return json.loads(reply["content"][0]["text"])

            first = read(thread_key="C1:9.0", limit=40)
            page = read(thread_key="C1:9.0", after_line=first["next_after_line"])
            self.assertEqual(page["測定"]["m77"]["value"], 87)
            self.assertNotIn("TOP5ACCURACY", str(page))
            self.assertEqual(list(read(thread_key="C1:9.0", metric="base")["測定"]), ["m76"])
            self.assertTrue(request_tools._call(profile.request_dir, context, "read_metrics",
                                                {"thread_key": "C2:9.0"}, token)["isError"])
            return '{"evidence":["m76","m77"]}', None, False

        self.turn.side_effect = review
        with patch.object(research_review, "INLINE_METRICS_BYTES", 1):
            self.night()
        self.assertIn("variant　87 %（実験ノート C1:9.0、ログ 78 行目）", self.agents.read_text())
        self.assertFalse(self.turn.call_args.args[1].request_dir.exists())

    def test_night_can_cite_an_intermediate_value_without_expanding_the_initial_summary(self):
        require_local_socket(self.work)
        self.evidence(metrics=[("score", n) for n in range(10, 140, 10)])
        observed = []

        def review(prompt, profile, usage, env):
            initial = json.loads(prompt)["実験"][0]["測定"]
            self.assertEqual([p["value"] for p in initial.values()], [10, 130])
            context = json.loads((profile.request_dir / "context.json").read_text())
            self.assertEqual(context, {"nightly_metrics": True})
            query = dict(thread_key=json.loads(prompt)["実験"][0]["thread_key"], after_line=7,
                         limit=1, unit="%", metric="SCORE")
            reply = request_tools._call(profile.request_dir, context, "read_metrics", query, env[request_tools.READER_KEY])
            values = json.loads(reply["content"][0]["text"])["測定"]
            label, = values
            observed.append(values[label]["value"])
            return json.dumps({"evidence": [label]}), None, False

        self.turn.side_effect = review
        self.night()
        self.assertIn("score　70 %（実験ノート C1:9.0、ログ 8 行目）", self.agents.read_text())

        # 途中の測定値が元ログと一致しない場合、先頭と末尾が一致しても転記しない。
        original = self.agents.read_text()
        self.evidence(day=1, metrics=[("score", n) for n in range(10, 140, 10)])

        different = {"rows": [dict(name="score", value=71, unit="%", line_no=8)], "invalid_metrics": 0}
        with patch.object(experiment_records, "metric_page", return_value=different), \
                self.assertLogs(experiment_records.logger, "WARNING"):
            self.assertEqual(self.night(day=1)["through"], MIDNIGHT)
        self.assertEqual(observed, [70, 71])
        self.assertEqual(self.agents.read_text(), original)

    def night(self, day=0):
        run = self.store.claim(MIDNIGHT + 86400 * day)
        scheduler.execute(self.client, self.store, run)
        self.assertFalse(self.store.current(run["run_id"]))
        self.client.chat_postMessage.assert_not_called()
        self.client.chat_postEphemeral.assert_not_called()
        return threadstate.review_targets()["C1"]

    def test_past_results_and_shared_criteria_are_read_on_demand_and_rechecked(self):
        require_local_socket(self.work)
        self.evidence(0, [("baseline", 88)])
        self.evidence(2)
        notes = Store(self.root / "memory")
        self.enterContext(patch.multiple(memory, _store=notes, _team="T1"))
        self.client.conversations_members.return_value = {"members": ["U1"]}
        notes.save("T1", "U1", "personal", "個人の希望")
        notes.save("T1", "U1", "shared", "承認待ち", targets={"C1": self.scope})
        draft = notes.save("T1", "U1", "shared", "採用基準は2ポイント改善", targets={"C1": self.scope})
        approved = notes.decide("T1", "U2", draft["id"], draft["version"], True)
        seen = []

        def review(prompt, profile, usage, env):
            usage.start_attempt(profile)
            context = json.loads((profile.request_dir / "context.json").read_text())
            self.assertEqual({t["name"] for t in request_tools._tools(context)},
                             {"search_experiments", "read_metrics", "read_memory"})
            for private in ("個人の希望", "承認待ち", "採用基準", "baseline"):
                self.assertNotIn(private, prompt)

            def read(name, **args):
                msg = request_tools._call(profile.request_dir, context, name, args, env[request_tools.READER_KEY])
                return json.loads(msg["content"][0]["text"])

            with self.assertRaises(ValueError):
                read("read_memory", scope="personal")
            self.assertEqual([r["text"] for r in read("read_memory")["items"]], [approved["text"]])
            match, = read("search_experiments", query="正解率")["matches"]
            self.assertEqual(match["thread_key"], "C1:9.0")
            point, = read("read_metrics", thread_key=match["thread_key"])["測定"].items()
            label, row = point
            seen.append(row["value"])
            if len(seen) == 1:
                notes.delete("T1", "U2", approved["id"], approved["version"], admin=True, shared=True)
            return json.dumps({"question": "新方式を採用しますか？", "open": ["追試での再現性"],
                               "evidence": ["m1", label]}), None, False

        self.turn.side_effect = review
        original = self.agents.read_text()
        self.assertNotIn("pending", self.night(2))
        self.assertEqual(seen, [88])
        self.assertEqual(self.agents.read_text(), original)
        draft = notes.save("T1", "U1", "shared", approved["text"], targets={"C1": self.scope})
        notes.decide("T1", "U2", draft["id"], draft["version"], True)
        item = self.night(3)["pending"]
        self.assertIn("shared", item["memory"])
        self.assertEqual(seen, [88, 88])
        self.assertIn("baseline　88 %（実験ノート C1:9.0", self.agents.read_text())
        self.assertIn("accuracy　91 %（実験ノート C1:9.2", self.agents.read_text())
        self.assertIn("追試での再現性", self.agents.read_text())
        log = (self.root / "usage.jsonl").read_text()
        self.assertNotIn(approved["text"], log)
        row = json.loads(log.splitlines()[-1])
        self.assertEqual(row["channel"], "C1")
        self.assertEqual(row["sources"], ["experiment_history", "experiment_notes", "shared_memory"])
        self.assertEqual(set(row["prompt_versions"]), {"research/nightly.md"})

    def test_keeping_the_question_and_original_measurements_without_notifying_every_night(self):
        research_review.track("C1", "U2", self.scope)
        self.night()
        self.turn.assert_not_called()
        self.client.conversations_info.assert_called_once_with(channel="C1")
        goal = "固定の標本で正解率が90%以上なら採用する。"
        self.agents.write_text(goal)
        self.agents.chmod(0o640)
        self.evidence(1)
        # 最後に会話した U2 が離れても、U1 の実験は U1 に引き継ぐ。
        with patch.object(config, "ALLOWED_USER_IDS", {"U1"}):
            state = self.night(1)
        self.assertEqual(state["pending"]["owner"], "U1")
        self.assertNotIn("非公開の本文", self.turn.call_args.args[0])
        self.assertEqual(self.agents.stat().st_mode & 0o777, 0o640)
        text = self.agents.read_text()
        self.assertTrue(text.startswith(goal))
        for part in ("未評価", "accuracy", "91", "C1:9.1", "ログ 2 行目", "別の標本"):
            self.assertIn(part, text)
        self.assertLess(text.index("実測値"), text.index("まだ分からないこと"))
        self.client.chat_postMessage.return_value = {"ts": "10.2"}
        review_card.show(self.client, "C1", "10.1", "U1", self.scope)
        self.client.chat_postMessage.reset_mock()
        self.night(2)
        self.turn.assert_called_once()
        self.client.chat_update.assert_not_called()
        self.evidence(3)
        item = self.night(3)["pending"]
        self.assertNotEqual(item["token"], state["pending"]["token"])
        self.client.chat_update.assert_not_called()
        self.assertNotIn("lesson", item)
        updated = self.agents.read_text()
        self.assertTrue(updated.startswith(goal))
        self.assertEqual(updated.count("## 夜間の棚卸し"), 1)
        self.assertIn("C1:9.3", updated)
        self.assertNotIn("C1:9.1", updated)
        self.assertFalse((self.work / "RESEARCH.md").exists())
        self.assertEqual(research_memory.auto_lessons(research_memory.documents(self.work)),
                         {"L1": "評価時に標本数を示す。"})
        self.assertEqual(len(state["changes"]), 1)
        self.assertNotIn("合意した教訓", updated)

    def test_existing_research_retries_unknown_sources_but_respects_manual_edits(self):
        self.evidence()
        original = self.agents.read_text()
        bad = {"proposal": dict(kind="lesson", action="add", instruction=None, reason="確認用")}
        failures = [('{"evidence":["invented"]}', None, False), (json.dumps(bad), None, False)]
        with patch("src.isolated.run_once", side_effect=failures), self.assertLogs(research_review.log, "WARNING"):
            self.night()
            self.assertNotIn("pending", self.night(1))
        self.assertEqual(self.agents.read_text(), original)
        self.night(2)
        self.assertEqual(self.agents.read_text().count("## 夜間の棚卸し"), 1)
        self.assertIn("C1:9.0", self.agents.read_text())
        edited = self.agents.read_text().replace("別の標本", "本人の追記")
        self.agents.write_text(edited)
        self.evidence(3)
        state = self.night(3)
        self.assertIn("pending", state)
        self.assertEqual(edited, self.agents.read_text())
        # 今回の出力が偶然本人の編集と同じでも、以後の自動置換の対象に戻さない。
        note = edited.split("**AI による整理（未評価）**\n\n")[1].split("\n" + research_memory.END)[0]
        _, digest = research_memory.update_progress(self.work, state["fingerprint"], note, state["progress"])
        self.assertEqual(digest, state["progress"])
        self.night(4)
        self.assertEqual(self.turn.call_count, 2)

    def test_only_replaces_unedited_progress_under_the_final_nightly_heading(self):
        original = self.agents.read_text()
        _, digest = research_memory.update_progress(
            self.work, research_memory.fingerprint({"AGENTS.md": original}), "前回", None)
        text = self.agents.read_text()
        head, _, tail = text.partition(research_memory.START)
        for edited in (head, research_memory.START + tail + head, text + "\n## 次の問い\n",
                       text.replace("## 夜間の棚卸し", "## 手動の記録")):
            with self.subTest(text=edited):
                self.agents.write_text(edited)
                _, result = research_memory.update_progress(
                    self.work, research_memory.fingerprint({"AGENTS.md": edited}), "次回", digest)
                self.assertEqual(result, digest)
                self.assertEqual(self.agents.read_text(), edited)

    def test_first_night_retries_the_same_conversation_after_an_outage(self):
        ts = f"{MIDNIGHT - 40}.1"
        research_review.track("C1", "U1", self.scope, ts, ts)
        self.client.auth_test.return_value = {"bot_id": "B1"}
        self.client.conversations_replies.side_effect = [
            TimeoutError(), {"messages": [dict(ts=ts, user="U1", text="基準は90%以上。")]}]
        self.turn.return_value = ("{}", None, False)
        with self.assertLogs(research_review.log, "WARNING"):
            with patch.object(self.client, "conversations_info", side_effect=ConnectionRefusedError()):
                self.night()
            self.night(1)
        self.night(2)
        self.night(3)
        self.turn.assert_called_once()
        self.assertIn("基準は90%以上。", self.turn.call_args.args[0])

    def test_recovered_review_respects_each_pause_but_keeps_mentions_and_experiment_results(self):
        self.evidence()
        self.client.auth_test.return_value = {"bot_id": "B1", "user_id": "UB"}

        def ts(seconds):
            return f"{MIDNIGHT + seconds}.000001"

        def post(seconds, text, **sender):
            return dict(thread_ts="9.0", ts=ts(seconds), text=text, **(sender or {"user": "U1"}))

        for seconds, enabled in [(-180, False), (-140, True), (-80, False)]:
            threadstate.set_watch("C1:9.0", ts(seconds), enabled=enabled)
        research_review.track("C1", "U1", self.scope, "9.0", ts(-90), request_ts=ts(-100))
        self.client.conversations_replies.side_effect = [TimeoutError(), {"messages": [
            post(-200, "停止前の条件"), post(-160, "<@U2> 二人だけの相談"),
            post(-100, "再開後の条件"), post(-50, "実験結果は91%", bot_id="B1"),
            post(-40, "再停止中の相談"), post(-10, "<@UB> 差は何点？"),
            post(10, "差は3点です", bot_id="B1"), post(20, "翌日の相談"),
        ]}]
        with self.assertLogs(research_review.log, "WARNING"):
            self.night()
        research_review.track("C1", "U1", self.scope, "9.0", ts(10), request_ts=ts(-10))
        self.night(1)
        self.night(2)
        self.turn.assert_called_once()
        data = json.loads(self.turn.call_args.args[0])
        self.assertEqual(data["実験"][0]["測定"]["m1"]["value"], 91)
        self.assertNotIn("相談", str(data["会話"]))
        posts = [p["本文"] for p in data["会話"][0]["会話"]]
        self.assertEqual(posts[:3], ["停止前の条件", "再開後の条件", "実験結果は91%"])
        self.assertIn("差は何点？", posts[3])
        self.assertEqual(posts[4:], ["差は3点です"])

    def test_locked_notebook_is_reviewed_once_after_release(self):
        self.evidence()
        notebook = self.work / "EXPERIMENTS.sqlite3"
        before = notebook.read_bytes()
        with closing(sqlite3.connect(notebook)) as db:
            db.execute("BEGIN EXCLUSIVE")
            connect = sqlite3.connect
            with (patch.object(sqlite3, "connect", side_effect=lambda *a, **kw: connect(*a, **(kw | {"timeout": 0}))),
                  self.assertLogs(experiment_records.logger, "WARNING")):
                self.assertLess(self.night()["through"], MIDNIGHT - 60)
            self.turn.assert_not_called()
        self.night(1)
        self.night(2)
        self.turn.assert_called_once()
        self.assertIn("C1:9.0", self.agents.read_text())
        self.assertEqual(notebook.read_bytes(), before)

    def test_midnight_cutoff_uses_the_last_reply_and_requester_in_each_period(self):
        def ts(seconds):
            return f"{MIDNIGHT + seconds}.000001"

        # 旧版の記録を残したまま、棚卸しの開始より先に次の日の依頼にも返信した。
        threadstate.update("_research_review:C1", owner="U1", scope=self.scope,
                           recent={"3.1": [MIDNIGHT - 120, "U1", {ts(-130): MIDNIGHT - 120}]})
        research_review.track("C1", "U2", self.scope, "3.1", ts(8), request_ts=ts(5))
        self.client.auth_test.return_value = {"bot_id": "B1"}
        self.client.conversations_replies.return_value = {"messages": [
            dict(thread_ts="3.1", ts=ts(-130), user="U1", text="依頼A"),
            dict(thread_ts="3.1", ts=ts(-120), bot_id="B1", text="回答A"),
            dict(thread_ts="3.1", ts=ts(-10), user="U2", text="別の相談"),
            dict(thread_ts="3.1", ts=ts(5), user="U2", text="依頼B"),
            dict(thread_ts="3.1", ts=ts(8), bot_id="B1", text="回答B"),
        ]}
        self.turn.return_value = ('{"question":"この条件で進めますか？"}', None, False)
        with patch.object(config, "ALLOWED_USER_IDS", {"U1"}):
            self.assertEqual(self.night()["pending"]["owner"], "U1")
        self.assertEqual(self.night(1)["pending"]["owner"], "U2")
        self.night(2)
        self.assertEqual([[p["本文"] for p in json.loads(call.args[0])["会話"][0]["会話"]]
                          for call in self.turn.call_args_list], [["依頼A", "回答A"], ["依頼B", "回答B"]])

    def test_delayed_reply_includes_just_the_missing_request_from_before_midnight(self):
        research_review.track("C1", "U1", self.scope)
        self.night()
        request = f"{MIDNIGHT - 20}.000001"
        answer = f"{MIDNIGHT + 15}.000001"
        self.client.auth_test.return_value = {"bot_id": "B1"}
        self.client.conversations_replies.return_value = {"messages": [
            dict(thread_ts="3.1", ts=request, user="U1", text="次から秒も付けて"),
            dict(thread_ts="3.1", ts=f"{MIDNIGHT - 10}.1", user="U1", text="無関係な会話"),
            dict(thread_ts="3.1", ts=answer, bot_id="B1", text="分かりました"),
        ]}
        allowed = config.ALLOWED_USER_IDS
        reply = dict(owner="U1", scope=[str(self.work)], target=self.scope, members=replies.members(allowed),
                     linked=None, text="分かりました", error=False, reply_id="r1", provider="claude",
                     research=True, request="次から秒も付けて", summary="分かりました", files=[], review=None,
                     through=request)
        with (patch.object(research_review.time, "time", return_value=float(answer)),
              patch("src.slack_delivery.post_reply", return_value=answer),
              patch("src.slack_delivery.upload_outbox")):
            replies.deliver(self.client, "C1:3.1", request, reply, allowed)
        # 同じスレッドに次の依頼があっても、前夜をまたいだ依頼が消えない。
        research_review.track("C1", "U1", self.scope, "3.1", MIDNIGHT + 120, request_ts=f"{MIDNIGHT + 60}.1")
        self.turn.return_value = ("{}", None, False)
        self.night(1)
        self.night(2)
        self.turn.assert_called_once()
        posts = json.loads(self.turn.call_args.args[0])["会話"][0]["会話"]
        self.assertEqual([p["本文"] for p in posts], ["次から秒も付けて", "分かりました"])
        calls = self.client.conversations_replies.call_args_list
        self.assertEqual([(c.kwargs["oldest"], c.kwargs["latest"]) for c in calls],
                         [(f"{MIDNIGHT:.6f}", f"{MIDNIGHT + 86400:.6f}"), (request, request)])

    def test_reviewed_or_expired_requests_do_not_extend_the_next_night(self):
        request = f"{MIDNIGHT - 20}.1"
        self.client.auth_test.return_value = {"bot_id": "B1"}
        self.client.conversations_replies.return_value = {"messages": [
            dict(thread_ts="3.1", ts=request, user="U1", text="既に棚卸しで確認した依頼")]}
        self.turn.return_value = ("{}", None, False)
        research_review.track("C1", "U1", self.scope, "3.1", MIDNIGHT - 40)
        self.night()
        for ts in (request, f"{MIDNIGHT - 86400}.1"):
            research_review.track("C1", "U1", self.scope, "3.1", MIDNIGHT + 15, request_ts=ts)
        self.night(1)
        self.turn.assert_called_once()
        self.assertEqual(self.client.conversations_replies.call_count, 2)

    def test_one_review_uses_experiment_conversation_and_existing_lesson_together(self):
        self.agents.write_text("task-specific と risk-based の手法を比較する。\n\n## 合意した教訓\n- 全例で評価する。\n")
        self.assertIn("task-specific", experiments.research_context(self.work))
        previous = "結果は Hit@1 で報告する。"
        research_memory.apply_auto_lesson(self.work, research_memory.fingerprint(research_memory.documents(self.work)),
                                          "add", "", previous)
        self.evidence(metrics=[("Hit@1", 85)])
        research_review.track("C1", "U1", self.scope, "3.1", str(MIDNIGHT - 40))
        self.client.auth_test.return_value = {"bot_id": "B1", "user_id": "UB"}
        self.client.conversations_replies.return_value = {"messages": [
            {"thread_ts": "3.1", "ts": f"{MIDNIGHT - 40}.1", "user": "U1", "text": "本比較のみ全例で。"}]}
        self.turn.return_value = (json.dumps(dict(evidence=["m1"], proposal=dict(
            kind="lesson", action="edit", target="L1", subject="評価の対象", reason="試作を早めるため。",
            instruction="本比較のみ全例の Hit@1 と Recall@5 を示す。"))), None, False)
        state = self.night()
        self.assertNotIn("pending", state)
        item, = state["changes"]
        data = json.loads(self.turn.call_args.args[0])
        self.assertIn("risk-based", data["研究の資料"]["AGENTS.md"])
        self.assertIn("本比較のみ", data["会話"][0]["会話"][0]["本文"])
        self.assertEqual(item["before"], previous)
        self.assertEqual(item["action"], "edit")
        self.assertIn("Recall@5", self.agents.read_text())
        self.assertEqual(research_memory.lessons(research_memory.documents(self.work)), {"L1": "全例で評価する。"})
        self.night(1)
        self.turn.assert_called_once()
        profile = profiles.from_info(self.info)
        args = (self.client, "U1", "C1", self.scope, profile, set())
        listed, = json.loads(nightly_changes.tool(*args))["changes"]
        self.assertEqual(listed["text"], item["text"])
        nightly_changes.tool(*args, undo=listed["id"])
        self.assertEqual(research_memory.auto_lessons(research_memory.documents(self.work)), {"L1": previous})
        self.assertIn("C1:9.0", self.agents.read_text())
        with self.assertRaises(ValueError):
            nightly_changes.tool(*args, undo=listed["id"])

    def test_unsafe_proposal_does_not_discard_measurements_or_question(self):
        self.evidence()
        # 120字の目安をわずかに超えた相談も、変更案とは独立して残る。
        question = ("新方式は固定評価セットで正解率91%でした。研究室の基準では、現行方式より2ポイント以上高ければ採用です。"
                    "ただ、前回の現行方式の実験ノートが見つからず、まだ比べられていません。現行方式を同じ評価セットと条件（CPU）でもう一度測ってよいですか？")
        self.turn.return_value = (json.dumps(dict(evidence=["m1"], question=question, proposal=dict(
            kind="lesson", action="add", instruction="通知先は @here", reason="全員に知らせる。"))), None, False)
        with self.assertLogs(research_review.log, "WARNING"):
            item = self.night()["pending"]
        self.assertEqual(item["question"], question)
        self.assertNotIn("lesson", item)
        self.assertIn("accuracy", self.agents.read_text())

    def test_unwritable_progress_does_not_repeat_the_same_analysis(self):
        self.evidence()
        original = "a" * research_memory.LIMIT
        self.agents.write_text(original)
        with self.assertLogs(level="WARNING"):
            state = self.night()
        self.night(1)
        self.assertEqual(self.agents.read_text(), original)
        self.assertEqual(state["through"], MIDNIGHT)
        self.turn.assert_called_once()
        self.assertIn("pending", state)
        data, facts = research_review._materials({}, [
            {"thread_key": "C1:9.0", "metrics": [{"name": "TOP5ACCURACY", "value": 91, "unit": "%"}]}])
        self.assertEqual(facts, {})
        self.assertEqual(data["実験"][0]["測定"], {})

    def test_changed_permissions_or_source_during_inference_discard_review(self):
        self.evidence()

        def update(*args):
            self.agents.write_text("新しい問い")
            return self.turn.return_value

        self.turn.side_effect = update
        self.assertNotIn("pending", self.night())
        self.assertEqual(self.agents.read_text(), "新しい問い")
        self.info["is_ext_shared"] = True
        self.assertNotIn("pending", self.night(1))
        self.turn.assert_called_once()
