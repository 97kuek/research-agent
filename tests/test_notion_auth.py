"""Notion キーの登録・更新と接続先の権限を一時ファイルと模擬 API で確かめる。"""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import dotenv

from bot_case import discover_notion
from src import setup_notion as setup
from src.notion_auth import Auth


class SetupNotionTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / ".env"
        self.path.write_text("# 設定\nALLOWED_USER_IDS=U12345678, W23456789\nNOTION_TOKEN_W23456789=old-example\n")
        self.path.chmod(0o600)
        self.original = self.path.read_bytes()
        self.enterContext(patch.object(setup, "ENV_FILE", self.path))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.tty = self.enterContext(patch.object(setup.sys, "stdin"))
        self.tty.isatty.return_value = True
        self.prompt = self.enterContext(patch.object(setup.getpass, "getpass", return_value="new-example"))
        self.confirm = self.enterContext(patch("builtins.input", return_value=""))
        self.api = self.enterContext(patch.object(setup, "Notion", autospec=True))
        self.api.return_value.targets.return_value = {"items": []}

    def command(self, *args, success=False):
        stream = io.StringIO()
        with patch.object(setup.sys, "argv", ["setup_notion", *args]), redirect_stdout(stream), redirect_stderr(stream):
            self.assertEqual(setup.main(), 0 if success else 1)
        text = stream.getvalue()
        for secret in ("new-example", "old-example"):
            self.assertNotIn(secret, text)
        if success:
            self.assertIn("@Research Agent Notion につながってる？", text)
        else:
            self.assertEqual(self.path.read_bytes(), self.original)

    def test_no_argv_secrets_or_unknown_users_or_redirected_input(self):
        for args in (("U12345678", "new-example"), ("U123",), ("U12345678\nOTHER",)):
            with self.subTest(args=args):
                self.command(*args)
        self.tty.isatty.return_value = False
        self.command("U12345678")
        self.prompt.assert_not_called()
        self.api.assert_not_called()

    def test_replacement_needs_explicit_confirmation(self):
        self.command("W23456789")
        self.confirm.return_value = "yes"
        self.command("W23456789", success=True)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(dotenv.dotenv_values(self.path)["NOTION_TOKEN_W23456789"], "new-example")

    def test_failed_or_uncertain_check_never_changes_key_or_shows_api_error(self):
        for response in (TimeoutError("new-example"), None):
            with self.subTest(response=response):
                self.api.return_value.targets.side_effect = [response]
                self.command("W23456789")
                self.confirm.assert_not_called()

    def test_unsafe_permissions_and_symlinks_rejected_before_key_prompt(self):
        self.path.chmod(0o644)
        self.command("U12345678")
        self.path.chmod(0o600)
        original = self.path.rename(self.path.with_suffix(".backup"))
        self.path.symlink_to(original)
        self.command("U12345678")
        self.prompt.assert_not_called()


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tokens = {"U1": "synthetic-key-alice"}
        self.auth = Auth(self.root, self.tokens)

    def test_restart_preserves_scope_without_writing_secrets(self):
        current = discover_notion(self.auth, "議事録")
        private = self.root / "notion"
        path = private / "bindings.sqlite3"
        os.utime(path, (1, 1))
        # 別の依頼が更新中でも、鍵が同じなら読み取りだけで確認できる。
        with self.auth._db(write=True):
            token, binding = Auth(self.root, self.tokens).authorize("U1", "C1", current.key)
            self.assertEqual((token, binding), (self.tokens["U1"], current))
        self.assertEqual(path.stat().st_mtime, 1)
        self.assertEqual(private.stat().st_mode & 0o777, 0o700)
        for path in private.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(self.tokens["U1"].encode(), path.read_bytes())
        # 元の鍵で作成したオブジェクトが残っても、交換後の保存先にはアクセスできない。
        replacement = Auth(self.root, {"U1": "synthetic-new-key"})
        fresh = discover_notion(replacement, "議事録")
        self.assertEqual(self.auth.credentials("U1"), (None, None))
        for auth, key in ((self.auth, current.key), (self.auth, fresh.key), (replacement, current.key)):
            with self.assertRaises(ValueError):
                auth.authorize("U1", "C1", key)

    def test_reject_linked_state_directory(self):
        other = self.root / "other"
        other.mkdir()
        (other / "notion").symlink_to(self.root / "notion")
        with self.assertRaises(PermissionError):
            Auth(other, self.tokens)
