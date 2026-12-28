"""対話の指示と、この依頼で実際に使えるツールが一致するかを確かめる。"""

import unittest
from itertools import product

from src import prompts, request_tools


class InteractivePromptTest(unittest.TestCase):
    def test_hints_match_enabled_tools_without_including_jobs(self):
        for experiments, paper, improvements in product((False, True), repeat=3):
            context = dict(experiments=experiments, paper=paper, improvements=improvements,
                           timezone="Asia/Tokyo", jobs=[{"task": "非公開の予定"}])
            with self.subTest(experiments=experiments, paper=paper, improvements=improvements):
                hints = prompts.interactive(context)
                enabled = {tool["name"] for tool in request_tools._tools(context)}
                for name in request_tools.NAMES:
                    if name not in enabled:
                        self.assertNotIn(name, hints)
                self.assertNotIn("非公開の予定", hints)

    def test_quoted_text_does_not_expand_template_fields(self):
        command = "echo '{id} {commands}'"
        self.assertIn(command, prompts.render("pending_review", commands=command))
