"""Notion キー登録は一時ファイル、架空の ID と模擬 API だけで確かめる。"""

import io
import os
import tempfile
import unittest
import warnings
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import dotenv

from src import setup_notion as setup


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
        self.api = self.enterContext(patch.object(setup, "Notion"))
        self.api.return_value.sources.return_value = {"items": []}

    def command(self, *args, success=False):
        stream = io.StringIO()
        with patch.object(setup.sys, "argv", ["setup_notion", *args]), redirect_stdout(stream), redirect_stderr(stream):
            self.assertEqual(setup.main(), 0 if success else 1)
        text = stream.getvalue()
        for secret in ("new-example", "old-example"):
            self.assertNotIn(secret, text)
        if not success:
            self.assertEqual(self.path.read_bytes(), self.original)
        return text

    def test_register_after_read_even_if_only_pages_are_shared(self):
        answer = self.command("U12345678", success=True)
        self.api.assert_called_once_with("new-example")
        self.api.return_value.sources.assert_called_once_with()
        self.assertIn("接続を確認", answer)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.path.read_bytes().startswith(self.original))
        self.assertEqual(dotenv.dotenv_values(self.path)["NOTION_TOKEN_U12345678"], "new-example")

    def test_no_argv_secrets_or_unknown_users_or_redirected_input(self):
        for args in (("U12345678", "new-example"), ("U123",), ("U12345678\nOTHER",)):
            with self.subTest(args=args):
                self.command(*args)
        self.tty.isatty.return_value = False
        self.command("U12345678")
        self.prompt.assert_not_called()
        self.api.assert_not_called()

    def test_environment_controls_access_and_takes_priority_for_token(self):
        os.environ["ALLOWED_USER_IDS"] = "U23456789"
        self.command("U12345678")
        os.environ["NOTION_TOKEN_U23456789"] = "old-example"
        self.assertIn("環境変数", self.command("U23456789"))
        self.prompt.assert_not_called()
        del os.environ["NOTION_TOKEN_U23456789"]
        self.command("U23456789", success=True)

    def test_replacement_needs_explicit_confirmation(self):
        self.assertIn("定期実行", self.command("W23456789"))
        self.confirm.return_value = "yes"
        self.command("W23456789", success=True)
        self.assertEqual(dotenv.dotenv_values(self.path)["NOTION_TOKEN_W23456789"], "new-example")

    def test_no_echo_fallback_or_invalid_input(self):
        def fallback(_):
            warnings.warn("new-example", setup.getpass.GetPassWarning)
            return "new-example"
        self.prompt.side_effect = fallback
        self.command("U12345678")
        self.prompt.side_effect = None
        for value in ("", "new-example\nOTHER=1"):
            with self.subTest(value=value):
                self.prompt.return_value = value
                self.command("U12345678")
        self.api.assert_not_called()

    def test_failed_or_uncertain_check_never_changes_key_or_shows_api_error(self):
        for response in (TimeoutError("new-example"), None, {}):
            with self.subTest(response=response):
                self.api.return_value.sources.side_effect = [response]
                self.command("W23456789")
                self.confirm.assert_not_called()

    def test_configuration_changes_during_validation_are_preserved(self):
        def change():
            self.original += b"OTHER=test\n"
            self.path.write_bytes(self.original)
            return {"items": []}
        self.api.return_value.sources.side_effect = change
        self.command("U12345678")

    def test_unsafe_permissions_and_symlinks_rejected_before_key_prompt(self):
        self.path.chmod(0o644)
        self.assertIn("chmod 600", self.command("U12345678"))
        self.path.chmod(0o600)
        original = self.path.rename(self.path.with_suffix(".backup"))
        self.path.symlink_to(original)
        self.command("U12345678")
        self.prompt.assert_not_called()

    def test_write_failure_never_shows_secret(self):
        with patch.object(setup.dotenv, "set_key", side_effect=OSError("new-example")):
            self.command("U12345678")
