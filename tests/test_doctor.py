"""実データや CLI を使わず、3 通りの導入と診断を確認する。"""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from research_agent.infrastructure.cli import health, runner
from research_agent.infrastructure.entrypoints import cli, operations, schedule
from research_agent.infrastructure.settings import config, models
from research_agent.infrastructure.storage import profiles, sessions


class DoctorTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for obj, key, value in (
            (config, "SLACK_BOT_TOKEN", "xoxb-never-show-this"),
            (config, "SLACK_APP_TOKEN", "xapp-never-show-this"),
            (config, "ALLOWED_USER_IDS", {"U1"}),
            (profiles, "CHANNELS_FILE", self.folder / "channels.toml"),
            (sessions, "SESSIONS_FILE", self.folder / "sessions.json"),
            (schedule, "JOBS_FILE", self.folder / "jobs.toml"),
            (models, "PREFERRED_MODEL", None),
        ):
            self.enterContext(mock.patch.object(obj, key, value))
        self.enterContext(mock.patch.dict(os.environ, TZ="Asia/Tokyo"))
        self.logins = self.enterContext(mock.patch.object(health, "logins"))
        self.logins.return_value = {"Claude Code": "ログイン確認済み", "Codex": "ログイン確認済み"}
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.which = self.enterContext(mock.patch.object(cli.shutil, "which"))

    def test_admin_requires_existing_user_permission(self):
        with mock.patch.object(config, "ADMIN_IDS", {"U1"}):
            self.assertTrue(cli.check(doctor=True))
        with mock.patch.object(config, "ADMIN_IDS", {"U2"}):
            self.assertFalse(cli.check(doctor=True))
        self.assertIn("AGENT_ADMIN_IDS", self.output.getvalue())
        self.assertNotIn("U2", self.output.getvalue())

    def test_provider_selection_and_weekly_summary(self):
        for binaries, alias in (({config.CLAUDE_BIN}, "opus"), ({config.CODEX_BIN}, "sol"),
                                ({config.CLAUDE_BIN, config.CODEX_BIN}, "opus")):
            with self.subTest(alias=alias):
                self.which.side_effect = {"bwrap": "bwrap", **{k: k for k in binaries}}.get
                self.assertTrue(cli.check(doctor=True))
                self.assertEqual(sessions.select_model(str(binaries), None), alias)
                self.assertEqual(models.catalog.resolve(), models.catalog.current()[alias])
        with mock.patch.object(models, "PREFERRED_MODEL", "sol"):
            self.assertEqual(sessions.select_model("new", None), "sol")
            self.assertEqual(sessions.select_model("new", None, "opus"), "sol")
            self.assertEqual(sessions.select_model("new", "sonnet"), "sonnet")
            self.assertEqual(sessions.select_model("other", None, "opus"), "opus")
            with mock.patch.object(runner, "read_only", return_value="要約") as read, mock.patch.object(runner.traces, "append"):
                operations.weekly_summary({})
                self.assertEqual(read.call_args.args[2].backend, "codex")

    def test_only_one_backend_in_catalog(self):
        for name, alias in (("claude", "opus"), ("codex", "sol")):
            data = f'[{alias}]\nbackend="{name}"\nid="model"\nlabel="Model"'
            self.assertEqual(models.catalog.default(models.parse(data.encode())), alias)

    def test_blank_or_invalid_configuration_never_prints_secrets(self):
        schedule.JOBS_FILE.write_text('[nightly_review]\nat="30:00"')
        with mock.patch.object(config, "SLACK_APP_TOKEN", ""), mock.patch.object(cli, "WebClient") as web:
            self.assertFalse(cli.check(doctor=True, online=True))
            web.assert_not_called()
        self.assertIn("jobs.toml", self.output.getvalue())
        self.assertIn("SLACK_APP_TOKEN", self.output.getvalue())
        self.assertNotIn("never-show", self.output.getvalue())

    def test_init_preserves_existing_notes_without_slack(self):
        work = self.folder / "study"
        work.mkdir()
        (work / "RESEARCH.md").write_text("未解決の問い")
        with mock.patch("sys.argv", ["research-agent", "init", str(work)]), mock.patch.object(cli, "check", side_effect=AssertionError):
            cli.main()
            cli.main()
        self.assertEqual((work / "RESEARCH.md").read_text(), "未解決の問い")
        self.assertEqual((work / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        self.assertTrue((work / "EXPERIMENTS.md").is_file())
        self.assertFalse(profiles.CHANNELS_FILE.exists())
        self.logins.assert_not_called()

    def test_online_check_only_tests_bot_identity(self):
        with mock.patch.object(cli, "WebClient") as web:
            self.assertTrue(cli.check(doctor=True, online=True))
            self.assertEqual(web.return_value.method_calls, [mock.call.auth_test()])
        self.assertFalse(list(self.folder.iterdir()))

    def test_repository_is_not_a_host_workspace(self):
        profiles.CHANNELS_FILE.write_text('[test]\nprofile="research"')
        self.assertFalse(cli.check(doctor=True))
        self.assertIn("work_dir", self.output.getvalue())

    def test_default_workspace_and_old_permissions_are_checked_before_startup(self):
        with mock.patch.object(profiles, "REGISTER_ROOT", profiles.ROOT_DIR / "runtime"):
            self.assertFalse(cli.check(doctor=False))
        self.assertIn("AGENT_WORKSPACE_ROOT", self.output.getvalue())
        profiles.CHANNELS_FILE.write_text(f'[test]\nprofile="reader"\nwork_dir="{self.folder}/work"')
        self.assertFalse(cli.check(doctor=True))
        self.assertIn("reader", self.output.getvalue())
        profiles.CHANNELS_FILE.write_text(f'[test]\nwork_dir="{self.folder}/work"')
        self.assertTrue(cli.check(doctor=True))
        self.assertFalse((self.folder / "work").exists())
