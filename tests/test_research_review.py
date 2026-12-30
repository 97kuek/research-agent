"""0時の予定から研究の現在地まで。架空の実験、Slack とモデルを使う。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from bot_case import config
from src import controls, experiment_records, profiles, ratings, registry, request_tools
from src import research_memory, research_review, scheduler, threadstate

MIDNIGHT = 1_800_025_200


class ResearchReviewTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(threadstate, "THREADS_FILE", root / "threads.json"))
        self.enterContext(patch.multiple(config, ALLOWED_USER_IDS={"U1", "U2"}, ADMIN_USER_IDS={"U1"},
                                         ADMIN_CHANNEL_ID="C9", RUNTIME_DIR=root, RESEARCH_ROOT=root / "research"))
        self.work = registry.create("C1", "lab")
        self.paper = self.work / "RESEARCH.md"
        self.agents = self.work / "AGENTS.md"
        self.scope = controls.scope(profiles.load("research", dict(work_dir=self.work)))
        self.client = Mock()
        self.info = dict(id="C1", name="lab", is_member=True, is_private=False, is_ext_shared=False)
        self.client.conversations_info.return_value = dict(channel=self.info)
        self.store = controls.store()
        self.store.sync_review(owner="U1", channel="C9", timezone="Asia/Tokyo", now=MIDNIGHT - 1)
        self.turn = Mock(return_value=(json.dumps(dict(evidence=["m1"], open="別の標本でも再現するか。",
                                                      question="この問いをここで区切りますか？",
                                                      proposal=dict(kind="lesson", action="add",
                                                                    instruction="評価時に標本数を示す。",
                                                                    reason="差の解釈に必要。"))),
                                       None, False))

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

    def test_night_preserves_late_comparisons_and_sources_even_when_metrics_need_paging(self):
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

        def review(client, channel, thread, prompt, session, model, profile, *args):
            self.assertIn("read_metrics", prompt)
            context = json.loads((profile.request_dir / "context.json").read_text())
            self.assertEqual([t["name"] for t in request_tools._tools(context)], ["read_metrics"])
            self.assertNotIn("非公開の本文", str(context))

            def read(**args):
                reply = request_tools._call(profile.request_dir, context, "read_metrics", args)
                return json.loads(reply["content"][0]["text"])

            first = read(thread_key="C1:9.0")
            page = read(thread_key="C1:9.0", offset=first["next_offset"])
            self.assertEqual(page["測定"]["m77"]["value"], 87)
            self.assertEqual(list(read(thread_key="C1:9.0", metric="base")["測定"]), ["m76"])
            self.assertTrue(request_tools._call(profile.request_dir, context, "read_metrics",
                                                {"thread_key": "C2:9.0"})["isError"])
            return '{"evidence":["m76","m77"]}', None, False

        self.turn.side_effect = review
        with patch.object(research_review, "INLINE_METRICS_BYTES", 1):
            self.night()
        self.assertIn("variant　87 %（実験ノート C1:9.0、ログ 78 行目）", self.paper.read_text())
        self.assertFalse(self.turn.call_args.args[6].request_dir.exists())

    def night(self, day=0):
        run = self.store.claim(MIDNIGHT + 86400 * day)
        scheduler.execute(self.client, self.store, run, self.turn)
        self.assertFalse(self.store.current(run["run_id"]))
        self.client.chat_postMessage.assert_not_called()
        self.client.chat_postEphemeral.assert_not_called()
        return threadstate.review_targets()["C1"]

    def test_keeping_the_question_and_original_measurements_without_notifying_every_night(self):
        research_review.track("C1", "U2", self.scope)
        self.night()
        self.turn.assert_not_called()
        goal = "固定の標本で正解率が90%以上なら採用する。"
        self.paper.write_text(goal)
        self.paper.chmod(0o640)
        agents = self.agents.read_text()
        self.evidence(1)
        # 最後に会話した U2 が離れても、U1 の実験は U1 に引き継ぐ。
        with patch.object(config, "ALLOWED_USER_IDS", {"U1"}):
            state = self.night(1)
        self.assertEqual(state["pending"]["owner"], "U1")
        self.assertNotIn("非公開の本文", self.turn.call_args.args[3])
        self.assertEqual(self.agents.read_text(), agents)
        self.assertEqual(self.paper.stat().st_mode & 0o777, 0o640)
        text = self.paper.read_text()
        self.assertTrue(text.startswith(goal))
        for part in ("未評価", "accuracy", "91", "C1:9.1", "ログ 2 行目", "別の標本"):
            self.assertIn(part, text)
        self.assertLess(text.index("実測値"), text.index("まだ分からないこと"))
        self.night(2)
        self.turn.assert_called_once()
        self.evidence(3)
        self.night(3)
        self.assertEqual(self.paper.read_text().count("未評価"), 1)
        self.assertIn("C1:9.3", self.paper.read_text())
        self.assertNotIn("C1:9.1", self.paper.read_text())

    def test_existing_research_retries_unknown_sources_but_respects_manual_edits(self):
        self.evidence()
        original = self.paper.read_text()
        bad = {"proposal": dict(kind="lesson", action="add", instruction=None, reason="確認用")}
        with patch.object(self, "turn", side_effect=[('{"evidence":["invented"]}', None, False),
                                                     (json.dumps(bad), None, False)]):
            with self.assertLogs(research_review.log, "WARNING"):
                self.night()
                self.assertNotIn("pending", self.night(1))
        self.assertEqual(self.paper.read_text(), original)
        self.night(2)
        self.assertIn("C1:9.0", self.paper.read_text())
        edited = self.paper.read_text().replace("別の標本", "本人の追記")
        self.paper.write_text(edited)
        self.evidence(3)
        state = self.night(3)
        self.assertIn("pending", state)
        self.assertEqual(edited, self.paper.read_text())
        self.night(4)
        self.assertEqual(self.turn.call_count, 2)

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
        self.assertIn("基準は90%以上。", self.turn.call_args.args[3])

    def test_one_review_uses_experiment_conversation_rating_and_existing_lesson_together(self):
        self.agents.write_text("## 合意した教訓\n- 全例で評価する。\n")
        self.evidence()
        research_review.track("C1", "U1", self.scope, "3.1", str(MIDNIGHT - 40))
        self.client.conversations_info.side_effect = lambda channel: {"channel": self.info | dict(id=channel)}
        self.client.auth_test.return_value = {"bot_id": "B1", "user_id": "UB"}
        self.client.conversations_replies.side_effect = lambda channel, ts, **kw: {"messages": [
            {"thread_ts":ts, "ts":str(MIDNIGHT - 40) + ".1", "user":"U1", "text":"本比較のみ全例で。"},
            {"thread_ts":ts, "ts":"2.2", "bot_id":"B1", "text":"評価を確認します。"}]}
        ratings.register("C1", "2.1", "2.2")
        ratings.record(dict(type="block_actions", user=dict(id="U1"), channel=dict(id="C1"),
                            container=dict(channel_id="C1", message_ts="2.2"),
                            message=dict(bot_id="B1", thread_ts="2.1", ts="2.2"),
                            actions=[dict(action_id="rate_reply", value="down", action_ts="10.1")]),
                       "B1", config.ALLOWED_USER_IDS)
        self.turn.return_value = (json.dumps(dict(evidence=["m1"], proposal=dict(
            kind="lesson", action="edit", target="L1", subject="評価の対象", reason="試作を早めるため。",
            instruction="本比較のみ全例で評価する。"))), None, False)
        item = self.night()["pending"]
        data = json.loads(self.turn.call_args.args[3])
        self.assertEqual(data["評価"][0]["評価"], "👎")
        self.assertIn("本比較のみ", data["会話"][0]["会話"][0]["本文"])
        self.assertEqual(data["教訓"]["L1"], item["before"])
        self.assertEqual(item["action"], "edit")
        self.assertEqual(item["subject"], "評価の対象")
        # 表示用の名前が不正でも、承認する本文は変わらず、名前はボタンに出さない。
        unsafe = dict(kind="lesson", action="edit", target="L1", subject="<@U1>",
                      instruction=item["lesson"], reason=item["reason"])
        fallback, _ = research_review._proposal(unsafe, data, {})
        self.assertNotIn("subject", fallback)
        self.assertEqual(fallback["lesson"], item["lesson"])
        self.assertIn("C1:9.0", self.paper.read_text())
        self.assertNotIn("本比較のみ", self.agents.read_text())
        self.assertEqual(ratings.pending(), [])
        self.night(1)
        self.turn.assert_called_once()

    def test_unwritable_progress_does_not_repeat_the_same_analysis(self):
        self.evidence()
        original = "a" * research_memory.LIMIT
        self.paper.write_text(original)
        with self.assertLogs(level="WARNING"):
            state = self.night()
        self.night(1)
        self.assertEqual(self.paper.read_text(), original)
        self.assertEqual(state["through"], MIDNIGHT)
        self.turn.assert_called_once()
        self.assertIn("pending", state)
        data, facts = research_review._materials({}, [
            {"thread_key": "C1:9.0", "metrics": [{"name": "TOP5ACCURACY", "value": 91, "unit": "%"}]}])
        self.assertEqual(facts, {})
        self.assertEqual(data["実験"][0]["測定"], {})

    def test_only_reviewed_ratings_replace_the_threads_conversation(self):
        research_review.track("C1", "U1", self.scope, "7.1", str(MIDNIGHT - 20))
        self.client.conversations_info.side_effect = lambda channel: {"channel": self.info | dict(id=channel)}
        self.client.auth_test.return_value = {"bot_id": "B1"}
        self.client.conversations_replies.return_value = {"messages": [
            {"thread_ts": "7.1", "ts": str(MIDNIGHT - 20) + ".1", "user": "U1", "text": "翌週は条件を変更する。"}]}
        self.turn.return_value = ("{}", None, False)
        votes = [Mock(channel="C1", user_id="U1", thread_ts=f"{i}.1", action_ts=i, value="up") for i in range(1, 8)]
        with (patch.object(ratings, "pending", return_value=votes),
              patch.object(ratings, "mark_reviewed", return_value=True),
              patch.object(research_review.slack_reader, "rating_context", return_value={})):
            self.night()
        data = json.loads(self.turn.call_args.args[3])
        self.assertEqual(len(data["評価"]), 6)
        self.assertEqual(data["会話"][0]["会話"][0]["本文"], "翌週は条件を変更する。")

    def test_changed_permissions_or_source_during_inference_discard_review(self):
        self.evidence()

        def update(*args):
            self.paper.write_text("新しい問い")
            return self.turn.return_value

        self.turn.side_effect = update
        self.assertNotIn("pending", self.night())
        self.assertEqual(self.paper.read_text(), "新しい問い")
        self.info["is_ext_shared"] = True
        self.assertNotIn("pending", self.night(1))
        self.turn.assert_called_once()
