"""assistant の認証を 両 CLI の環境から除く。"""

import os
import runpy
import unittest
from pathlib import Path
from unittest import mock


class AssistantEnvironmentTest(unittest.TestCase):
    def test_assistant_tokens_are_not_passed_to_either_provider(self):
        config = Path(__file__).resolve().parents[1] / "src/infrastructure/settings/config.py"
        env = dict.fromkeys(("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS", "GITHUB_TOKEN", "FILE_ONLY_TOKEN"), "fixture")
        with (mock.patch.dict(os.environ, env, clear=True), mock.patch("dotenv.load_dotenv"),
              mock.patch("dotenv.dotenv_values", return_value={"FILE_ONLY_TOKEN": ""})):
            settings = runpy.run_path(str(config), run_name="research_agent.infrastructure.settings.test_config")
        for key in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "GITHUB_TOKEN", "FILE_ONLY_TOKEN"):
            self.assertNotIn(key, settings["CLAUDE_ENV"])
            self.assertNotIn(key, settings["SERVER_ENV"])


if __name__ == "__main__":
    unittest.main()
