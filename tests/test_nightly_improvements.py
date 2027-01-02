"""架空の会話を夜間の棚卸しと改善案の承認に通す。CLI と Slack は模擬する。"""

import json
import sqlite3
from contextlib import closing
from unittest.mock import Mock, patch

from slack_sdk.errors import SlackApiError

from bot_case import MIDNIGHT, NightlyCase, config, require_local_socket
from src import claude, codex, controls, memory, nightly_changes, profiles, reply_records, request_tools
from src import research_review, scheduler, weekly_report
from src.memory_store import Store
from src.turn import serve_tools

IDEA = dict(kind="instruction", action="add", basis="explicit", reason="条件をそろえると差を読み取れた。",
            instruction="比較表では条件と単位をそろえる。")


class NightlyImprovementsTest(NightlyCase):
    def setUp(self):
        super().setUp()
        self.due = self.store.list("U1", "C9", "rating-review")[0]["next_at"]
        self.client.auth_test.return_value = {"bot_id": "B1", "user_id": "UB"}
        self.info = {c: {"id": c, "name": c, "is_member": True, "is_private": False, "is_ext_shared": False}
                     for c in ("C1", "C9")}
        self.client.conversations_info.side_effect = lambda channel: {"channel": self.info[channel]}
        self.client.conversations_replies.side_effect = self.messages
        self.client.chat_postMessage.side_effect = lambda **kw: {"ts": "5.1", "channel": kw["channel"]}
        entries = []
        for channel, model in (("C1", "astra"), ("C9", "opus")):
            folder = self.root / channel
            folder.mkdir()
            entries.append((channel, dict(profile="research", model=model, work_dir=folder)))
        self.enterContext(patch.object(profiles, "entries", return_value=entries))
        self.turn.return_value = (json.dumps({"proposal": IDEA}), "unused", False)

    def track(self, channel="C1"):
        profile = profiles.from_info(self.info[channel])
        ts = f"{MIDNIGHT - 90}.1"
        research_review.track(channel, "U1", controls.scope(profile), ts, ts)

    @staticmethod
    def messages(channel, ts, **kw):
        return {"messages": [
            {"user": "U1", "ts": ts, "text": "架空の結果を比較するための依頼です"},
            {"bot_id": "B1", "thread_ts": ts, "ts": f"{MIDNIGHT - 60}.1", "text": "非公開の回答" + channel},
            {"user": "U1", "thread_ts": ts, "ts": f"{MIDNIGHT - 30}.1", "text": "単位をそろえてほしい"},
        ]}

    def night(self, day=0):
        run = self.store.claim(self.due + day * 86400)
        scheduler.execute(self.client, self.store, run)
        self.assertIsNone(self.store.take_ready(self.due + day * 86400))
        with closing(sqlite3.connect(self.store.path)) as db:
            status, result = db.execute("SELECT status,result FROM runs WHERE run_id=?", (run["run_id"],)).fetchone()
            self.assertIsNone(result)
            return status

    def test_conversation_updates_common_guidance_without_a_post_and_admin_can_undo(self):
        self.track()
        self.assertEqual(self.night(), "reviewed")
        self.assertEqual(self.night(1), "skipped")
        self.turn.assert_called_once()
        body, profile, usage, env = self.turn.call_args.args
        self.assertEqual((usage.model, profile.name), ("opus", "nightly-review"))
        self.assertTrue(profile.transient)
        self.assertEqual(env["AGENT_THREAD"], usage.key)
        self.assertFalse(profile.work_dir.exists())
        self.assertEqual(profile.request_dir, profile.work_dir)
        self.assertIn("架空の結果", body)
        self.assertIn("非公開の回答C1", body)
        self.assertIn("単位をそろえてほしい", body)
        self.assertNotIn("U1", body)
        self.assertNotIn("評価", json.loads(body))
        self.client.chat_postMessage.assert_not_called()
        self.assertEqual(nightly_changes.rules(), [IDEA["instruction"]])
        for channel in ("C1", "C9"):
            output = controls.improved(profiles.from_info(self.info[channel]), channel)
            self.assertIn(IDEA["instruction"], output.prompt)
            self.assertIn("未評価", output.prompt)
        self.assertFalse(controls.improvements().active("C1"))
        admin = profiles.from_info(self.info["C9"])
        args = (self.client, "U1", "C9", controls.scope(admin), admin)
        seen = set()
        row, = json.loads(nightly_changes.tool(*args, seen))["changes"]
        self.assertEqual(row["text"], IDEA["instruction"])
        self.assertNotIn("U1", str(row))
        for word in ("架空の結果", "非公開の回答", "単位をそろえてほしい"):
            for path in self.root.rglob("*"):
                if path.is_file():
                    self.assertNotIn(word.encode(), path.read_bytes())
        with self.assertRaises(ValueError):
            nightly_changes.tool(*args, set(), undo=row["id"])
        with self.assertRaises(ValueError):
            nightly_changes.tool(self.client, "U2", *args[2:], seen, undo=row["id"])
        weekly = str(nightly_changes.weekly({}, self.due, self.due + 1))
        self.assertIn("共通の指針 1件", weekly)
        self.assertNotIn(IDEA["instruction"], weekly)
        nightly_changes.tool(*args, seen, undo=row["id"])
        self.assertFalse(nightly_changes.rules())
        self.assertFalse(nightly_changes.weekly({}, self.due, self.due + 1))

    def test_explicit_shared_fact_stays_local_and_can_be_undone_from_chat(self):
        require_local_socket(self.root)
        notes = Store(self.root / "memory")
        self.enterContext(patch.multiple(memory, _store=notes, _team="T1"))
        self.client.conversations_members.return_value = {"members": ["U1"]}
        self.track()
        fact = "測定室は前日までに予約する。"
        messages = self.messages("C1", f"{MIDNIGHT - 90}.1")
        messages["messages"][-1]["text"] = "このチャンネルの決まりです。" + fact
        self.client.conversations_replies.side_effect = lambda **kw: messages
        self.turn.return_value = json.dumps({"proposal": IDEA | dict(kind="shared", instruction=fact)}), None, False
        self.assertEqual(self.night(), "reviewed")
        self.client.chat_postMessage.assert_not_called()
        self.client.chat_postEphemeral.assert_not_called()
        target = controls.scope(profiles.from_info(self.info["C1"]))
        self.assertEqual([v["text"] for v in notes.shared("T1", "C1", target)], [fact])
        self.assertFalse(notes.shared("T1", "C9", target))
        weekly = weekly_report.totals(self.client, self.store, self.due + 1, "Asia/Tokyo", scheduled=True)
        self.assertIn("共有事項 1件", weekly)
        self.assertNotIn(fact, weekly)
        self.assertNotIn("C1", weekly)
        memories = memory.prepare(self.client, "U1", "C1", target, interactive=True)
        directory, env = self.root / "request", {}
        directory.mkdir()
        context, _ = controls.prepare(directory, "U1", "C1", "10.1", target, research=True, memories=memories)
        with serve_tools(self.client, "C1", "U1", {"U1"}, target, directory, context, env,
                         memories=memories, request_ts="10.1"):
            def call(**args):
                result = request_tools._call(directory, context, "nightly_changes", args, env[request_tools.READER_KEY])
                return json.loads(result["content"][0]["text"])

            row, = call()["changes"]
            self.assertTrue(memories.restricted)
            self.assertEqual(row["text"], fact)
            self.assertEqual(call(undo=row["id"]), {"undone": row["id"]})
        self.assertFalse(notes.shared("T1", "C1", target))
        self.assertFalse(nightly_changes.weekly({"C1": target}, self.due, self.due + 1))

    def test_historical_votes_remain_untouched_without_triggering_a_review(self):
        path = self.root / "ratings.sqlite3"
        reply_records.register("C1", "1.1", "2.1", "old")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE ratings(channel, message_ts, user_id, value, action_ts, reviewed_ts)")
            db.execute("INSERT INTO ratings VALUES ('C1', '2.1', 'U1', 'down', 10, NULL)")
        reply_records.register("C1", "1.1", "3.1", "new")
        self.assertEqual(self.night(), "skipped")
        self.assertFalse(self.client.mock_calls)
        self.turn.assert_not_called()
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT action_ts, reviewed_ts FROM ratings").fetchall(), [(10, None)])

    def test_personal_preference_does_not_displace_a_separate_research_lesson(self):
        preference = "最初に結論を書く"
        proposal = IDEA | {"kind": "lesson"}
        result = {"preferences": {"P1": preference}, "question": preference, "proposal": proposal}
        _, local, admin = research_review._parse(json.dumps(result), {"実験": [], "教訓": {}}, {})
        self.assertEqual(local["lesson"], IDEA["instruction"])
        self.assertNotIn("question", local)
        self.assertIsNone(admin)
        result["proposal"] = IDEA | {"instruction": preference}
        self.assertEqual(research_review._parse(json.dumps(result), {"実験": []}, {}), ([], {}, None))

    def test_review_does_not_mix_channels_and_routes_code_to_existing_review(self):
        self.track()
        self.track("C9")
        self.turn.side_effect = [('{}', None, False),
                                 (json.dumps({"proposal": IDEA | dict(kind="code", basis="inferred")}), None, False)]
        self.assertEqual(self.night(), "sent")
        first, second = self.turn.call_args_list
        self.assertEqual((first.args[2].model, second.args[2].model), ("opus", "opus"))
        self.assertNotIn("非公開の回答C9", first.args[0])
        self.assertNotIn("非公開の回答C1", second.args[0])
        self.client.chat_postMessage.assert_called_once()
        card = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("AIの推測", str(card))
        self.assertEqual(card["blocks"][-1]["elements"][0]["action_id"], "improvement_code")

    def test_pending_changes_are_comparison_material_only_for_their_source_and_visible_admin(self):
        self.track()
        rule = "図と表にはそれぞれ測定に使った単位を明記する。"
        with controls.improvements()._db(write=True) as db:
            db.executemany("""INSERT INTO improvements
                (id,admin,source,state,message_ts,instruction,reason,requester)
                VALUES (?,?,?,?,?,?,'読み比べるため。','U2')""", [
                ("first", "C9", "C1", "pending", "1.1", rule),
                ("second", "C9", "C1", "proposed", "1.2", "図を保存できるようにする。"),
                ("other", "C9", "C2", "pending", "1.3", "別研究の要望"),
                ("old", "C8", "C1", "pending", "1.4", "旧管理先への要望"),
                ("rejected", "C9", "C1", "reject", "1.5", "却下済み"),
                ("unsafe", "C9", "C1", "pending", "1.6", "通知先は @here"),
                ("unsent", "C9", "C1", "pending", None, "送信未確認"),
            ])
        # 同じ文言を含んでいても、新しい判断材料を加えた別の変更案を送れる。
        self.turn.return_value = (json.dumps({"proposal": IDEA | {
            "instruction": rule + "換算した場合は元の単位も併記する。"}}), None, False)
        self.assertEqual(self.night(), "reviewed")
        payload = json.loads(self.turn.call_args.args[0])
        pending = payload["管理者の確認待ち"]
        self.assertEqual([p["内容"] for p in pending], ["図を保存できるようにする。", rule])
        self.assertNotIn("U2", str(pending))
        self.assertFalse(payload["管理者の指示"])
        self.assertIn("換算した場合", str(nightly_changes.rules()))
        self.client.chat_postMessage.assert_not_called()
        self.assertFalse(controls.improvements().active("C1"))

    def test_private_research_can_review_locally_without_sharing(self):
        with controls.improvements()._db(write=True) as db:
            db.execute("""INSERT INTO improvements(id,admin,source,state,message_ts,instruction,reason)
                          VALUES ('first','C9','C1','pending','1.1','共有済みの提案','当時は公開')""")
        self.info["C1"]["is_private"] = True
        self.track()
        self.assertEqual(self.night(), "reviewed")
        self.assertEqual(self.turn.call_args.args[2].model, config.MODELS["astra"]["id"])
        self.assertFalse(json.loads(self.turn.call_args.args[0])["管理者に提案可能"])
        self.assertNotIn("共有済みの提案", self.turn.call_args.args[0])
        self.assertFalse(nightly_changes.rules())
        self.client.chat_postMessage.assert_not_called()

    def test_access_checked_before_analysis_and_again_before_posting(self):
        self.track()
        self.info["C1"]["is_ext_shared"] = True
        self.assertEqual(self.night(), "access_changed")
        self.turn.assert_not_called()
        self.client.conversations_replies.assert_not_called()
        self.info["C1"]["is_ext_shared"] = False

        def revoke(*args):
            self.info["C9"]["is_member"] = False
            return json.dumps({"proposal": IDEA}), None, False

        self.turn.side_effect = revoke
        self.assertEqual(self.night(1), "access_changed")
        self.client.chat_postMessage.assert_not_called()

    def test_revoke_researcher_during_final_sharing_check(self):
        self.track()

        def info(channel):
            if channel == "C9":
                config.ALLOWED_USER_IDS.remove("U1")
            return {"channel": self.info[channel]}

        def revoke_on_submit(*args):
            self.client.conversations_info.side_effect = info
            return self.turn.return_value

        self.turn.side_effect = revoke_on_submit
        self.assertEqual(self.night(), "access_changed")
        self.client.chat_postMessage.assert_not_called()

    def test_message_marked_private_during_analysis_is_not_forwarded(self):
        self.track()
        private = set()

        def changed(*args):
            private.add(f"{MIDNIGHT - 30}.1")
            return self.turn.return_value

        self.turn.side_effect = changed
        with patch("src.memory.excluded", side_effect=lambda channel, ts: ts in private):
            self.assertEqual(self.night(), "access_changed")
        self.client.chat_postMessage.assert_not_called()

    def test_transient_and_invalid_results_retry_without_exposing_content(self):
        self.track()
        self.client.conversations_replies.side_effect = SlackApiError("secret", {"error": "ratelimited"})
        with self.assertLogs("src.research_review", "WARNING") as logs:
            self.assertEqual(self.night(), "failed")
            self.client.conversations_replies.side_effect = self.messages
            for day, bad in enumerate(("secret", "https://example.test", "架空の結果を比較するための依頼です"), 1):
                text = bad if day == 1 else json.dumps({"proposal": IDEA | dict(instruction=bad)})
                self.turn.return_value = text, None, False
                self.assertEqual(self.night(day), "failed")
        self.assertNotIn("secret", str(logs.output))
        self.client.chat_postMessage.assert_not_called()

    def test_only_confirmed_unsent_proposals_are_retried(self):
        self.track()
        self.turn.return_value = json.dumps({"proposal": IDEA | {"kind": "code"}}), None, False
        with (patch("src.improvements.Improvements._db", side_effect=sqlite3.OperationalError("locked")),
              self.assertLogs("src", "WARNING")):
            self.assertEqual(self.night(), "failed")
        self.client.chat_postMessage.assert_not_called()
        for day, error in enumerate((SlackApiError("limit", {"error": "ratelimited"}), ConnectionRefusedError()), 1):
            self.client.chat_postMessage.side_effect = error
            with self.subTest(error=error), self.assertLogs("src.improvements", "WARNING"):
                self.assertEqual(self.night(day), "failed")
        self.client.chat_postMessage.side_effect = TimeoutError()
        with self.assertLogs("src.improvements", "WARNING"):
            self.assertEqual(self.night(3), "unconfirmed")
        self.assertEqual(self.night(4), "skipped")
        self.assertEqual(self.client.chat_postMessage.call_count, 3)

    def test_both_clis_get_only_the_nightly_reader_and_no_persistent_session(self):
        def review(payload, profile, usage, env):
            context = json.loads((profile.request_dir / "context.json").read_text())
            self.assertEqual({t["name"] for t in request_tools._tools(context)},
                             {"search_experiments", "read_metrics"})
            return self.turn.return_value

        self.turn.side_effect = review
        self.track()
        self.assertEqual(self.night(), "reviewed")
        profile = self.turn.call_args.args[1]
        with patch.object(codex, "CODEX_BIN", "/bin/true"):
            cmd = codex.command("test", profile, None)
        for flag in ("--ephemeral", "shell_tool", "unified_exec", 'web_search="disabled"'):
            self.assertIn(flag, cmd)
        self.assertEqual([arg.split("=")[0] for arg in cmd if arg.startswith("mcp_servers.")],
                         ["mcp_servers.requests"])
        with patch.object(claude, "stream") as stream:
            claude.run_claude("text", None, "test", profile, Mock())
        cmd = stream.call_args.args[0]
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertEqual(list(json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"]), ["requests"])
        self.assertIn("--strict-mcp-config", cmd)
        self.assertIn("--no-session-persistence", cmd)
