"""ツールを絞った条件での権限、ガード、実験の指示を確認する。"""

import json
import os
import tomllib
from dataclasses import replace
from unittest import mock

from support import AssistantTestCase

from research_agent.application.ports import ModelResult
from research_agent.infrastructure.cli import claude, codex, runner, toolsets
from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.settings.models import catalog
from research_agent.infrastructure.storage import memory, profiles


class ToolsetTest(AssistantTestCase):
    def profile_for(self, name="research", mode="auto"):
        return profiles.load(name, {"toolset": mode, "work_dir": str(self.profile.work_dir)})

    def test_local_instructions_supplement_the_default_and_respect_a_full_override(self):
        local = self.folder / ".agents/prompts/assistant.local.md"
        local.parent.mkdir(parents=True)
        local.write_text("個人向けの補足")
        with mock.patch.object(prompts, "AGENTS_DIR", self.folder / ".agents"), mock.patch.dict(os.environ, {"AGENT_INSTRUCTIONS_FILE": ""}):
            self.assertEqual(prompts.common_instructions(), (prompts.PROMPTS_DIR / "assistant.md").read_text().rstrip() + "\n\n個人向けの補足")
            os.environ["AGENT_INSTRUCTIONS_FILE"] = str(local)
            self.assertEqual(prompts.common_instructions(), "個人向けの補足")

    def test_auto_selects_the_same_policy_for_every_model(self):
        profile = self.profile_for()
        for alias, target in catalog.current().items():
            with self.subTest(alias=alias):
                selected = toolsets.for_turn(profile, target, role="report")
                self.assertEqual(selected.toolset, "local")
                self.assertEqual(selected.target, target)
                self.assertEqual(selected.settings, profile.settings)
                self.assertEqual(selected.guard_file, profile.guard_file)
                self.assertEqual(toolsets.for_turn(profile, target, role="executor").toolset, "current")
                for mode in ("current", "local"):
                    for role in ("executor", "scheduled", "report"):
                        chosen = toolsets.for_turn(self.profile_for(mode=mode), target, role=role)
                        self.assertEqual(chosen.toolset, "local" if role == "report" else mode)
        self.assertEqual(profile.toolset, "auto")

    def test_normal_research_keeps_web_and_slack_on_both_providers(self):
        profile = self.profile_for()
        targets = catalog.current()
        opus = toolsets.for_turn(profile, targets["opus"], role="executor")
        sol = toolsets.for_turn(profile, targets["sol"], role="executor")
        cmd = self.claude_command(opus)
        self.assertNotIn("--strict-mcp-config", cmd)
        self.assertIn("dontAsk", cmd)
        self.assertEqual(set(cmd[cmd.index("--tools") + 1].split(",")), {*toolsets.LOCAL_TOOLS, "WebSearch", "WebFetch", "ToolSearch"})
        allow = set(json.loads(opus.settings)["permissions"]["allow"])
        self.assertIn("mcp__claude_ai_Slack__slack_search_public_and_private", json.loads(opus.settings)["permissions"]["deny"])
        self.assertIn("slack_search_public", opus.prompt)
        self.assertTrue({"WebSearch", "WebFetch"} <= allow)
        slack = {"slack_read_channel", "slack_read_thread", "slack_search_public", "slack_search_channels"}
        self.assertTrue({codex.SLACK_TOOL_PREFIX + tool for tool in slack} <= allow)
        config = tomllib.loads("\n".join(codex._config_overrides(sol)))
        self.assertEqual(config["web_search"], "live")
        self.assertFalse(config["apps"]["_default"]["enabled"])
        self.assertTrue(config["apps"][codex.SLACK_APP]["enabled"])
        tools = config["apps"][codex.SLACK_APP]["tools"]
        self.assertEqual({name for name, settings in tools.items() if settings["enabled"]}, slack)

    def test_custom_or_unguarded_profile_keeps_its_tools(self):
        profile = self.profile_for(mode="local")
        for original in (replace(profile, builtin_tools=("Read",)), replace(profile, guard_file=None)):
            selected = toolsets.for_turn(original, catalog.current()["opus"], role="report")
            self.assertEqual(selected.toolset, "current")
            self.assertEqual(toolsets.builtins(selected), original.builtin_tools)

    def test_research_instructions_come_from_the_executor_only_for_research(self):
        heading = prompts.executor["research"]["instructions"].splitlines()[0]
        self.assertIn(heading, self.profile_for("research").prompt)
        self.assertNotIn(heading, self.profile_for("custom").prompt)

    def test_skill_index_is_research_only_and_omits_the_file_contents(self):
        self.assertIn("research-review", {path.parent.name for path in prompts.skill_files()})
        for name in ("custom", "research"):
            profile = self.profile_for(name)
            config = tomllib.loads("\n".join(codex._config_overrides(profile)))
            for path, description in prompts.skill_files().items():
                self.assertEqual(description in profile.prompt, name == "research")
                self.assertEqual(str(path) in profile.prompt, name == "research")
                if name == "custom":
                    self.assertNotIn(str(path), config["permissions"]["slack"]["filesystem"])
                self.assertNotIn(path.read_text().strip(), profile.prompt)

    def test_research_can_read_the_standalone_slide_template(self):
        template = (profiles.ROOT_DIR / ".agents/skills/seminar-slides/lab-seminar.html").resolve()
        html = template.read_text()
        self.assertIn('class="slide cover"', html)
        self.assertIn('class="slide"', html)
        self.assertNotRegex(html, r"(?i)@import|url\(|<link\b|<script\b|\bsrc=")
        for name in ("research", "custom"):
            profile = self.profile_for(name)
            config = tomllib.loads("\n".join(codex._config_overrides(profile)))
            if name == "research":
                self.assertIn(str(template), profile.prompt)
                self.assertNotIn(html, profile.prompt)
                self.assertEqual(config["sandbox_mode"], "danger-full-access")
            else:
                self.assertNotIn(str(template), profile.prompt)
                self.assertNotIn(str(template), config["permissions"]["slack"]["filesystem"])

    def test_report_reads_only_current_workspace_preferences(self):
        profile = self.profile_for()
        path = memory.location(self.folder, "C1", profile.work_dir)
        note = "図の軸に単位を書く"
        memory.answer(f'agent-memory --remember "{note}"', path)

        def report(channel, work_dir):
            before = len(self.runs())
            event = {"channel": channel, "ts": f"20{before}.1", "user": "U1", "report": True}
            self.dispatch.run_turn(self.client, event, "終了", "opus", profile=replace(profile, work_dir=work_dir))
            return self.runs()[before]["prompt"]

        self.assertNotIn(note, report("C2", profile.work_dir))
        self.assertNotIn(note, report("C1", self.folder / "other"))
        self.assertIn(note, report("C1", profile.work_dir))
        memory.answer(f'agent-memory --forget "{note}"', path)
        self.assertNotIn(prompts.workflow["saved_preferences"], report("C1", profile.work_dir))
        path.write_text("{")
        self.assertNotIn(prompts.workflow["saved_preferences"], report("C1", profile.work_dir))

    def test_report_worker_uses_local_tools_with_both_clis(self):
        path = memory.location(self.folder, "C1", self.profile.work_dir)
        memory.answer('agent-memory --remember "図に凡例を付ける"', path)
        self.client.conversations_replies.return_value = {"messages": []}
        observed = {}

        def run(prompt, session, model, profile, on_event, env):
            observed[model] = profile
            self.assertEqual(prompt.count("図に凡例を付ける"), 1)
            self.assertNotIn("agent-memory", profile.prompt)
            self.assertNotIn(str(path), prompt + profile.prompt)
            self.assertIn("experiment-figures", prompt)
            self.assertIn("PNG", prompt)
            self.assertIn(str(profile.outbox), profile.prompt)
            profile.outbox.mkdir(parents=True, exist_ok=True)
            (profile.outbox / "comparison.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            return ModelResult("確認完了")

        with mock.patch.object(runner, "run_claude", run), mock.patch.object(runner, "run_codex", run):
            for i, alias in enumerate(("opus", "sol")):
                event = {"channel": "C1", "ts": f"20{i}.1", "user": "U1", "report": True}
                report = prompts.REPORT_PROMPT.format(name="2条件の比較", code=0, key=f"C1:20{i}.1:21{i}.1")
                self.dispatch.run_turn(self.client, event, report, alias, profile=self.profile_for())
        uploads = [call.kwargs for call in self.client.files_upload_v2.call_args_list]
        self.assertEqual([(item["thread_ts"], item["filename"]) for item in uploads],
                         [("200.1", "comparison.png"), ("201.1", "comparison.png")])
        for profile in observed.values():
            self.assertIsNone(profile.memory_file)
            self.assertNotIn("slack_search_public", profile.prompt)
            self.assertIn(prompts.research["report"], profile.prompt)
            self.assertIn("experiment-figures/SKILL.md", profile.prompt)
            self.assertNotIn("seminar-slides/", profile.prompt)
            self.assertEqual(toolsets.tool_environment(profile, {"AGENT_THREAD": "C1:1.1"}), {"AGENT_THREAD": ""})
            self.assertIsNotNone(profile.outbox)
            self.assertNotIn(prompts.EXPERIMENT_GUIDE, profile.prompt)
            self.assertNotIn(prompts.EXPERIMENT_INSTRUCTIONS, profile.prompt)
            self.assertNotIn(prompts.PLAN_TOOL[profile.target.backend], profile.prompt)
        cmd = self.claude_command(observed["opus"], "old-session")
        self.assertIn("--strict-mcp-config", cmd)
        self.assertNotIn("--resume", cmd)
        self.assertIn("--no-session-persistence", cmd)
        self.assertEqual(cmd[cmd.index("--system-prompt-snapshot") + 1], "off")
        self.assertEqual(set(cmd[cmd.index("--tools") + 1].split(",")), {"Read", "Glob", "Grep", "Bash", "Edit", "Write"})
        config = tomllib.loads("\n".join(codex._config_overrides(observed["sol"])))
        self.assertEqual(config["web_search"], "disabled")
        self.assertFalse(config["features"]["apps"])
        self.assertNotIn("図に凡例を付ける", (self.folder / "traces.jsonl").read_text())
        self.assertEqual([r["toolset"] for r in self._read("traces.jsonl")], ["local", "local"])

    def claude_command(self, profile, session=None):
        with mock.patch.object(claude, "stream_json", return_value=(1, "")) as stream:
            claude.run_claude("テスト", session, "opus", profile, lambda event: None)
        return stream.call_args.args[0]

    def test_scheduled_runs_keep_search_without_conversation_tools_or_persistence(self):
        for mode in ("auto", "local"):
            profile = toolsets.for_turn(self.profile_for(mode=mode), catalog.current()["opus"], role="scheduled")
            cmd = self.claude_command(profile)
            self.assertIn("--no-session-persistence", cmd)
            self.assertEqual("--strict-mcp-config" in cmd, mode == "local")
            tools = cmd[cmd.index("--tools") + 1].split(",")
            self.assertIn("Bash", tools)
            self.assertEqual("WebSearch" in tools, mode == "auto")
            self.assertFalse({"Agent", "TaskCreate", "TodoWrite"} & set(tools))

            profile = replace(profile, target=catalog.current()["sol"])
            cmd = codex._command(profile, "sol", {}, None, self.folder / "plan", self.folder / "reply")
            self.assertIn("--ephemeral", cmd)
            config = tomllib.loads("\n".join(cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-c"))
            self.assertEqual(config["web_search"], "live" if mode == "auto" else "disabled")
            self.assertEqual("apps" in config, mode == "auto")
            self.assertNotIn("update_plan", config["hooks"]["PreToolUse"][0]["matcher"])
            self.assertFalse(config["features"]["image_generation"])

    def test_report_clis_leave_session_counters_and_thread_operations_alone(self):
        env = {"AGENT_THREAD": "C1:1.1", "AGENT_USER": "U1", "AGENT_APPROVAL_DIR": "/work", "AGENT_EXPERIMENT_DIR": "/job"}
        for alias, cli, run in (("sol", codex, codex.run_codex), ("opus", claude, claude.run_claude)):
            profile = toolsets.for_turn(self.profile_for(), catalog.current()[alias], role="report")
            with (mock.patch.object(cli, "stream_json", return_value=(1, "")) as stream,
                  mock.patch.object(codex.sessions, "exchange_codex_usage") as exchange):
                run("終了", "old-session", alias, profile, lambda event: None, env)
            cmd, _, _, actual = stream.call_args.args[:4]
            self.assertEqual(actual["AGENT_THREAD"], "")
            self.assertNotIn("AGENT_EXPERIMENT_DIR", actual)
            self.assertNotIn("C1:1.1", " ".join(cmd))
            self.assertNotIn("old-session", cmd)
            self.assertIn("--ephemeral" if cli is codex else "--no-session-persistence", cmd)
            exchange.assert_not_called()

    def test_unknown_toolset_is_rejected(self):
        with self.assertRaises(ValueError):
            self.profile_for(mode="unexpected")

    def test_local_claude_keeps_guard_and_instructions_and_changes_trace(self):
        self.client.conversations_replies.return_value = {"messages": []}
        observed = []

        def run(prompt, session, model, profile, on_event, env):
            observed.append(profile)
            return ModelResult("ok")

        with mock.patch.object(runner, "run_claude", run):
            for i, mode in enumerate(("current", "local")):
                self.request(ts=f"20{i}.1", profile=self.profile_for(mode=mode))
        original, local = observed
        self.assertIn(prompts.research["slack"], original.prompt)
        self.assertNotIn(prompts.research["slack"], local.prompt)
        self.assertIn(prompts.EXPERIMENT_GUIDE, local.prompt)
        self.assertIn(prompts.PLAN_TOOL["claude"], local.prompt)
        self.assertIsNotNone(local.memory_file)
        self.assertIsNotNone(local.outbox)
        cmd = self.claude_command(local, "old-session")
        self.assertEqual(cmd[cmd.index("--tools") + 1].split(","), list(toolsets.LOCAL_TOOLS))
        self.assertIn("--strict-mcp-config", cmd)
        self.assertIn("--resume", cmd)
        config = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertIn("PreToolUse", config["hooks"])
        self.assertEqual(config["permissions"]["deny"], json.loads(original.settings)["permissions"]["deny"])
        first, second = self._read("traces.jsonl")
        self.assertEqual((first["toolset"], second["toolset"]), ("current", "local"))
        self.assertNotEqual(first["toolset_version"], second["toolset_version"])
        self.assertNotEqual(first["prompt_version"], second["prompt_version"])

    def test_local_codex_preserves_workspace_and_removes_hosted_tools(self):
        current, local = [tomllib.loads("\n".join(codex._config_overrides(self.profile_for(mode=mode)))) for mode in ("current", "local")]
        self.assertEqual(current["sandbox_mode"], local["sandbox_mode"])
        self.assertEqual(current["web_search"], "live")
        self.assertEqual(local["web_search"], "disabled")
        self.assertIn("apps", current)
        self.assertNotIn("apps", local)
        self.assertFalse(local["features"]["apps"])
