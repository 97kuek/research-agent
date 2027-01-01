"""Slack の本人だけが、利用できるスキルのモデルを確認・変更できる。"""

import json
import threading
from unittest import mock

from bot_case import BotTestCase
from src import claude, config, memory, profiles, request_tools, skill_execution, skill_settings, skills, threadstate, workspace
from src.usage import Usage


class SkillSettingsTest(BotTestCase):
    def setUp(self):
        super().setUp()
        self.team = self.enterContext(mock.patch.object(memory, "workspace_id", return_value="T1"))
        self.context = {"research": True}

    def manage(self, action, **args):
        return skill_settings.manage("U1", {"action": action, **args}, self.context)

    def test_user_workspace_and_current_skill_scope(self):
        self.manage("set", skill="slides", model="Sol")
        choice = self.manage("set", skill="scientific-figures", model="Opus", effort="high")
        self.assertEqual(choice, self.manage("list"))
        self.assertEqual(choice, skill_settings.get("U1", {"scheduled_research": True}))
        self.assertEqual(skill_settings.get("U1", {"report": True}),
                         {"scientific-figures": {"model": "opus", "effort": "high"}})
        for team, owner in (("T1", "U2"), ("T2", "U1"), (None, "U1"), ("T1", None)):
            self.team.return_value = team
            self.assertEqual(skill_settings.get(owner, self.context), {})
        with self.assertRaises(ValueError):
            skill_settings.manage(None, {"action": "list"}, self.context)
        self.assertEqual(self.manage("reset", skill="scientific-figures"),
                         {"slides": {"model": "sol", "effort": config.DEFAULT_EFFORT}})
        self.assertFalse(threadstate.experiment_threads())

    def test_new_skill_partial_edits_and_invalid_input(self):
        folder = self.folder / "new-skill"
        folder.mkdir()
        (folder / "SKILL.md").write_text("---\nname: new-skill\ndescription: 仮の手順\n---\n")
        self.enterContext(mock.patch.object(skills, "ROOT", self.folder))
        with self.assertRaises(ValueError):
            self.manage("set", skill="new-skill", effort="high")
        self.manage("set", skill="new-skill", model="opus")
        self.manage("set", skill="new-skill", effort="low")
        saved = self.manage("set", skill="new-skill", model=config.MODELS["astra"]["id"])
        self.assertEqual(saved, {"new-skill": {"model": "astra", "effort": "low"}})
        for patch in ({"skill": "../slides"}, {"model": "gpt-999-astra"}, {"effort": "invalid"}, {}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                self.manage("set", **({"skill": "new-skill"} | patch))
        self.assertEqual(self.manage("list"), saved)
        (folder / "SKILL.md").unlink()
        self.assertEqual(self.manage("list"), {})

    def test_failed_child_holds_only_its_files_and_cannot_use_other_assignments(self):
        self.manage("set", skill="slides", model="opus")
        self.manage("set", skill="scientific-figures", model="astra")
        self.manage("set", skill="literature-review", model="sol")
        context = dict(self.context)
        skill_settings.configure(context, "U1", "astra", "medium")
        outbox = workspace.outbox_dir(self.folder, "reply")
        outbox.mkdir(parents=True)
        (outbox / "figure.png").write_text("ready")
        base = profiles.Profile("research", "", "{}", work_dir=self.folder, edit_dir=outbox)
        parent = Usage(self.KEY, "astra", "medium", None, False)
        seen = []

        def failed(task, session, model, profile, track, env):
            child = json.loads((profile.request_dir / "context.json").read_text())
            seen.append((set(skills.guides(child)), env))
            (outbox / "slides.html").write_text("draft")
            return "private", None, True

        with (mock.patch.object(claude, "run_claude", failed), mock.patch.object(request_tools, "serve_reader"),
              self.assertRaisesRegex(request_tools.RequestError, "slides.*opus") as error):
            skill_execution._run(base, context, parent, None, threading.Event(), skill="slides", task="発表用にまとめて")
        self.assertNotIn("private", str(error.exception))
        (guides, env), = seen
        self.assertIn("slides", guides)
        self.assertFalse({"scientific-figures", "literature-review"} & guides)
        self.assertFalse(env["AGENT_OWNER"])
        self.assertNotEqual(env["AGENT_THREAD"], self.KEY)
        self.assertEqual(workspace.unsent(outbox), [outbox / "figure.png"])
        self.assertTrue((outbox / workspace.HELD / "slides.html").exists())


class SkillConversationTest(BotTestCase):
    def setUp(self):
        super().setUp()
        self.client = mock.MagicMock()
        self.client.chat_postMessage.return_value = {"ts": "200.1"}
        self.client.conversations_replies.return_value = {"messages": []}
        profile = profiles.load("research", {"work_dir": str(self.folder)})
        self.enterContext(mock.patch.object(profiles, "current", return_value=profile))
        self.enterContext(mock.patch.object(memory, "workspace_id", return_value="T1"))
        self.enterContext(mock.patch.multiple(config, ADMIN_CHANNEL_ID="C9", ADMIN_USER_IDS={"U2"}))
        self.enterContext(mock.patch.object(self.bot, "ALLOWED_USER_IDS", {"U1", "U2"}))
        self.enterContext(mock.patch.object(self.bot, "thread_brief", return_value=""))
        self.enterContext(mock.patch.object(self.bot, "StatusReporter"))

    def ask(self, ts, text, args, *, tool="manage_skill_model", user="U1", channel="C1", model="astra", effort="medium"):
        results = []

        def run(prompt, session, model_id, profile, on_event, env):
            directory = profile.request_dir
            context = json.loads((directory / "context.json").read_text())
            if not (directory / "reader.sock").is_socket():
                results.append(None)
                return "", None, True
            result = request_tools._call(directory, context, tool, args, env[request_tools.READER_KEY])
            results.append((context, result, session))
            return result["content"][0]["text"], "parent", False

        event = dict(channel=channel, thread_ts="100.1", ts=ts, user=user)
        with mock.patch.multiple(self.bot, run_codex=run, run_claude=run):
            self.bot.handle_request(self.client, event, text, model, effort)
        entry, = results
        if entry is None:
            self.skipTest("ローカルソケットが必要です")
        context, result, session = entry
        self.assertFalse(result["isError"], result)
        answer = result["content"][0]["text"]
        return context, json.loads(answer) if tool == "manage_skill_model" else answer, session

    def test_configure_delegate_and_reset_without_switching_the_conversation(self):
        skill = "scientific-figures"
        choice = dict(model="opus", effort="high")
        ctx, saved, _ = self.ask("101.1", "作図は今後Opusのhighで", dict(action="set", skill=skill, **choice))
        self.assertNotIn("skill_models", ctx)
        self.assertEqual(saved, {skill: choice})
        workers = []

        def draw(task, resume, model, profile, on_event, env):
            context = json.loads((profile.request_dir / "context.json").read_text())
            workers.append((task, resume, model, profile, {t["name"] for t in request_tools._tools(context)}))
            return "比較図を用意しました", None, False

        with mock.patch.object(claude, "run_claude", draw):
            ctx, reply, session = self.ask("102.1", "正答率を図にして", dict(skill=skill, task="正答率を図にして"),
                                           tool="run_skill")
        self.assertIsNone(session)
        self.assertEqual(ctx["skill_models"], saved)
        (task, resume, model, profile, tools), = workers
        self.assertEqual((task, resume, model, profile.effort), ("正答率を図にして", None, "opus", "high"))
        self.assertTrue(profile.transient)
        self.assertIn("read_research_guide", tools)
        self.assertFalse(tools & {"run_skill", "manage_skill_model", "propose_experiment", "add_notion_page"})
        self.assertEqual(reply, "比較図を用意しました")
        posted = self.client.chat_postMessage.call_args.kwargs
        self.assertIn(reply, posted["text"])
        self.assertIn("Opus (high)", str(posted["blocks"]))
        self.assertEqual(threadstate.get(self.KEY)["model"], "astra")
        self.assertEqual(self.ask("103.1", "いまの設定は？", dict(action="list"))[1:], (saved, "parent"))
        self.assertEqual(self.ask("104.1", "作図の指定を解除", dict(action="reset", skill=skill))[1], {})
        ctx, saved, session = self.ask("105.1", "設定を確認して", dict(action="list"))
        self.assertEqual(saved, {})
        self.assertNotIn("skill_models", ctx)
        self.assertIsNone(session)

    def test_same_settings_stay_local_and_other_users_keep_their_own_permissions(self):
        ctx, saved, _ = self.ask("101.1", "スライドはAstraで", dict(action="set", skill="slides", model="astra"))
        self.assertNotIn("prompt-engineering", ctx["skill_options"])
        ctx, current, _ = self.ask("102.1", "設定は？", dict(action="list"))
        self.assertEqual(current, saved)
        self.assertNotIn("skill_models", ctx)
        ctx, _, _ = self.ask("103.1", "設定は？", dict(action="list"), effort="high")
        self.assertEqual(ctx["skill_models"], saved)
        ctx, other, session = self.ask("104.1", "僕の設定は？", dict(action="list"), user="U2")
        self.assertEqual(other, {})
        self.assertIsNone(session)
        self.assertNotIn("skill_models", ctx)
        self.assertNotIn("prompt-engineering", ctx["skill_options"])
        ctx, _, _ = self.ask("105.1", "使える設定は？", dict(action="list"), user="U2", channel="C9")
        self.assertIn("prompt-engineering", ctx["skill_options"])
