"""同じスレッドで二人がモデルを切り替えても、個人の情報を混ぜない。"""

import json
from unittest.mock import MagicMock, patch

from bot_case import BotTestCase, config
from src import controls, memory, memory_store, memory_ui, profiles, replies, request_tools, sessions, slack_reader, threadstate
from src.memory_store import Store


class MemoryTurnsTest(BotTestCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.folder / "memory")
        self.enterContext(patch.multiple(memory, _store=self.store, _team="T1"))
        self.addCleanup(memory._hidden.cache_clear)
        allowed = {"U1", "U2"}
        self.enterContext(patch.multiple(config, ALLOWED_USER_IDS=allowed, ADMIN_CHANNEL_ID="C1",
                                         ADMIN_USER_IDS={"U2"}))
        self.client = MagicMock()
        self.info = dict(id="C1", name="aoba", is_member=True, is_ext_shared=False, context_team_id="T1")
        self.client.conversations_info.return_value = {"channel": self.info}
        self.client.conversations_members.return_value = {"members": list(allowed)}
        self.client.conversations_replies.return_value = {"messages": []}
        self.client.chat_postMessage.return_value = {"ts": "201.1"}
        self.profile = profiles.load("default", {"work_dir": str(self.folder / "workspace")})
        self.enterContext(patch.object(profiles, "from_info", return_value=self.profile))
        self.target = controls.scope(self.profile)
        self.enterContext(patch.object(self.bot, "StatusReporter"))

    def ask(self, user, ts, text, run, model="opus"):
        event = {"channel": "C1", "thread_ts": "100.1", "ts": ts, "user": user}
        with patch.multiple(self.bot, run_claude=run, run_codex=run):
            self.bot.handle_request(self.client, event, text, model)

    def tools(self, profile, env):
        root = profile.request_dir
        context = json.loads((root / "context.json").read_text())

        def call(name, *, denied=False, **args):
            reply = request_tools._call(root, context, name, args, env[request_tools.READER_KEY])
            self.assertEqual(reply["isError"], denied, reply)
            if not denied and args.get("kind") != "share":
                return json.loads(reply["content"][0]["text"])
        return call

    def share(self, text):
        proposal = self.store.save("T1", "U1", "shared", text, targets={"C1": self.target}, source=f"C1:{self.target}")
        return self.store.decide("T1", "U2", proposal["id"], proposal["version"], True)

    def test_channel_memory_is_an_ordinary_question_even_when_empty(self):
        self.store.save("T1", "U1", "shared", "承認待ち", targets={"C1": self.target})
        self.store.save("T1", "U2", "personal", "個別の好み")
        seen = []

        def run(prompt, resume, model, profile, on_event, env):
            items = self.tools(profile, env)("read_memory")["items"]
            seen.append([item["text"] for item in items])
            return (seen[-1][0] if items else "共有中のメモリーはありません。"), "session", False

        self.ask("U1", "101.1", "今のメモリにはなんて書いてある", run)
        self.assertIn("共有中のメモリーはありません", self.client.chat_postMessage.call_args.kwargs["text"])
        self.share("機器の担当は南さん")
        self.ask("U1", "102.1", "このチャンネルで共有してることは？", run)
        self.assertEqual(seen, [[], ["機器の担当は南さん"]])
        posted = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(posted["thread_ts"], "100.1")
        self.assertIn("機器の担当は南さん", posted["text"])
        self.assertNotIn("button", str(posted.get("blocks")))
        self.client.chat_postEphemeral.assert_not_called()
        event = {"channel": "C1", "user": "U1", "text": "<@UBOT> メモリー", "ts": "103.1"}
        with patch.object(self.bot, "accept", return_value=True), patch.object(self.bot, "route") as route:
            self.bot.on_mention(event, self.client)
            self.assertEqual(route.call_args.args[2], "メモリー")

    def test_model_answers_settings_and_shared_memory_in_thread_with_only_current_records(self):
        self.store.save("T1", "U1", "personal", "ユウさん", section="呼び名", use="style", targets={"C1": self.target})
        self.store.save("T1", "U1", "personal", "比較は表で")
        self.store.save("T1", "U2", "personal", "他の人の設定")
        self.store.save("T1", "U1", "personal", "他の研究の設定", targets={"C2": "other"})
        self.store.save("T1", "U1", "shared", "承認待ち", targets={"C1": self.target})
        proposal = self.store.save("T1", "U2", "shared", "ゼミは金曜", targets={"C1": self.target, "C2": "other"},
                                   expires=memory_ui._expiry("2099-12-31", 0))
        self.store.decide("T1", "U2", proposal["id"], proposal["version"], True)

        seen = {}
        answer = "ユウさんとお呼びします。比較は表でまとめます。ゼミは金曜日です。"

        def run(prompt, resume, model, profile, on_event, env):
            call = self.tools(profile, env)
            for scope in ("shared", "personal"):
                seen[scope] = call("read_memory", scope=scope)["items"]
            seen["refs"] = threadstate.get(self.KEY)["turns"]["101.1"]["memory"]
            return answer, "session", False

        self.ask("U1", "101.1", "僕の呼び名と返信の好み、ゼミの曜日は？", run, model="astra")
        self.assertTrue(memory.excluded("C1", "101.1"))
        self.assertTrue(memory.excluded("C1", "201.1"))
        self.assertEqual(len(seen["refs"]["settings"]), 2)
        self.assertEqual(len(seen["refs"]["shared"]), 1)
        self.assertNotIn("ユウさん", str(seen["refs"]))
        self.client.chat_postEphemeral.assert_not_called()
        card = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(card["thread_ts"], "100.1")
        self.assertIn(answer, card["text"])
        self.assertEqual([(i["use"], i["text"], i["audience"]) for i in seen["personal"]],
                         [("style", "ユウさん", "here"), ("context", "比較は表で", "all")])
        self.assertEqual([(i["text"], i["expires_on"]) for i in seen["shared"]], [("ゼミは金曜", "2099-12-31")])
        for text in ("C2", "承認待ち", "他の人の設定", "他の研究の設定", "button"):
            self.assertNotIn(text, str((card, seen)))
        self.assertNotIn(answer, str(threadstate.get(self.KEY)))
        self.assertNotIn("session", str(sessions.get(self.KEY)))
        scheduled = memory.prepare(self.client, "U1", "C1", self.target)
        with self.assertRaises(ValueError):
            scheduled.read(self.client, scope="personal")
        with patch.object(memory_store, "open_memory", wraps=memory_store.open_memory) as opened:
            ctx = memory.prepare(self.client, "U1", "C1", self.target, interactive=True)
            self.assertEqual(opened.call_count, 1)
        ctx.read(self.client, scope="personal")
        nickname = next(i for i in self.store.personal("T1", "U1") if i["section"] == "呼び名")
        self.store.delete("T1", "U1", nickname["id"], nickname["version"])
        with self.assertRaises(PermissionError):
            memory.check(self.client, "U1", "C1", self.target, ctx.refs)

    def test_personal_request_and_every_reply_chunk_stay_out_of_other_peoples_reviews(self):
        messages = [dict(ts="100.1", user="U1", text="研究の問い"), dict(ts="101.1", user="U2", text="呼び名を登録して")]
        self.client.auth_test.return_value = {"bot_id": "B1"}
        self.client.conversations_replies.return_value = {"messages": messages}

        def post(**data):
            ts = f"{100 + len(messages)}.1"
            messages.append(dict(data, bot_id="B1", ts=ts))
            if ts == "103.1":
                raise TimeoutError
            return {"ts": ts}

        def run(prompt, resume, model, profile, on_event, env):
            self.tools(profile, env)("manage_memory", kind="personal", text="ユウさん", basis="stated")
            return "ユウさんと呼びます", "session", False

        self.client.chat_postMessage.side_effect = post
        with patch.object(config, "SLACK_CHUNK", 3):
            self.ask("U2", "101.1", messages[1]["text"], run)
        self.assertEqual([m["text"] for m in messages[2:]], ["ユウさ", "んと呼", "びます"])
        self.assertTrue(all(memory.excluded("C1", m["ts"]) for m in messages[1:]))
        messages.append(dict(thread_ts="100.1", ts="105.1", bot_id="B1", text="実験の結果"))
        reviewed = set()
        samples = slack_reader.nightly_conversations(
            self.client, "C1", {"U1", "U2"}, [("100.1", "U1")], after=100, until=106, reviewed=reviewed)
        self.assertEqual(reviewed, {"100.1", "105.1"})
        self.assertEqual([m["本文"] for m in samples[0]["会話"]], ["研究の問い", "実験の結果"])

    def test_personal_reply_stays_excluded_when_setting_is_deleted_before_confirmation(self):
        self.client.auth_test.return_value = {"bot_id": "B1"}
        self.client.chat_postMessage.side_effect = TimeoutError

        def run(prompt, resume, model, profile, on_event, env):
            self.tools(profile, env)("read_memory", scope="personal")
            return "3年生です", "session", False

        for chunk, ts, post_ts, complete in [(3, "101.1", "102.1", False), (100, "103.1", "104.1", True)]:
            with self.subTest(complete=complete), patch.object(config, "SLACK_CHUNK", chunk):
                self.client.reset_mock()
                item = self.store.save("T1", "U2", "personal", "3年生")
                self.ask("U2", ts, "僕の学年は？", run)
                reply = threadstate.get(self.KEY)["replies"][ts]
                post = dict(self.client.chat_postMessage.call_args.kwargs, ts=post_ts, bot_id="B1")
                self.client.conversations_replies.return_value = {"messages": [post]}
                self.assertFalse(memory.excluded("C1", post_ts))
                self.assertEqual(slack_reader.nightly_conversations(
                    self.client, "C1", {"U1", "U2"}, [("100.1", "U1")], after=100, until=106), [])
                self.store.delete("T1", "U2", item["id"], item["version"])
                outbox = self.profile.work_dir / "outbox" / f"reply-C1-{ts}"
                outbox.mkdir(parents=True, exist_ok=True)
                (outbox / "private.csv").write_text("3年生")
                sent = replies.deliver(self.client, self.KEY, ts, reply, config.ALLOWED_USER_IDS, retry=True)
                self.assertEqual(sent, complete)
                self.assertEqual(threadstate.get(self.KEY)["deliveries"][ts]["status"],
                                 "sent" if complete else "access_changed")
                self.assertTrue(memory.excluded("C1", post_ts))
                self.client.chat_postMessage.assert_called_once()
                self.client.files_upload_v2.assert_not_called()
                self.assertEqual(self.client.chat_postEphemeral.called, not complete)

    def test_unreadable_shared_record_does_not_block_personal_update_reply(self):
        self.share("共有事項")
        self.store.save("T1", "U1", "personal", "表を使う", use="style")
        record = self.folder / "memory/T1/workspace/MEMORY.md"
        record.write_text(record.read_text() + "未対応の書式\n")

        def run(prompt, resume, model, profile, on_event, env):
            self.assertIn("表を使う", profile.turn_hint)
            self.tools(profile, env)("manage_memory", kind="personal", text="結論から伝える", basis="stated")
            return "結論から伝えるようにします。", "session", False

        self.ask("U1", "101.1", "結論から伝えて", run)
        self.assertEqual([row["text"] for row in self.store.personal("T1", "U1")], ["表を使う", "結論から伝える"])
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["text"], "結論から伝えるようにします。")

    def test_multiline_setting_from_the_old_editor_can_be_forgotten(self):
        text = "表で比較する。\n結論は先に。"
        self.store.save("T1", "U1", "personal", text)

        def run(prompt, resume, model, profile, on_event, env):
            call = self.tools(profile, env)
            call("read_memory", scope="personal")
            call("manage_memory", kind="personal", action="forget", basis="stated", previous=text)
            return "以前の好みを削除しました。", "session", False

        self.ask("U1", "101.1", "この好みを忘れて", run)
        self.assertEqual(self.store.personal("T1", "U1"), [])
        self.assertNotIn(text, str(self.client.chat_postMessage.call_args))
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["thread_ts"], "100.1")
        self.client.chat_postEphemeral.assert_not_called()

    def test_name_and_style_are_saved_in_one_turn_and_can_be_confirmed_after_switching_models(self):
        results = []
        def run(prompt, resume, model, profile, on_event, env):
            call = self.tools(profile, env)
            if not results:
                results.append(call("manage_memory", kind="personal", text="ユウさん", use="style", section="呼び名", basis="stated"))
                results.append(call("manage_memory", kind="personal", text="親しげに話す", use="style", section="話し方", basis="stated"))
                return "ユウさん、これからは気軽に話すね。", "first", False
            results.append(call("read_memory", scope="personal")["items"])
            results.append(call("read_memory"))
            results.append(profile.turn_input(prompt))
            return "呼び名と話し方の両方を覚えてるよ。", "second", False

        self.ask("U1", "100.1", "ユウさんと呼んで。親しげに話して", run)
        self.assertEqual([r["section"] for r in results], ["呼び名", "話し方"])
        self.assertEqual(self.client.chat_postMessage.call_count, 1)
        posted = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(posted["thread_ts"], "100.1")
        self.assertEqual(str(posted["blocks"]).count("ユウさん"), 1)
        self.assertTrue(memory.excluded("C1", "100.1"))
        self.assertNotIn("ユウ", str(threadstate.get(self.KEY)))
        self.assertNotIn("first", str(sessions.get(self.KEY)))
        self.ask("U1", "101.1", "メモリー更新された？", run, model="astra")
        self.assertEqual({i["text"] for i in results[2]}, {"ユウさん", "親しげに話す"})
        self.assertTrue(results[3]["personal_available"])
        self.assertEqual(results[3]["items"], [])
        self.assertIn("親しげに話す", results[4])
        self.assertIn("ユウさん", results[4])
        self.client.chat_postEphemeral.assert_not_called()
        self.assertFalse(self.store.personal("T1", "U2"))

    def test_settings_reuse_only_the_same_speakers_session_and_version(self):
        pref = self.store.save("T1", "U1", "personal", "表で比較する", use="style")
        self.store.save("T1", "U1", "personal", "ユウさん", section="呼び名", use="style", targets={"C1": self.target})
        seen = []

        def run(prompt, resume, model, profile, on_event, env):
            seen.append((resume, profile.turn_input(prompt)))
            return "回答", "session", False

        self.ask("U1", "101.1", "比較して", run)
        posted = self.client.chat_postMessage.call_args.kwargs
        self.assertNotIn("ユウさん", str(posted["blocks"]))
        self.assertIn("ユウさん", seen[0][1])
        self.assertNotIn("ユウさん", posted["text"])
        self.ask("U1", "102.1", "続けて", run)
        self.store.save("T1", "U1", "personal", "箇条書きで比較する", id=pref["id"], version=pref["version"])
        self.ask("U1", "103.1", "もう一度", run)
        self.ask("U2", "104.1", "続けて", run)
        self.assertEqual([item[0] for item in seen], [None, "session", None, None])
        self.assertIn("表で比較する", seen[0][1])
        self.assertIn("箇条書きで比較する", seen[2][1])
        self.assertNotIn("箇条書きで比較する", seen[3][1])
        self.assertNotIn("表で比較する", str(sessions.get(self.KEY)))
        self.assertNotIn("ユウさん", str(self.client.chat_postMessage.call_args))
        self.assertNotIn("ユウさん", str(threadstate.get(self.KEY)))

    def test_cross_channel_style_is_automatic_and_background_requires_personal_read(self):
        original = memory.prepare(self.client, "U1", "C1", self.target, interactive=True)
        memory_ui.change(original, self.client, "100.2", kind="personal", section="所属", use="context",
                        text="2026年12月時点で大学3年生", basis="stated")
        memory_ui.change(original, self.client, "100.3", kind="personal", section="読み方", use="style",
                        text="要点が先だと読みやすそう", basis="inferred")
        other = profiles.load("research", {"work_dir": str(self.folder / "lab")})
        target = controls.scope(other)
        with patch.dict(self.info, id="C2"), patch.object(profiles, "from_info", return_value=other):
            ctx = memory.prepare(self.client, "U1", "C2", target, interactive=True)
            hint = ctx.profile(other).turn_hint
            self.assertIn("要点", hint)
            self.assertIn("推測", hint)
            self.assertNotIn("大学3年生", hint)
            self.assertIn("大学3年生", ctx.read(self.client, scope="personal"))
            report = memory.prepare(self.client, "U1", "C2", target, include_style=True)
            self.assertIn("要点", report.profile(other).turn_hint)
            self.assertNotIn("大学3年生", report.profile(other).turn_hint)
            self.assertFalse(report.has_context)
            self.assertEqual(report.refs["personal"], ctx.refs["personal"])
            self.assertFalse(report.tools()["memory"])
            with self.assertRaises(ValueError):
                report.read(self.client, scope="personal")
            for user, interactive in (("U1", False), ("U2", True)):
                hidden = memory.prepare(self.client, user, "C2", target, interactive=interactive)
                self.assertNotIn("要点", hidden.profile(other).turn_hint)
                if interactive:
                    self.assertEqual(json.loads(hidden.read(self.client, scope="personal"))["items"], [])
                else:
                    with self.assertRaises(ValueError):
                        hidden.read(self.client, scope="personal")

    def test_revocation_during_a_turn_stops_the_old_answer(self):
        item = self.share("予約は佐藤さん")
        read = []

        def run(prompt, resume, model, profile, on_event, env):
            read.append(self.tools(profile, env)("read_memory"))
            self.store.delete("T1", "U1", item["id"], item["version"], shared=True)
            return "佐藤さん", "old", False

        self.ask("U2", "101.1", "別の質問", lambda *a, **kw: ("回答", "original", False))
        def ordinary(prompt, resume, *a):
            self.assertEqual(resume, "original")
            return "回答", "original", False
        self.ask("U2", "102.1", "その続き", ordinary)
        self.client.chat_postMessage.reset_mock()
        self.ask("U2", "103.1", "予約は誰に頼めばいい？", run)
        self.assertNotIn("claude", sessions.get(self.KEY))
        self.assertIn("予約は佐藤さん", str(read))
        self.assertNotIn("U1", str(read))
        self.client.chat_postMessage.assert_not_called()
        self.assertNotIn("佐藤さん", str(threadstate.get(self.KEY)))
        self.assertIn("止めました", str(self.client.chat_postEphemeral.call_args))

    def test_revoked_shared_text_never_becomes_a_personal_draft(self):
        item = self.share("機器の予約は佐藤さん")

        def run(prompt, resume, model, profile, on_event, env):
            call = self.tools(profile, env)
            call("read_memory")
            call("manage_memory", kind="personal", basis="stated", text=item["text"], denied=True)
            self.store.delete("T1", "U1", item["id"], item["version"], shared=True)
            return item["text"], "session", False

        self.ask("U2", "103.1", "覚えておいて", run)
        self.client.chat_postMessage.assert_not_called()
        self.assertIn("メモリー", str(self.client.chat_postEphemeral.call_args))
        self.assertNotIn(item["text"], str(self.client.chat_postEphemeral.call_args))
        self.assertFalse(self.store.personal("T1", "U2"))

    def test_model_can_identify_the_shared_item_to_revise_but_cannot_publish_it(self):
        self.share("機器の予約は佐藤さん")

        def run(prompt, resume, model, profile, on_event, env):
            call = self.tools(profile, env)
            previous = call("read_memory")["items"][0]["text"]
            with self.assertRaisesRegex(ValueError, "認証情報"):
                call("manage_memory", kind="share", text="password: dummy")
            self.assertFalse((profile.request_dir / "memory.json").exists())
            call("manage_memory", kind="share", previous=previous, text="機器の予約は田中さん")
            return "申請します", "session", False

        self.ask("U2", "103.1", "機器の担当を田中さんに変更して", run)
        self.assertEqual(self.store.shared("T1", "C1", self.target)[0]["text"], "機器の予約は佐藤さん")
        proposal, = self.store.pending("T1")
        self.assertEqual((proposal["owner"], proposal["requested_by"]), ("U1", "U2"))
        self.assertEqual(proposal["text"], "機器の予約は田中さん")
        self.client.chat_postMessage.assert_called_once()
        self.assertNotIn(proposal["text"], str(self.client.chat_postMessage.call_args))

    def test_membership_workspace_and_scope_must_still_match(self):
        self.share("共通事項")
        self.store.save("T1", "U1", "personal", "表で比較する", use="style")
        context = memory.prepare(self.client, "U1", "C1", self.target)
        self.assertFalse(context.style)
        self.assertNotIn("manage_memory", str(request_tools._tools({**context.tools(), "report": True})))
        self.assertIn("共通事項", context.read(self.client))
        self.client.conversations_info.reset_mock()
        with patch.object(replies.notion, "connection", return_value="link"):
            self.assertTrue(replies.destination(self.client, "C1", "U1", "link", self.target, refs=context.refs))
            self.client.conversations_info.assert_called_once_with(channel="C1")
            self.assertFalse(replies.destination(self.client, "C1", "U1", "old", self.target, refs=context.refs))
        self.client.conversations_info.reset_mock()
        self.client.conversations_members.reset_mock()
        self.client.conversations_members.side_effect = [
            {"members": ["U1"], "response_metadata": {"next_cursor": "page2"}},
            {"members": ["U2"]},
        ]
        self.assertEqual(memory.access(self.client, "U1", "C1", "U2", "U1")[2], self.target)
        self.client.conversations_info.assert_called_once_with(channel="C1")
        self.assertEqual(self.client.conversations_members.call_count, 2)
        self.client.conversations_members.side_effect = None
        for changes in ({"context_team_id": "T2"}, {"is_ext_shared": True}, {"is_member": False}):
            with self.subTest(changes=changes), patch.dict(self.info, changes), self.assertRaises(ValueError):
                context.read(self.client)
        self.client.conversations_members.return_value = {"members": ["U2"]}
        with self.assertRaises(ValueError):
            memory.access(self.client, "U2", "C1", "U1")
        with self.assertRaises(ValueError):
            memory.check(self.client, "U1", "C1", self.target, context.refs)
        self.assertFalse(memory.prepare(self.client, "U2", "C1", "other").shared)
