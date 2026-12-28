"""モデル変更の提案と承認。公式情報、CLI、Slack を差し替え、一時的な threads.json だけを使う。"""

import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "ALLOWED_USER_IDS"):
    os.environ.setdefault(name, "test")

from src import config, model_catalog, model_updates as updates, profiles, threadstate  # noqa: E402

# 検証用の架空の更新候補。実際の提供状況には依存しない。
SOL = dict(provider="codex", id="gpt-6.3-sol", url="https://developers.openai.com/api/docs/models")
OPUS = dict(provider="claude", id="claude-opus-5-6", url="https://platform.claude.com/docs/en/models/overview")


def codex_reply(kind="item.completed", text="OK", outcome="turn.completed"):
    item = {"type": kind, "item": {"type": "agent_message", "text": text}}
    return json.dumps(item) + "\n" + json.dumps({"type": outcome})


class ModelUpdateTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(threadstate, "THREADS_FILE", self.root / "threads.json"))
        self.enterContext(patch.dict(config.MODELS))
        self.enterContext(patch.multiple(config, ADMIN_USER_IDS={"U9"}, ADMIN_CHANNEL_ID="C9", CLI_ENV={}))
        self.profile = profiles.Profile("research", "private", "{}", self.root / "work",
                                        guard=True, model="sol", effort="high")
        self.profile_for = self.enterContext(patch.object(profiles, "from_info", return_value=self.profile))
        self.discover = self.enterContext(patch.object(model_catalog, "discover", return_value={"sol": SOL, "opus": OPUS}))
        self.run = self.enterContext(patch.object(subprocess, "run", return_value=Mock(returncode=0, stdout=codex_reply())))
        self.clock = self.enterContext(patch.object(updates, "time"))
        self.clock.time.return_value = 1_800_000_000
        self.client = Mock()
        self.client.conversations_info.side_effect = lambda channel: {"channel": {"id": channel, "is_member": True}}
        self.client.chat_postMessage.side_effect = lambda **kw: {
            "ok": True, "channel": kw["channel"], "ts": f"200.{self.client.chat_postMessage.call_count}",
        }

    def press(self, *, apply=True, number=1, user="U9", channel="C9", ts=None, token=None):
        posted = self.client.chat_postMessage.call_args_list[number - 1].kwargs
        button = posted["blocks"][-1]["elements"][0 if apply else 1]
        self.assertEqual(button["action_id"], "model_apply" if apply else "model_dismiss")
        updates.respond(self.client, {
            "user": {"id": user}, "channel": {"id": channel}, "message": {"ts": ts or f"200.{number}"},
            "actions": [{**button, "value": token or button["value"]}],
        })

    def default(self, channel="C1"):
        return updates.default_for(channel, self.profile)

    def test_daily_scan_batches_checks_and_does_not_repeat_pending_or_dismissed_offers(self):
        self.assertEqual((self.default(), self.default("C2")), ("sol", "sol"))
        updates.scan(self.client)
        updates.scan(self.client)
        self.discover.assert_called_once()
        self.run.assert_called_once()
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        for call in self.client.chat_postMessage.call_args_list:
            self.assertEqual(call.kwargs["channel"], "C9")
            for field in ("gpt-6.2-sol", SOL["id"], "high", SOL["url"]):
                self.assertIn(field, call.kwargs["text"])
            self.assertNotIn("private", str(call))
            self.assertNotIn(str(self.root), str(call))
        self.press(apply=False)
        self.press()
        self.clock.time.return_value += updates.DAY + 1
        updates.scan(self.client)
        self.assertEqual(self.discover.call_count, 2)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.run.assert_called_once()
        self.assertEqual(self.default(), "sol")

    def test_disabled_admin_settings_stop_even_previously_registered_channels(self):
        self.default()
        for setting in ({"ADMIN_CHANNEL_ID": ""}, {"ADMIN_USER_IDS": set()}):
            with patch.multiple(config, **setting):
                updates.scan(self.client)
                self.clock.time.return_value += updates.DAY + 1
        self.discover.assert_not_called()
        self.client.chat_postMessage.assert_not_called()
        self.run.assert_not_called()

    def test_only_original_card_current_admin_and_unchanged_profile_can_apply(self):
        updates.request(self.client, "C1", "SOL")
        for wrong in ({"user": "U1"}, {"channel": "C1"}, {"ts": "201.2"}, {"token": "forged"}):
            self.press(**wrong)
        with patch.object(config, "ADMIN_USER_IDS", {"U8"}):
            self.press()
        for changed in ({"work_dir": self.root / "other"}, {"effort": "low"}, {"guard": False}, {"model": "opus"}):
            self.profile_for.return_value = replace(self.profile, **changed)
            self.press()
        self.profile_for.return_value = self.profile
        self.client.chat_update.assert_not_called()
        self.assertEqual(self.default(), "sol")
        self.press()
        self.press()
        self.client.chat_update.assert_called_once()
        self.assertEqual(self.default(), SOL["id"])
        self.assertEqual(self.default("C2"), "sol")

    def test_accepted_version_survives_restart_without_changing_other_defaults_or_old_threads(self):
        threadstate.update("C1:100.1", model="opus")
        updates.request(self.client, "C1", SOL["id"])
        self.press()
        config.MODELS.pop(SOL["id"])
        updates.restore()
        self.assertEqual(self.default(), SOL["id"])
        self.assertEqual(config.MODELS[SOL["id"]]["provider"], "codex")
        self.assertEqual(config.MODELS["sol"]["id"], "gpt-6.2-sol")
        self.assertEqual(threadstate.get("C1:100.1")["model"], "opus")
        self.assertEqual(updates.default_for("C1", replace(self.profile, name="default")), "sol")
        self.assertEqual(updates.default_for("C1", replace(self.profile, model="opus")), "opus")

    def test_old_or_unknown_versions_are_never_replaced_by_an_available_version(self):
        for model in ("gpt-6.1-sol", "gpt-6.2-sol", "claude-opus-5-5", "gpt-6.3-sol-preview", "unknown"):
            updates.request(self.client, "C1", model)
        self.run.assert_not_called()
        self.client.chat_postMessage.assert_not_called()
        updates.request(self.client, "C1", SOL["id"].upper())
        argv = self.run.call_args.args[0]
        self.assertEqual(argv[argv.index("--model") + 1], SOL["id"])
        self.assertIn("--ephemeral", argv)
        self.assertIn("read-only", argv)
        self.assertEqual(self.run.call_args.kwargs["input"], "Reply with OK.")
        self.assertNotIn("private", str(self.run.call_args))
        self.assertEqual(self.default(), "sol")

    def test_scan_does_not_offer_downgrades_or_cross_family_changes(self):
        self.discover.return_value = {"sol": {**SOL, "id": "gpt-6.1-sol"}, "opus": OPUS}
        self.default()
        updates.scan(self.client)
        self.run.assert_not_called()
        self.client.chat_postMessage.assert_not_called()

    def test_absent_public_candidate_does_not_trigger_a_probe_or_a_proposal(self):
        self.discover.return_value = {}
        self.default()
        updates.scan(self.client)
        updates.request(self.client, "C1", SOL["id"])
        self.run.assert_not_called()
        self.client.chat_postMessage.assert_not_called()
        self.assertEqual(self.default(), "sol")

    def test_replacing_pending_proposal_disables_the_old_button(self):
        updates.request(self.client, "C1", "sol")
        self.discover.return_value = {"sol": {**SOL, "id": "gpt-7-sol"}}
        updates.request(self.client, "C1", "sol")
        self.press(number=1)
        self.client.chat_update.assert_not_called()
        self.assertEqual(self.default(), "sol")
        self.press(number=2)
        self.assertEqual(self.default(), "gpt-7-sol")
        self.assertNotIn(SOL["id"], config.MODELS)

    def test_failed_and_incomplete_codex_probes_never_generate_buttons(self):
        for output in ["bad json", codex_reply("item.started"), codex_reply(text=""), codex_reply(outcome="turn.failed")]:
            self.run.return_value = Mock(returncode=0, stdout=output)
            updates.request(self.client, "C1", "sol")
        self.run.side_effect = subprocess.TimeoutExpired("codex", 60)
        updates.request(self.client, "C1", "sol")
        self.client.chat_postMessage.assert_not_called()
        self.assertEqual(self.default(), "sol")

    def test_claude_requires_the_exact_id_in_model_usage(self):
        for actual in ("claude-opus-5-5", OPUS["id"]):
            result = json.dumps({"result": "OK", "is_error": False, "modelUsage": {actual: {}}})
            self.run.return_value = Mock(returncode=0, stdout=result)
            updates.request(self.client, "C1", "Opus")
            if actual != OPUS["id"]:
                self.client.chat_postMessage.assert_not_called()
        argv = self.run.call_args.args[0]
        self.assertEqual(argv[argv.index("--model") + 1], OPUS["id"])
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertIn("--no-session-persistence", argv)
        self.press()
        self.assertEqual(self.default(), OPUS["id"])

    def test_expired_button_requires_both_current_catalog_and_fresh_cli_confirmation(self):
        updates.request(self.client, "C1", "sol")
        self.clock.time.return_value += updates.DAY + 1
        self.discover.return_value = {"sol": {**SOL, "id": "gpt-7-sol"}}
        self.press()
        self.run.assert_called_once()
        self.discover.return_value = {"sol": SOL}
        self.run.return_value = Mock(returncode=1, stdout=codex_reply())
        self.press()
        self.assertEqual(self.default(), "sol")
        self.client.chat_update.assert_not_called()
        self.run.return_value = Mock(returncode=0, stdout=codex_reply())
        self.press()
        self.assertEqual(self.default(), SOL["id"])

    def test_unconfirmed_or_misdelivered_cards_are_never_accepted(self):
        self.client.chat_postMessage.side_effect = [{"ok": False, "ts": "200.1"}, {"ts": "200.2", "channel": "C1"}]
        for index in (1, 2):
            updates.request(self.client, "C1", "sol")
            self.press(number=index)
            self.assertEqual(self.default(), "sol")
        self.client.chat_update.assert_not_called()
