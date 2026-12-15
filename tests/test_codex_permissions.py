"""Slack の依頼・フィードバック・分類に使う Codex の実効権限を確かめる。"""

import json
import os
import tempfile
import tomllib
import unittest
from dataclasses import replace
from pathlib import Path

for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS"):
    os.environ.setdefault(name, "test")

from research_agent.infrastructure.cli import codex
from research_agent.infrastructure.storage import profiles


class CodexPermissionsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.base = profiles.load("default", {"work_dir": str(self.work)})

    def config(self, profile, **kwargs):
        return tomllib.loads("\n".join(codex._config_overrides(profile, **kwargs)))

    def test_live_web_does_not_grant_shell_network_or_workspace_writes(self):
        outbox = self.work / "outbox" / "101.1"
        outbox.mkdir(parents=True)
        sibling = outbox.parent / "102.2"
        sibling.mkdir()
        profile = replace(profiles.allow_edit(self.base, outbox), outbox=outbox)
        config = self.config(profile)
        permissions = config["permissions"]["slack"]
        self.assertEqual(config["web_search"], "live")
        self.assertFalse(permissions["network"]["enabled"])
        files = permissions["filesystem"]
        self.assertEqual(files[str(self.work)], "read")
        self.assertEqual(files[str(outbox)], "write")
        self.assertEqual(files[str(sibling)], "deny")

    def test_slack_app_offers_only_the_tools_claude_may_use(self):
        apps = self.config(profiles.load("research", {"work_dir": str(self.work)}))["apps"][codex.SLACK_APP]
        self.assertFalse(apps["default_tools_enabled"])
        self.assertEqual(set(apps["tools"]), {"slack_read_channel", "slack_read_thread", "slack_search_public", "slack_search_channels"})
        self.assertTrue(all(tool["enabled"] for tool in apps["tools"].values()))
        # Slack のツールを許していないプロファイルでは、何も渡さない
        self.assertNotIn("tools", self.config(self.base)["apps"][codex.SLACK_APP])

    def test_profile_denies_still_apply_with_a_research_guard(self):
        profile = profiles.load("research", {"work_dir": str(self.work)})
        settings = json.loads(profile.settings)
        settings["permissions"]["deny"].extend(("Edit", "Bash", "WebFetch(domain:example.org)"))
        config = self.config(replace(profile, settings=json.dumps(settings)))
        permissions = config["permissions"]["slack"]
        self.assertFalse(permissions["network"]["enabled"])
        self.assertEqual(permissions["filesystem"][str(self.work)], "read")
        self.assertEqual(config["web_search"], "disabled")

    def test_slack_tool_denials_take_precedence_over_research_defaults(self):
        profile = profiles.load("research", {"work_dir": str(self.work)})
        for denied, remaining in (("slack_read_thread", 3), ("slack_search_*", 2), ("*", 0)):
            with self.subTest(denied=denied):
                settings = json.loads(profile.settings)
                settings["permissions"]["deny"].append(codex.SLACK_TOOL_PREFIX + denied)
                app = self.config(replace(profile, settings=json.dumps(settings)))["apps"][codex.SLACK_APP]
                self.assertFalse(app["default_tools_enabled"])
                self.assertEqual(len(app.get("tools", {})), remaining)
                self.assertNotIn(denied, app.get("tools", {}))

