"""作業場の Git 同期を一時ディレクトリ内の Git だけで確認する。"""

import os
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS"):
    os.environ.setdefault(name, "test")

from src import profiles, workspace  # noqa: E402


class ChannelMappingTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shared = root / "channels.toml"
        shared.write_text('example = "research"')
        self.enterContext(mock.patch.object(profiles, "CHANNELS_FILE", shared))
        self.local = root / "channels.local.toml"

    def test_private_mapping_replaces_examples_for_mentions_and_jobs(self):
        self.assertEqual(profiles.from_info({"name": "example"}).name, "research")
        self.local.write_text(
            'one = { profile = "research", work_dir = "/work/one" }\n'
            'two = { profile = "research", work_dir = "/work/two" }\n'
        )
        self.assertEqual(profiles.from_info({"name": "example"}).name, profiles.DEFAULT_PROFILE)
        client = mock.Mock()
        # チャンネル ID は改名後も同じ。会話と実験が毎回同じ作業場を選ぶ。
        for name in ("one", "two"):
            info = {"id": "C1", "is_member": True, "name": name}
            client.conversations_info.return_value = {"channel": info}
            profile = profiles.for_channel(client, "C1")
            self.assertEqual(profile, profiles.current(client, "C1"))
            self.assertTrue(profile.guard)
            self.assertEqual(profile.work_dir, Path("/work") / name)

    def test_recheck_fails_closed_for_mismatched_or_inaccessible_channels(self):
        client = mock.Mock()
        active = {"id": "C1", "is_member": True, "name": "example"}
        for change in ({"id": "C2"}, {"is_archived": True}, {"is_member": False}, {"is_im": True},
                       {"is_mpim": True}, {"name": ""}):
            client.conversations_info.return_value = {"channel": active | change}
            self.assertIsNone(profiles.current(client, "C1"))
            self.assertIsNone(profiles.for_channel(client, "C1"))
        client.conversations_info.return_value = {"channel": active}
        self.assertTrue(profiles.current(client, "C1").guard)

    def test_lookup_failure_never_falls_back_to_the_cached_or_default_workspace(self):
        client = mock.Mock()
        client.conversations_info.return_value = {"channel": {"id": "C1", "is_member": True, "name_normalized": "example"}}
        self.assertTrue(profiles.for_channel(client, "C1").guard)
        client.conversations_info.side_effect = TimeoutError("private")
        with self.assertLogs(profiles.log) as logs:
            self.assertIsNone(profiles.for_channel(client, "C1"))
        self.assertNotIn("private", str(logs.output))
        with self.assertRaises(TimeoutError):
            profiles.current(client, "C1")

    def test_invalid_private_mapping_does_not_use_the_example_workspace(self):
        self.local.write_text("example = {")
        with self.assertRaises(tomllib.TOMLDecodeError):
            profiles.from_info({"name": "example"})


class WorkspaceSyncTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = {"HOME": str(root), "PATH": os.defpath}
        self.enterContext(mock.patch.object(workspace, "CLI_ENV", self.env))
        self.upstream = root / "source"
        self.local = root / "work"
        self.profile = profiles.Profile("test", "", "{}", self.local, git_sync=True)
        self.git(root, "init", "--quiet", "-b", "main", str(self.upstream))
        self.change_upstream("initial")
        self.git(root, "clone", "--quiet", "--local", str(self.upstream), str(self.local))

    def git(self, directory, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Example", "-c", "user.email=example@example.org", *args],
            cwd=directory, env=self.env, text=True,
        ).strip()

    def change_upstream(self, text):
        (self.upstream / "README").write_text(text)
        self.git(self.upstream, "add", "README")
        self.git(self.upstream, "commit", "-qm", text)

    def test_only_fast_forwards_without_staging_committing_or_pushing(self):
        self.change_upstream("updated")
        head = self.git(self.upstream, "rev-parse", "HEAD")
        hook = self.local / ".git/hooks/post-commit"
        hook.write_text("#!/bin/sh\ntouch after-hook\n")
        hook.chmod(0o700)
        with mock.patch.object(workspace, "_git", wraps=workspace._git) as run:
            with workspace.synced(self.profile) as errors:
                self.assertEqual((self.local / "README").read_text(), "updated")
                with workspace.synced(self.profile):
                    (self.local / "result.txt").write_text("local file")
                    (self.local / "EXPERIMENTS.sqlite3").write_text("local metrics")
                self.assertEqual(self.git(self.local, "rev-parse", "HEAD"), head)
        self.assertFalse(errors)
        commands = [call.args[1] for call in run.call_args_list]
        self.assertEqual(commands.count("pull"), 1)
        self.assertNotIn("commit", commands)
        self.assertNotIn("add", commands)
        self.assertNotIn("push", commands)
        self.assertEqual(self.git(self.local, "rev-parse", "HEAD"), head)
        self.assertNotIn("result.txt", self.git(self.local, "ls-files"))
        self.assertNotIn("EXPERIMENTS.sqlite3", self.git(self.local, "ls-files"))
        self.assertEqual(self.git(self.upstream, "rev-parse", "HEAD"), head)
        self.assertFalse((self.local / "after-hook").exists())

    def test_diverged_history_is_never_rebased_or_merged(self):
        (self.local / "result").write_text("local file")
        self.git(self.local, "add", "result")
        self.git(self.local, "commit", "-qm", "local")
        (self.local / "draft").write_text("manual")
        self.git(self.local, "add", "draft")
        head = self.git(self.local, "rev-parse", "HEAD")
        self.change_upstream("diverged")
        with self.assertLogs(workspace.log, level="WARNING"):
            with workspace.synced(self.profile) as errors:
                self.assertIn("pull", errors[0])
                (self.local / "generated").write_text("not for Git")
        self.assertEqual(self.git(self.local, "diff", "--cached", "--name-only").strip(), "draft")
        self.assertEqual(self.git(self.local, "rev-parse", "HEAD"), head)
        self.assertEqual((self.local / "README").read_text(), "initial")

    def test_workspace_without_an_upstream_retains_working_files(self):
        self.git(self.local, "remote", "remove", "origin")
        with workspace.synced(self.profile) as errors:
            (self.local / "result").write_text("local file")
        self.assertFalse(errors)
        self.assertEqual((self.local / "result").read_text(), "local file")
        self.assertFalse(self.git(self.local, "diff", "--cached", "--name-only"))

    def test_never_commits_changes_from_a_parent_repository(self):
        parent = self.local
        self.profile.work_dir = parent / "not-a-repo"
        self.profile.work_dir.mkdir()
        head = self.git(parent, "rev-parse", "HEAD")
        with self.assertLogs(workspace.log, level="WARNING"):
            with workspace.synced(self.profile) as errors:
                (self.profile.work_dir / "result").write_text("local file")
        self.assertTrue(errors)
        self.assertEqual(self.git(parent, "rev-parse", "HEAD"), head)
        self.assertFalse(self.git(parent, "diff", "--cached", "--name-only"))
