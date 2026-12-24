"""実験後の見直し、テーマ内の原則、本人の研究間で共有する教訓を確かめる。"""

import json
import os
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from unittest import mock

from support import AssistantTestCase

from research_agent.application.review import reflect
from research_agent.domain.review import REVIEW_DIRECTIVE, Review, evidence
from research_agent.domain.schedule import Delivery, review_id
from research_agent.infrastructure.cli import codex, experiment_commands, runner
from research_agent.infrastructure.entrypoints import nightly, notifications, schedule
from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.settings.models import catalog
from research_agent.infrastructure.storage import experiments, ledger, profiles, research, sessions
from research_agent.infrastructure.storage.jobs import Jobs

FIRST = "C1:100.1:101.1"
LAST = "C1:100.1:200.1"
LESSON = "乱数で結果が変わる評価では、条件を変えて再現性を確認する。"
RULE = "このテーマでは分布の偏りも記録する。"


def result(**changes):
    return json.dumps({"finding": "手法Aの改善は再現できない", "caveat": "試行不足", "next": "評価条件を見直す",
                       "sources": [FIRST, LAST], "rule": RULE, "lesson": LESSON, **changes}, ensure_ascii=False)


SUMMARY = "手法Aの改善は再現できない\n試行不足\n評価条件を見直す"


class ReviewTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.report_channel()
        for module, attr, value in ((research, "RUNTIME_DIR", self.folder), (self.assistant, "ALLOWED_USER_IDS", {"U1", "U2"}),
                                    (profiles, "ALLOWED_USER_IDS", {"U1"})):
            patcher = mock.patch.object(module, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.profile = profiles.load("research", {"work_dir": str(self.folder / "work")})
        self.notes = research.Notes(self.profile, "C1", "U1")
        self.notes.work.mkdir()
        self.notes.rules.write_text("# 試行のルール\n")
        self.notes.research.write_text("# 現在の方針\n速度を優先\n")
        self.ledger = self.notes.work / "EXPERIMENTS.md"
        self.ledger.write_text(f"<!-- research-agent:{FIRST} -->\n初回のみ改善\n<!-- research-agent:C2:102.1:201.1 -->\n別テーマ\n<!-- research-agent:{LAST} -->\n再現せず\n")
        self.event = {"user": "U1", "channel": "C1", "thread_ts": "100.1", "ts": "204.1"}

        self.client.conversations_replies.return_value = {"messages": []}
        writer = mock.patch.object(runner, "write_without_tools", return_value="もう一度試すと改善を確認できませんでした。")
        self.writer = writer.start()
        self.addCleanup(writer.stop)

    def choose(self, value, thread="100.1", user="U1"):
        body = {"user": {"id": user}, "channel": {"id": "C1"}, "message": {"thread_ts": thread}, "actions": [{"value": value}]}
        self.assistant.on_research_choice(mock.Mock(), body, self.client)

    def test_cli_records_never_provide_a_slack_destination(self):
        self.ledger.write_text("# 実験記録\n")
        ledger.record(self.notes.work, "C1", "trial", "score=1")
        self.assertFalse(nightly._review(self.client, "lab", self.profile, {}, "2026-12-18"))
        self.ledger.write_text(f"<!-- research-agent:{LAST} -->\n比較\n" + self.ledger.read_text())
        with mock.patch.object(nightly, "_review_once", return_value=True) as run:
            self.assertTrue(nightly._review(self.client, "lab", self.profile, {LAST: {"notified": True}}, "2026-12-18"))
            self.assertEqual(run.call_args.args[4], LAST.split(":")[1])
            self.assertIn("C1:local:trial", run.call_args.args[6])

    def test_direct_result_uses_the_same_style_without_a_second_model_call(self):
        with mock.patch.object(runner, "check_report") as write:
            self.request("候補を広げたときの正解網羅率を調べて")
        write.assert_not_called()
        system = self.runs()[0]["system"]
        self.assertIn(prompts.common_instructions(), system)
        self.assertNotIn(prompts.workflow["weekly"], system)

    def configure_night(self):
        self.scope = review_id(str(self.notes.work.resolve()))
        self.ledger.write_text(f"<!-- research-agent:{FIRST} -->\n初回のみ改善\n<!-- research-agent:{LAST} -->\n再現せず\n")
        experiments.STATE_FILE.write_text(json.dumps({LAST: {"notified": True}}))
        self.client.conversations_info.return_value = {"channel": {"name": "lab", "is_member": True}}
        profiles.CHANNELS_FILE.write_text(f'[lab]\nprofile="research"\nwork_dir="{self.notes.work}"\n')

    def test_only_changed_themes_are_reviewed_once_at_midnight_or_after_downtime(self):
        self.configure_night()
        reflect(self.notes, "100.1", lambda data: result(finding="今回の記録"), LAST)
        patch = mock.patch.object(schedule, "store", Jobs(self.folder / "jobs.sqlite3"))
        patch.start()
        self.addCleanup(patch.stop)
        jobs = schedule.initialize(self.client, datetime(2026, 12, 14, 23, 59))

        def tick(value):
            schedule.tick(self.client, jobs, datetime.fromisoformat(value), lambda run: run())

        with mock.patch.object(runner, "read_only", return_value=result()) as ask:
            tick("2026-12-14 23:59")
            ask.assert_not_called()
            tick("2026-12-15 00:00")
            tick("2026-12-15 00:02")
            tick("2026-12-16 00:00")
            ask.assert_called_once()
            data = json.loads(ask.call_args.args[0])
            self.assertTrue(data["nightly"])
            self.assertEqual(ask.call_args.args[1], prompts.REVIEW_SKILL)
            self.assertIn("今回の記録", data["research"])
            self.assertIn("試行のルール", data["rules"])
            self.assertEqual(self.posts(), [SUMMARY])
            self.writer.assert_not_called()
            self.assertEqual(len(self.blocks), 2)
            self.assertIn("research_evidence", str(self.blocks[-1]))
            self.assertEqual(self.blocks[0]["text"]["text"], LESSON)
            self.assertIn(RULE, self.notes.context()["research"])
            self.assertNotIn(RULE, self.notes.rules.read_text())
            self.assertFalse(self.notes.shared.exists())
            self.ledger.write_text(self.ledger.read_text() + "追試結果\n")
            ask.return_value = '{"unchanged":true}'
            tick("2026-12-18 10:00")
            tick("2026-12-19 00:00")
            self.assertEqual(ask.call_count, 2)
            self.assertEqual(len(self.posts()), 1)
        reflect(self.notes, "100.1", lambda data: result(finding="次の実験"), LAST)
        for phrase in ("次の実験", "手法A", "速度を優先"):
            self.assertIn(phrase, self.notes.research.read_text())

    def test_nightly_folds_only_exact_resolved_bullets_and_keeps_the_source(self):
        self.configure_night()
        self.notes.research.write_text("## 未解決の課題\n- 追試\n- 次の比較\n\n## 決めた方針と理由\n- 変更しない\n")
        answer = result(resolved=["- 追試", "- 次", "- 変更しない"], rule="", lesson="")
        reflect(self.notes, "100.1", lambda data: answer)
        self.assertNotIn("整理済みの課題", self.notes.research.read_text())
        with mock.patch.object(runner, "read_only", return_value=answer) as ask:
            for day in ("2026-12-15", "2026-12-16"):
                nightly.run_once(self.client, day, self.scope)
            ask.assert_called_once()
        text = self.notes.research.read_text()
        self.assertIn("## 決めた方針と理由\n- 変更しない", text)
        self.assertIn("整理済みの課題</summary>\n\n- 追試", text)
        self.assertEqual(text.count("- 追試"), 1)
        self.assertNotIn("- 追試", self.notes.context()["research"])
        self.assertIn("- 次の比較", self.notes.context()["research"])
        self.notes.research.write_text(text.replace("</details>", "</details>\n- 後から追加", 1))
        self.assertIn("- 後から追加", self.notes.context()["research"])

    def test_nightly_reads_ledger_once_plus_a_final_check_before_saving(self):
        self.configure_night()
        with (mock.patch.object(ledger, "read", wraps=ledger.read) as read,
              mock.patch.object(runner, "read_only", return_value=result()) as ask):
            for day, reads in (("2026-12-15", 2), ("2026-12-16", 1)):
                read.reset_mock()
                self.assertEqual(nightly.run_once(self.client, day, self.scope), Delivery.DELIVERED if reads == 2 else Delivery.SILENT)
                self.assertEqual(read.call_count, reads)
            ask.assert_called_once()

    def test_nightly_rejects_a_mixed_ledger_even_if_changed_during_review(self):
        self.configure_night()
        original = self.notes.snapshot()

        def append_other_channel(*args):
            self.ledger.write_text(self.ledger.read_text() + "<!-- research-agent:C2:1.1:2.1 -->\n別テーマ\n")
            return result()

        with mock.patch.object(runner, "read_only", side_effect=append_other_channel) as ask:
            with self.assertRaisesRegex(ValueError, "実験記録が更新"):
                nightly.run_once(self.client, "2026-12-15", self.scope)
            self.assertEqual(nightly.run_once(self.client, "2026-12-16", self.scope), Delivery.SILENT)
            ask.assert_called_once()
        self.assertEqual(self.notes.snapshot(), original)
        self.assertFalse(self.posts())

    def test_failed_night_keeps_claim_without_stale_running_or_private_content(self):
        self.configure_night()
        day = "2026-12-15"
        previous = self.notes.snapshot()
        with mock.patch.object(runner, "read_only", return_value=result(finding="private MAE=123")) as ask:
            with self.assertRaises(ValueError) as exc:
                nightly.run_once(self.client, day, self.scope)
            self.assertEqual(nightly.run_once(self.client, day, self.scope), Delivery.SILENT)
            ask.assert_called_once()
        self.assertEqual(previous, self.notes.snapshot())
        self.assertEqual(self.notes.read_night(), {"day": day})
        self.assertEqual(type(exc.exception).__name__, "UnverifiedMeasurement")
        [trace] = self._read("traces.jsonl")
        self.assertEqual(trace["outcome"], "failed")
        self.assertEqual(trace["runs"][0]["failure_kind"], "review")
        self.assertNotIn("private", json.dumps(trace))
        self.assertFalse(self.posts())

    def test_review_accepts_wrapped_text_but_not_unverified_numbers_or_mentions(self):
        entries = {FIRST: "MAE=4", LAST: "MAE=3"}
        wrapped = result(finding="比較結果\nMAE=3", caveat="標本が\t少ない")
        review = Review.parse(wrapped, entries, LAST)
        self.assertEqual(review.finding, "比較結果 MAE=3")
        self.assertEqual(review.caveat, "標本が 少ない")
        for text in ("比較結果\nMAE=5", "比較結果\n<@U1>"):
            with self.assertRaises(ValueError):
                Review.parse(result(finding=text), entries, LAST)

    def test_review_errors_distinguish_missing_sources_from_unsupported_claims(self):
        cases = [(result(sources=["C1:1.1:1.1"]), "InvalidReviewSource"),
                 (result(finding=""), "InvalidFinding"), (result(finding="MAE=99"), "UnverifiedMeasurement")]
        for reply, kind in cases:
            with self.subTest(kind=kind), self.assertRaises(ValueError) as exc:
                Review.parse(reply, self.notes.experiments(LAST), LAST)
            self.assertEqual(type(exc.exception).__name__, kind)

    def test_nightly_claim_survives_an_interruption_and_concurrent_starts(self):
        self.configure_night()
        day = "2026-12-15"

        def interrupt(*args):
            self.assertEqual(self.notes.read_night()["day"], day)
            raise TimeoutError

        with mock.patch.object(runner, "read_only", side_effect=interrupt) as ask:
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(lambda _: nightly.run_once(self.client, day, self.scope), range(2)))
            nightly.run_once(self.client, day, self.scope)
            ask.assert_called_once()
            self.assertTrue(self.notes.read_night()["running"])
            ask.side_effect = None
            ask.return_value = '{"unchanged":true}'
            nightly.run_once(self.client, "2026-12-16", self.scope)
            self.assertEqual(ask.call_count, 2)
            self.assertNotIn("running", self.notes.read_night())
        self.assertFalse(self.posts())

    def test_nightly_does_not_repeat_an_unconfirmed_post(self):
        self.configure_night()
        with mock.patch.object(runner, "read_only", return_value=result()) as ask:
            with mock.patch("research_agent.infrastructure.slack.replies.reply", side_effect=TimeoutError):
                self.assertEqual(nightly.run_once(self.client, "2026-12-15", self.scope), Delivery.UNKNOWN)
            nightly.run_once(self.client, "2026-12-16", self.scope)
            nightly.run_once(self.client, "2026-12-17", self.scope)
            ask.assert_called_once()
        self.assertFalse(self.posts())
        self.writer.assert_not_called()
        self.assertEqual(self.notes.read_night()["unconfirmed"]["text"], SUMMARY)

    def test_nightly_skips_departed_archived_and_unknown_membership(self):
        self.configure_night()
        with mock.patch.object(runner, "read_only") as ask:
            for info in ({"is_member": False}, {"is_member": True, "is_archived": True}, {}):
                self.client.conversations_info.return_value = {"channel": {"name": "lab", **info}}
                self.assertEqual(nightly.run_once(self.client, "2026-12-15", self.scope), Delivery.SILENT)
            ask.assert_not_called()
        self.assertFalse(self.posts())

    def test_nightly_rechecks_membership_and_only_retries_unsent_posts(self):
        self.configure_night()
        day = "2026-12-15"

        def leave(*args):
            self.client.conversations_info.return_value = {"channel": {"name": "lab", "is_member": False}}
            return result()

        with mock.patch.object(runner, "read_only", side_effect=leave) as ask:
            self.assertEqual(nightly.run_once(self.client, day, self.scope), Delivery.SILENT)
            self.assertIn("pending", self.notes.read_night())
            self.assertEqual(nightly.run_once(self.client, day, self.scope), Delivery.SILENT)
            self.assertFalse(self.posts())
            self.client.conversations_info.return_value = {"channel": {"name": "lab", "is_member": True}}
            self.assertEqual(nightly.run_once(self.client, day, self.scope), Delivery.DELIVERED)
            self.assertEqual(nightly.run_once(self.client, day, self.scope), Delivery.SILENT)
            ask.assert_called_once()
        self.assertEqual(self.posts(), [SUMMARY])

    def test_nightly_does_not_post_after_workspace_reassignment(self):
        self.configure_night()

        def change(*args):
            profiles.CHANNELS_FILE.write_text(f'[lab]\nwork_dir="{self.folder / "moved"}"\n')
            return result()

        with mock.patch.object(runner, "read_only", side_effect=change) as ask:
            self.assertEqual(nightly.run_once(self.client, "2026-12-15", self.scope), Delivery.SILENT)
            ask.assert_called_once()
        self.assertFalse(self.posts())

    def test_nightly_does_not_post_after_owner_changes(self):
        self.configure_night()

        def change(*args):
            with profiles.CHANNELS_FILE.open("a") as settings:
                settings.write('research_owner="U2"\n')
            return result()

        with mock.patch.object(runner, "read_only", side_effect=change) as ask:
            self.assertEqual(nightly.run_once(self.client, "2026-12-15", self.scope), Delivery.SILENT)
            ask.assert_called_once()
        self.assertFalse(self.posts())

    def test_nightly_requires_an_unambiguous_owner_workspace_and_destination(self):
        self.configure_night()
        with mock.patch.object(runner, "read_only") as ask:
            config = profiles.CHANNELS_FILE.read_text()
            for extra in ('nightly_review=false', 'research_owner="U2"', config.replace("[lab]", "[other]")):
                profiles.CHANNELS_FILE.write_text(config + extra)
                nightly.run_once(self.client, "2026-12-15", self.scope)
            profiles.CHANNELS_FILE.write_text(config)
            self.client.conversations_info.return_value = {"channel": {"name": "elsewhere", "is_member": True}}
            nightly.run_once(self.client, "2026-12-15", self.scope)
            self.client.conversations_info.return_value = {"channel": {"name": "lab", "is_member": True}}
            experiments.STATE_FILE.write_text("{}")
            nightly.run_once(self.client, "2026-12-15", self.scope)
            ask.assert_not_called()

    def test_nightly_samples_older_experiments_without_losing_recent_ones(self):
        ledger = "".join(f"<!-- research-agent:C1:1.1:{i}.1 -->\n実験\n" for i in range(70))
        entries = evidence(ledger, "C1", None, nightly=True)
        self.assertEqual(len(entries), 40)
        self.assertIn("C1:1.1:0.1", entries)
        self.assertIn("C1:1.1:49.1", entries)
        self.assertEqual(list(entries)[-20:], list(evidence(ledger, "C1", None)))

    def test_normal_request_does_not_load_experiment_ledger(self):
        self.ledger.write_text(f"<!-- research-agent:{FIRST} -->\n## 初回の比較\n実験の詳細\n<!-- research-agent:C2:1.1:2.1 -->\n## 別のテーマ\n")
        with mock.patch.object(research.Notes, "experiments") as read:
            self.request(profile=self.profile)
            read.assert_not_called()
        prompt = self.runs()[-1]["prompt"]
        for text in ("試行のルール", "速度を優先"):
            self.assertIn(text, prompt)
        for text in ("初回の比較", "別のテーマ", "実験の詳細"):
            self.assertNotIn(text, prompt)

    def test_overlapping_review_fields_are_never_replaced(self):
        text = "<!-- review:start --><!-- progress:start -->本文<!-- progress:end --><!-- review:end -->"
        self.notes.research.write_text(text)
        with self.assertRaises(ValueError):
            reflect(self.notes, "100.1", lambda data: result(save=True))
        self.assertEqual(self.notes.research.read_text(), text)

    def test_research_selects_skills_from_descriptions(self):
        skill = (profiles.ROOT_DIR / ".agents/skills/seminar-slides/SKILL.md").read_text().strip()
        self.request("今の構成がよくわかんないから図示して", profile=self.profile)
        self.request("アーキテクチャ図で示して", profile=self.profile, ts="200.2")
        self.request("結果を数値だけで説明して", profile=self.profile, ts="201.1")
        self.request("構成図を描いて", profile=profiles.load("custom", {"work_dir": str(self.folder / "custom")}), ts="202.1")
        self.assertFalse(any(skill in run["system"] for run in self.runs()))
        self.assertEqual(["seminar-slides/SKILL.md" in run["system"] for run in self.runs()], [True, True, True, False])

    def test_duplicate_proposals_only_confirm_the_token_that_wrote_the_lesson(self):
        first, second = [reflect(self.notes, "100.1", lambda data: result(save=True))[1] for _ in range(2)]
        for kind in ("lesson", "rule"):
            self.assertTrue(self.notes.approve(first[kind], kind, "100.1"))
            self.assertFalse(self.notes.approve(second[kind], kind, "100.1"))
        self.assertTrue(self.notes.withdraw(first["lesson"]))
        self.assertNotIn(LESSON, self.notes.context()["lessons"])

    def materials(self, env):
        with mock.patch.dict(os.environ, env):
            return json.loads(experiment_commands.answer("agent-experiments --review", "C1:100.1", self.notes.work))

    def manual(self, **changes):
        return runner.ModelResult(f"{REVIEW_DIRECTIVE} {result(**changes)}", "original")

    def test_summary_checks_the_sources_without_editing_notes_or_proposing_rules(self):
        # 保存用の節が壊れていても、実験記録で確認できた回答は返せる。
        self.notes.research.write_text("研究の方針\n<!-- review:start -->")
        before = self.notes.snapshot()
        ledger = self.ledger.read_bytes()
        for index, fields in enumerate(({}, {"save": False}, {"save": "true"}, {"save": 1})):
            def execute(*args, fields=fields):
                self.materials(args[-1])
                return self.manual(**fields)

            with mock.patch.object(runner, "run_claude", side_effect=execute) as primary, \
                    mock.patch.object(runner, "read_only") as secondary, mock.patch.object(research, "write_atomic") as write:
                self.request("複数の比較で分かった点を教えて", ts=f"40{index}.1")
                primary.assert_called_once()
                secondary.assert_not_called()
                write.assert_not_called()
            self.assertEqual(self.posts()[-1], SUMMARY)
            self.assertEqual(self.blocks[-1]["elements"][0]["action_id"], "research_evidence")
        self.assertEqual(before, self.notes.snapshot())
        self.assertEqual(ledger, self.ledger.read_bytes())

    def test_summary_still_checks_the_original_measurements(self):
        def execute(*args):
            self.materials(args[-1])
            return self.manual(save=False)

        with mock.patch.object(runner, "run_codex", side_effect=execute), \
                mock.patch.object(research, "check_metrics", side_effect=research.UnverifiedMeasurement("private")) as check:
            self.request("総括して", model="sol")
        check.assert_called_once()
        self.assertIn("数値", self.posts()[-1])
        self.assertNotIn("private", self.posts()[-1])
        self.assertNotIn(SUMMARY, self.posts()[-1])
        self.assertFalse(self.blocks)

    def test_fresh_review_shares_only_the_approved_sentence(self):
        ledger = self.ledger.read_text()
        question = "今期の課題を振り返って研究メモにも残して"
        data = {}

        def execute(*args):
            data.update(self.materials(args[-1]))
            return self.manual(save=True)

        with mock.patch.object(runner, "read_only") as ask, mock.patch.object(runner, "run_claude", side_effect=execute) as primary:
            self.assistant.route(self.client, self.event, question, None)
        primary.assert_called_once()
        self.assertIn(question, primary.call_args.args[0])
        self.assertIn("research-review/SKILL.md", primary.call_args.args[3].prompt)
        self.assertNotIn(prompts.REVIEW_SKILL, primary.call_args.args[3].prompt)
        self.assertNotIn("version", data)
        self.assertNotIn(REVIEW_DIRECTIVE, self.posts()[0])
        self.assertEqual(self.posts(), [SUMMARY])
        self.writer.assert_not_called()
        ask.assert_not_called()
        for private in (RULE, LESSON, FIRST, LAST, "速度を優先"):
            self.assertNotIn(private, self.posts()[0])
        self.assertEqual(set(data["experiments"]), {FIRST, LAST})
        self.assertNotIn("別テーマ", str(data))
        self.assertEqual(self.ledger.read_text(), ledger)
        self.assertIn("速度を優先", self.notes.research.read_text())
        self.assertIn(LAST, self.notes.research.read_text())
        self.assertNotIn(RULE, self.notes.rules.read_text())
        self.assertFalse(self.notes.shared.exists())
        self.assertEqual(sessions.get("C1:100.1", "opus"), "original")
        self.assertNotIn(LESSON, str(self._read("traces.jsonl")))
        rule, share = (block["accessory"]["value"] for block in self.blocks if "accessory" in block)
        self.assertEqual(self.blocks[1]["accessory"]["confirm"]["text"]["text"], LESSON)
        token = share.split(":")[1]
        self.assertNotIn(token, self.posts()[0])
        self.choose(f"rule:{token}")
        self.choose(share, thread="100.2")
        self.choose(share, user="U2")
        self.assertFalse(self.notes.shared.exists())
        self.choose(share)
        undo = self.blocks[0]["elements"][0]["value"]
        self.choose(share)
        self.assertEqual(self.notes.shared.read_text().count(LESSON), 1)
        self.choose(rule)
        self.assertIn(RULE, self.notes.rules.read_text())
        other = replace(self.profile, work_dir=self.folder / "other")
        self.client.conversations_replies.return_value = {"messages": []}
        self.request(profile=other)
        prompt = self.runs()[-1]["prompt"]
        self.assertIn(LESSON, prompt)
        for phrase in (RULE, "速度を優先", "手法A", FIRST, token):
            self.assertNotIn(phrase, prompt)
        self.assertFalse(research.Notes(other, "C2", "U2").context()["lessons"])
        self.choose(undo)
        self.assertNotIn(LESSON, self.notes.context()["lessons"])
        self.assertFalse(self.notes.approve(token, "lesson", "100.1"))

    def test_default_report_delivers_once_without_extra_inference(self):
        folder = self.notes.work / "outbox/100.1/.experiments/C1/200.1"
        folder.mkdir(parents=True)
        (folder / "watch.json").write_text('{"name":"確認"}')
        (folder / "result.json").write_text('{"exit_code":0}')
        experiments.watch(channel="C1", thread_ts="100.1", ts="200.1", user="U1", folder=folder)
        with mock.patch.object(runner, "read_only") as ask:
            self.dispatch.run_turn(self.client, {**self.event, "report": True, "report_key": LAST}, "報告", "opus", profile=self.profile)
            ask.assert_not_called()
        [run] = self.runs()
        self.assertIn(str(folder), run["prompt"])
        self.assertIn(LAST, run["prompt"])
        self.assertNotIn(prompts.WATCHING_HINT, run["prompt"])
        self.assertNotIn(prompts.PLAN_HINT, run["system"])
        self.assertNotIn(prompts.EXPERIMENT_GUIDE, run["system"])
        self.assertNotIn(prompts.EXPERIMENT_INSTRUCTIONS, run["system"])
        self.assertEqual(self.posts(), ["返答"])
        self.assertNotIn("手法A", self.notes.research.read_text())
        [trace] = self._read("traces.jsonl")
        self.assertEqual([r["role"] for r in trace["runs"]], ["assistant"])
        self.assertEqual(sum(trace["stages_ms"].values()), trace["duration_ms"])
        self.assertIsNone(trace["interaction"])

    def test_held_report_does_not_replace_progress(self):
        profile = replace(self.profile, auto_review=True)
        previous = self.notes.snapshot()
        folder = self.notes.work / "outbox/100.1/.experiments/C1/200.1"
        folder.mkdir(parents=True)
        (folder / "watch.json").write_text('{"name":"確認"}')
        (folder / "result.json").write_text('{"exit_code":0}')
        experiments.watch(channel="C1", thread_ts="100.1", ts="200.1", user="U1", folder=folder)
        with mock.patch.object(runner, "run", return_value=runner.ModelResult("成功率99%")):
            self.dispatch.run_turn(self.client, {**self.event, "report": True, "report_key": LAST}, "報告", "opus", profile=profile)
        self.assertIn("保留", self.posts()[0])
        self.assertEqual(previous, self.notes.snapshot())

    def test_opt_in_review_once_even_when_slack_retries(self):
        self.profile = replace(self.profile, auto_review=True)
        self.ledger.write_text(f"<!-- research-agent:{FIRST} -->\n観測あり\n")
        folder = self.notes.work / "outbox/100.1/.experiments/C1/200.1"
        folder.mkdir(parents=True)
        (folder / "watch.json").write_text('{"name":"再実験"}')
        (folder / "result.json").write_text('{"exit_code":0}')
        experiments.watch(channel="C1", thread_ts="100.1", ts="200.1", user="U1", folder=folder)
        self.client.conversations_replies.return_value = {"messages": []}
        self.client.chat_getPermalink.return_value = {"permalink": "https://example.org"}
        with mock.patch.object(runner, "read_only", return_value=result()) as ask:
            with mock.patch("research_agent.infrastructure.slack.replies.reply", side_effect=RuntimeError("Slack")):
                notifications.notify_ready(self.client, self.dispatch.report_experiment)
                notifications.notifications._running[LAST].join(5)
            self.assertIn("research_evidence", str(experiments.load()[LAST]["report"]["blocks"]))
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            notifications.notify_ready(self.client, self.dispatch.report_experiment)
            ask.assert_not_called()
        self.assertNotIn("report", experiments.load()[LAST])
        self.assertEqual(len(self.runs()), 1)
        self.assertNotIn("研究の振り返り", self.posts()[0])
        self.assertNotIn("手法A", self.posts()[0])
        self.writer.assert_not_called()
        self.assertIn(self.posts()[0], self.notes.research.read_text())
        self.assertIn(LAST, self.notes.research.read_text())
        self.assertEqual(self.blocks[-1]["elements"][0]["action_id"], "research_evidence")

    def test_manual_review_requires_materials_from_this_run(self):
        before = self.notes.snapshot()
        with mock.patch.object(runner, "run_claude", return_value=self.manual()):
            self.request("研究を振り返って")
        self.assertEqual(before, self.notes.snapshot())
        self.assertEqual(self._read("traces.jsonl")[-1]["failure_stage"], "review")

    def test_review_can_end_with_the_finding(self):
        def execute(*args):
            self.materials(args[-1])
            return self.manual(save=True, caveat="", next="", rule="", lesson="")

        with mock.patch.object(runner, "run_claude", side_effect=execute):
            self.request("振り返りを研究メモに記録して")
        self.assertEqual(self.posts(), ["手法Aの改善は再現できない"])
        text = self.notes.research.read_text()
        self.assertIn("手法A", text)
        self.assertNotIn("注意点", text)
        self.assertNotIn("次の問い", text)

    def test_manual_review_rejects_stale_materials_and_invalid_output_privately(self):
        cases = [
            (self.ledger, self.manual(save=True), "最新版"),
            (self.notes.research, self.manual(save=True), "最新版"),
            (self.notes.rules, self.manual(), "最新版"),
            (None, self.manual(save=True, finding="MAE=900"), "数値"),
            (None, self.manual(sources=["C2:102.1:201.1"]), "引用した実験"),
            (None, runner.ModelResult(REVIEW_DIRECTIVE), "振り返り"),
            (None, runner.ModelResult("前置き\n" + self.manual().text), "形式"),
        ]
        for i, (path, reply, reason) in enumerate(cases):
            def execute(*args, path=path, reply=reply):
                self.materials(args[-1])
                if path:
                    path.write_text(path.read_text() + "訂正\n")
                return reply

            previous = self.notes.snapshot()
            with mock.patch.object(runner, "run_claude", side_effect=execute), mock.patch.object(runner, "read_only") as secondary:
                self.request("研究を振り返って", ts=f"29{i}.1")
                secondary.assert_not_called()
            current = self.notes.snapshot()
            self.assertEqual(tuple(value + ("訂正\n" if path == file else "") for value, file in
                                   zip(previous, (self.notes.research, self.notes.rules))), current)
            self.assertFalse(self.blocks)
            self.assertNotIn(LESSON, self.posts()[-1])
            self.assertNotIn(REVIEW_DIRECTIVE, self.posts()[-1])
            self.assertIn(reason, self.posts()[-1])
            if reason != "形式":
                self.assertIn("再実行せず", self.posts()[-1])
            self.assertEqual(self._read("traces.jsonl")[-1]["failure_stage"], "review")

    def test_correction_expires_pending_approval_but_new_unrelated_entries_do_not(self):
        self.ledger.write_text(f"<!-- research-agent:{FIRST} -->\n最初\n" + "長い記録" * 800 + f"\n<!-- research-agent:{LAST} -->\n比較\n")
        _, tokens = reflect(self.notes, "100.1", lambda data: result(save=True))
        with self.ledger.open("a") as f:
            f.write("<!-- research-agent:C1:100.1:300.1 -->\n追試\n")
        self.assertTrue(self.notes.approve(tokens["rule"], "rule", "100.1"))
        self.ledger.write_text(self.ledger.read_text().replace("比較", "比較\n訂正。測定を撤回"))
        self.assertFalse(self.notes.approve(tokens["lesson"], "lesson", "100.1"))
        self.assertFalse(self.notes.shared.exists())

    def test_target_preserves_measurements_while_history_stays_short(self):
        body = "条件" * 450 + " accuracy=67% " + "注記" * 1500
        ledger = f"<!-- research-agent:{FIRST} -->\n{body}\n<!-- research-agent:{LAST} -->\n{body}"
        entries = evidence(ledger, "C1", LAST)
        self.assertEqual(entries[LAST], body)
        self.assertLessEqual(len(entries[FIRST]), 1200)
        self.assertLessEqual(len(evidence(ledger, "C1", None, nightly=True)[LAST]), 1200)
        valid = result(sources=[LAST], finding="accuracy=67%")
        review = Review.parse(valid, entries, LAST)
        self.assertTrue(review)
        with self.assertRaises(ValueError):
            Review.parse(result(sources=[LAST], finding="accuracy=89%"), entries, LAST)

    def test_review_preserves_end_and_detects_edit_in_omitted_part(self):
        ledger = f"<!-- research-agent:{FIRST} -->\n" + "x"*30000 + "訂正。成功を撤回"
        initial = evidence(ledger, "C1", FIRST)
        self.assertIn("撤回", initial[FIRST])
        self.assertLessEqual(len(initial[FIRST]), 1200)
        self.assertNotEqual(initial, evidence(ledger[:1800] + "y" + ledger[1801:], "C1", FIRST))

    def test_nightly_advice_stays_in_the_review_without_rewriting(self):
        self.configure_night()
        self.writer.side_effect = RuntimeError
        with mock.patch.object(runner, "read_only", return_value=result(lesson="")):
            nightly.run_once(self.client, "2026-12-15", self.scope)
        self.assertEqual(self.posts(), [SUMMARY])
        self.writer.assert_not_called()
        self.assertEqual(self.blocks[-1]["elements"][0]["action_id"], "research_evidence")
        self.assertIn(RULE, self.notes.context()["research"])
        self.assertNotIn(RULE, self.notes.context()["rules"])
        self.assertFalse(self.notes.shared.exists())
        other = replace(self.profile, work_dir=self.folder / "other")
        self.assertNotIn(RULE, str(research.Notes(other, "C2", "U1").context()))

    def test_review_cannot_replace_decisions_or_overwrite_a_concurrent_edit(self):
        self.notes.research.write_text("F1を主指標とする")
        for i in range(2):
            reflect(self.notes, "100.1", lambda data, i=i: result(save=True, finding=f"観測{i}"))
        text = self.notes.research.read_text()
        self.assertEqual(text.count("F1を主指標とする"), 1)
        self.assertNotIn("観測0", text)
        self.assertIn("観測1", text)

        def change(data):
            self.notes.research.write_text("新しい方針")
            return result()

        with self.assertRaises(ValueError):
            reflect(self.notes, "100.1", change)
        self.assertEqual(self.notes.research.read_text(), "新しい方針")

    def test_optional_fields_do_not_prevent_saving_the_finding(self):
        finding = "結果" * 210
        raw = result(save=True, finding=finding, rule="規" * 301, lesson="line\nline", next=None)
        review, tokens = reflect(self.notes, "100.1", lambda data: raw)
        self.assertIn(finding, self.notes.research.read_text())
        self.assertEqual((review.rule, review.lesson, review.next_step), ("", "", ""))
        self.assertEqual(tokens, {})
        review, tokens = reflect(self.notes, "100.1", lambda data: result(save=True, rule="規" * 300, lesson="<@U1>"))
        self.assertEqual(set(tokens), {"rule"})

    def test_bad_evidence_unchanged_and_expired_proposals(self):
        original = self.notes.snapshot()
        for raw in (result(sources=["C2:102.1:201.1"]), result(sources=[FIRST]), "garbage", result(finding="<@U1>"), result(finding="")):
            with self.assertRaises(ValueError):
                reflect(self.notes, "100.1", lambda data, raw=raw: raw, LAST)
        self.assertEqual(reflect(self.notes, "100.1", lambda data: '{"unchanged":true}'), (None, {}))
        self.assertEqual(original, self.notes.snapshot())
        _, tokens = reflect(self.notes, "100.1", lambda data: result(save=True))
        with mock.patch.object(research.time, "time", return_value=9999999999):
            self.assertFalse(self.notes.approve(tokens["lesson"], "lesson", "100.1"))
        for changes in ({"sources": [LAST]}, {"lesson": "https://example.org"}, {"lesson": "実験値は0.8"}):
            self.assertFalse(Review.parse(result(**changes), self.notes.experiments(LAST), LAST).lesson)

    def test_no_implicit_sharing_between_researchers_or_through_symlinks(self):
        with mock.patch.object(profiles, "ALLOWED_USER_IDS", {"U1", "U2"}):
            self.assertIsNone(profiles.load("research").research_owner)
            self.assertEqual(profiles.load("research", {"research_owner": "U2"}).research_owner, "U2")
        self.notes.research.unlink()
        self.notes.research.symlink_to(self.ledger)
        with self.assertRaises(OSError):
            self.notes.context()
        with self.assertRaises(ValueError):
            research.Notes(profiles.load("custom", {"work_dir": str(self.folder / "custom")}), "C1", "U1")

    def test_disabled_review_skips_automatic_runs(self):
        self.profile = replace(self.profile, auto_review=False)
        event = {**self.event, "report": True, "report_key": LAST}
        folder = self.notes.work / "outbox/100.1/.experiments/C1/200.1"
        experiments.STATE_FILE.write_text(json.dumps({LAST: {"name": "実験", "user": "U1", "channel": "C1",
                                                              "thread_ts": "100.1", "folder": str(folder)}}))
        with mock.patch.object(runner, "read_only") as ask:
            self.dispatch.run_turn(self.client, event, "報告", "opus", profile=self.profile)
            ask.assert_not_called()

    def test_manual_intent_comes_from_the_assistant_not_a_keyword(self):
        with mock.patch.object(runner, "read_only") as ask:
            self.assistant.route(self.client, self.event, "研究を振り返って", None)
            self.assertIn("研究を振り返って", self.runs()[0]["prompt"])
            ask.assert_not_called()

    def test_normal_conversation_never_confirms_a_lesson(self):
        self.client.conversations_replies.return_value = {"messages": []}
        _, tokens = reflect(self.notes, "100.1", lambda data: result(save=True))
        self.assistant.route(self.client, self.event, "OK", None)
        self.assertFalse(self.notes.shared.exists())
        self.assertTrue(self.notes.approve(tokens["lesson"], "lesson", "100.1"))

    def test_history_limit_keeps_the_experiment_being_reviewed(self):
        ledger = "".join(f"<!-- research-agent:C1:1.1:{i}.1 -->\n実験\n" for i in range(30))
        entries = evidence(ledger, "C1", "C1:1.1:0.1")
        self.assertIn("C1:1.1:0.1", entries)
        self.assertEqual(len(entries), 21)

    def test_manual_sections_do_not_become_evidence_for_the_previous_run(self):
        ledger = (f"<!-- research-agent:{FIRST} -->\n## 先の比較\n結果\n### 補足\n条件\n"
                  f"## 後日の再集計\n別の結果\n<!-- research-agent:{LAST} -->\n## 次の比較\n新しい結果\n")
        self.assertEqual(evidence(ledger, "C1", FIRST), {FIRST: "## 先の比較\n結果\n### 補足\n条件", LAST: "## 次の比較\n新しい結果"})

    def test_codex_review_has_no_resume_or_workspace_writes(self):
        def execute(prompt, session, model, profile, on_event, **kwargs):
            self.assertIsNone(session)
            self.assertNotEqual(profile.work_dir, self.notes.work)
            config = tomllib.loads("\n".join(codex._config_overrides(profile)))
            self.assertFalse(config["permissions"]["slack"]["network"]["enabled"])
            self.assertNotIn("write", config["permissions"]["slack"]["filesystem"].values())
            self.assertEqual(config["web_search"], "disabled")
            self.assertFalse(config["features"]["apps"])
            cmd = codex._command(profile, model, {}, None, self.folder / "journal", self.folder / "output", ephemeral=kwargs["ephemeral"])
            self.assertIn("--ephemeral", cmd)
            self.assertIn("features.shell_tool=false", cmd)
            self.assertIn("features.view_image=false", cmd)
            self.assertNotIn("resume", cmd)
            return runner.ModelResult("ok")

        with mock.patch.object(runner, "run_codex", execute):
            self.assertEqual(runner.read_only("資料", prompts.REVIEW_SKILL, catalog.current()["sol"], mock.Mock()), "ok")
        with mock.patch.object(runner, "write_without_tools", return_value="ok") as ask:
            self.assertEqual(runner.read_only("資料", prompts.REVIEW_SKILL, catalog.current()["opus"], mock.Mock()), "ok")
            ask.assert_called_once()
