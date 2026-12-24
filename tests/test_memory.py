"""Slack で教えた好みを、同じチャンネルの別の実行先でも参照できる。"""

from unittest import mock

from support import AssistantTestCase

from research_agent.application.ports import ModelResult
from research_agent.infrastructure.cli import runner as runner_module
from research_agent.infrastructure.storage import memory


class MemoryTest(AssistantTestCase):
    def test_memory_is_shared_by_both_runners_and_scoped_to_the_channel(self):
        self.profile.work_dir.mkdir()
        codex_prompts = []

        def run_codex(prompt, session, model, profile, on_event, env=None):
            memory.answer('agent-memory --remember "図に凡例を付ける"', profile.memory_file)
            codex_prompts.append(profile.prompt)
            return ModelResult("了解", "codex-session")

        with mock.patch.object(runner_module, "run_codex", run_codex):
            self.request("図の好みを覚えて", model="sol")
        self.request("図を作って", ts="201.1")
        self.dispatch.run_turn(self.client, {"channel": "C2", "ts": "202.1"}, "図を作って", "sonnet")
        self.assertIn("agent-memory", codex_prompts[0])
        first, other = self.runs()
        self.assertIn("図に凡例を付ける", first["system"])
        self.assertNotIn("図に凡例を付ける", other["system"])

    def test_remember_and_forget_use_the_same_tool_for_claude_and_codex(self):
        from support import dispatch_hook

        from research_agent.infrastructure.cli import guard

        file = self.folder / "preferences.json"
        event = {"tool_name": "Bash", "tool_input": {"command": 'agent-memory --remember "日本語で書く"'}}
        claude = guard.pre_tool_use(event, None, "C1:100.1", file)
        self.assertEqual(claude["hookSpecificOutput"]["permissionDecision"], "allow")
        self.assertIn("日本語で書く", memory.instructions(file))
        event["tool_input"]["command"] = 'agent-memory --forget "日本語で書く"'
        dispatch_hook(event, "C1:100.1", None, self.folder / "plan.jsonl", file)
        self.assertNotIn("日本語で書く", memory.instructions(file))

    def test_replace_requires_the_saved_preference_and_deduplicates(self):
        file = self.folder / "preferences.json"
        memory.answer('agent-memory --remember "短く"', file)
        memory.answer('agent-memory --remember "表で"', file)
        memory.answer('agent-memory --replace "短く" "表で"', file)
        memory.answer('agent-memory --replace "短く" "長く"', file)
        self.assertEqual(memory.instructions(file).count("表で"), 1)
        self.assertNotIn("短く", memory.instructions(file))
        self.assertNotIn("長く", memory.instructions(file))

    def test_memory_does_not_import_a_symlink(self):
        target = self.folder / "unrelated.json"
        target.write_text('["別のチャンネルの記録"]')
        file = self.folder / "prefs.json"
        file.symlink_to(target)
        self.assertNotIn("別のチャンネルの記録", memory.instructions(file))
        with self.assertRaises(OSError):
            memory.answer("agent-memory --remember 日本語で書く", file)
        self.assertTrue(file.is_symlink())
