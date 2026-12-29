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
        self.client.chat_update.side_effect = lambda **kw: {"ok": True, "channel": kw["channel"], "ts": kw["ts"]}

    def press(self, *, apply=True, number=1, user="U9", channel="C9", ts=None, token=None, select=(), posted=None, state=None):
        posted = posted or self.client.chat_postMessage.call_args_list[number - 1].kwargs
        button = posted["blocks"][-1]["elements"][0 if apply else 1]
        self.assertEqual(button["action_id"], "model_apply" if apply else "model_dismiss")
        values = {}
        for block in posted["blocks"][1:-1]:
            boxes = block["elements"][0]
            self.assertEqual(boxes["action_id"], "model_targets")
            selected = [opt for opt in boxes["options"] if opt["value"] in select]
            values[block["block_id"]] = {"model_targets": {"type": "checkboxes", "selected_options": selected}}
        updates.respond(self.client, {
            "user": {"id": user}, "channel": {"id": channel}, "message": {"ts": ts or f"200.{number}"},
            "actions": [{**button, "value": token or button["value"]}],
            "state": {"values": values} if state is None else state,
        })

    def default(self, channel="C1"):
        return updates.defaults_for(channel, self.profile)[0]

    def test_effort_only_preserves_claude_alias_and_checks_the_actual_family(self):
        self.profile = replace(self.profile, model="sonnet", effort="medium")
        self.profile_for.return_value = self.profile
        for name in ("claude-opus-5-5", "claude-sonnet-5-5"):
            self.run.return_value = Mock(returncode=0, stdout=json.dumps({"result": "OK", "modelUsage": {name: {}}}))
            reply = updates.request(self.client, "C1", effort="high")
            if "opus" in name:
                self.client.chat_postMessage.assert_not_called()
        self.assertIn("sonnet　medium → high", reply)
        self.assertIn("sonnet　medium → high", self.client.chat_postMessage.call_args.kwargs["text"])
        self.assertIn("提案済み", updates.request(self.client, "C1", effort="high"))
        self.press(user="U1")
        self.assertEqual(updates.defaults_for("C1", self.profile), ("sonnet", "medium"))
        self.clock.time.return_value += updates.DAY + 1
        self.press()
        self.discover.assert_not_called()
        self.assertEqual(self.run.call_count, 3)
        argv = self.run.call_args.args[0]
        self.assertEqual((argv[argv.index("--model") + 1], argv[argv.index("--effort") + 1]), ("sonnet", "high"))
        updates.restore()
        self.assertEqual(updates.defaults_for("C1", self.profile), ("sonnet", "high"))
        self.assertEqual(updates.defaults_for("C2", self.profile), ("sonnet", "medium"))
        self.assertEqual(updates.defaults_for("C1", replace(self.profile, effort="low")), ("sonnet", "low"))
        self.assertIn("使用中", updates.request(self.client, "C1", effort="high"))
        self.client.chat_postMessage.assert_called_once()

    def test_effort_card_and_version_card_cannot_overwrite_each_other(self):
        for ch in ("C1", "C2"):
            self.default(ch)
        updates.scan(self.client)
        updates.request(self.client, "C1", effort="low")
        updates.request(self.client, "C2", effort="medium")
        latest = self.client.chat_update.call_args.kwargs
        self.assertEqual(latest["ts"], "200.2")
        self.press(number=2)
        self.assertEqual(updates.defaults_for("C1", self.profile), ("sol", "high"))
        self.press(number=2, posted=latest, select=["C1"])
        self.press(select=["C1", "C2"])
        self.assertEqual(updates.defaults_for("C1", self.profile), ("sol", "low"))
        self.assertEqual(updates.defaults_for("C2", self.profile), ("sol", "high"))
        self.press(select=["C2"])
        self.assertEqual(updates.defaults_for("C2", self.profile), (SOL["id"], "high"))
        self.clock.time.return_value += updates.DAY + 1
        updates.scan(self.client)
        self.assertIn('model_reasoning_effort="low"', self.run.call_args.args[0])
        self.press(number=3)
        self.assertEqual(updates.defaults_for("C1", self.profile), (SOL["id"], "low"))

    def test_effort_cannot_retarget_after_model_update_or_during_revalidation(self):
        updates.request(self.client, "C1", "sol")
        updates.request(self.client, "C1", effort="low")
        self.clock.time.return_value += updates.DAY + 1

        def accept_model(candidate, effort):
            if effort == "low":
                self.press(number=1)
            return True

        with patch.object(updates, "_available", side_effect=accept_model):
            self.press(number=2)
        self.press(number=2)
        self.assertEqual(updates.defaults_for("C1", self.profile), (SOL["id"], "high"))
        self.client.chat_update.assert_called_once()

    def test_joint_request_stays_pending_during_scan_and_needs_explicit_approval(self):
        self.assertIn("確認", updates.request(self.client, "C1", effort="invalid"))
        self.run.assert_not_called()
        updates.request(self.client, "C1", "Sol 6.3", "low")
        self.assertIn('model_reasoning_effort="low"', self.run.call_args.args[0])
        updates.scan(self.client)
        self.client.chat_update.assert_not_called()
        self.assertEqual(updates.defaults_for("C1", self.profile), ("sol", "high"))
        self.press()
        self.assertEqual(updates.defaults_for("C1", self.profile), (SOL["id"], "low"))

    def test_outdated_joint_request_does_not_block_future_scans(self):
        updates.request(self.client, "C1", "Sol 6.3", "low")
        updates.request(self.client, "C1", effort="medium")
        self.press(number=2)
        updates.scan(self.client)
        refreshed = self.client.chat_update.call_args.kwargs
        self.assertEqual(refreshed["ts"], "200.1")
        self.assertIn("medium", refreshed["text"])
        self.press(number=1)
        self.assertEqual(updates.defaults_for("C1", self.profile), ("sol", "medium"))
        self.press(posted=refreshed)
        self.assertEqual(updates.defaults_for("C1", self.profile), (SOL["id"], "medium"))

    def test_daily_scan_batches_checks_and_does_not_repeat_pending_or_dismissed_offers(self):
        self.assertEqual((self.default(), self.default("C2")), ("sol", "sol"))
        updates.scan(self.client)
        updates.scan(self.client)
        self.discover.assert_called_once()
        self.run.assert_called_once()
        self.client.chat_postMessage.assert_called_once()
        posted = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(posted["channel"], "C9")
        for field in ("C1", "C2", "gpt-6.2-sol", SOL["id"], "high", SOL["url"]):
            self.assertIn(field, str(posted))
        self.assertNotIn("private", str(posted))
        self.assertNotIn(str(self.root), str(posted))
        self.clock.time.return_value += updates.DAY + 1
        updates.scan(self.client)
        self.client.chat_update.assert_not_called()
        self.press(apply=False, select=["C2"])
        self.press(select=["C1"])
        self.clock.time.return_value += updates.DAY + 1
        updates.scan(self.client)
        self.assertEqual(self.discover.call_count, 3)
        self.client.chat_postMessage.assert_called_once()
        self.client.chat_update.assert_called_once()
        self.run.assert_called_once()
        self.assertEqual((self.default(), self.default("C2")), ("sol", "sol"))

    def test_only_selected_channels_change_across_checkbox_groups_and_restart(self):
        channels = [f"C{i:02}" for i in range(15)]
        for channel in channels:
            self.default(channel)
        updates.scan(self.client)
        posted = self.client.chat_postMessage.call_args.kwargs
        boxes = [block["elements"][0] for block in posted["blocks"][1:-1]]
        self.assertEqual([len(box["options"]) for box in boxes], [10, 5])
        self.assertTrue(all("initial_options" not in box for box in boxes))
        chosen = {"C00", "C14"}
        self.press(select=chosen)
        self.press(select=["C03"])
        self.client.chat_update.assert_called_once()
        self.assertEqual(self.client.chat_update.call_args.kwargs["blocks"], [])
        config.MODELS.pop(SOL["id"])
        updates.restore()
        for channel in channels:
            self.assertEqual(self.default(channel), SOL["id"] if channel in chosen else "sol")
        self.clock.time.return_value += updates.DAY + 1
        updates.scan(self.client)
        self.client.chat_postMessage.assert_called_once()
        self.run.assert_called_once()
        updates.request(self.client, "C03", "sol")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)

    def test_missing_wrong_or_unauthorized_selection_never_changes_defaults(self):
        self.default()
        self.default("C2")
        updates.scan(self.client)
        self.press()
        self.press(state={})
        self.press(select=["C1"], user="U1")
        self.press(select=["C1"], ts="100.1")
        self.press(select=["C1"], token="wrong")
        self.press(select=["C1"], channel="C1")
        block = self.client.chat_postMessage.call_args.kwargs["blocks"][1]["block_id"]
        for name, channels in [(block, ["C1", "C3"]), ("wrong", ["C1"])]:
            self.press(state={"values": {name: {"model_targets": {
                "type": "checkboxes", "selected_options": [{"value": ch} for ch in channels],
            }}}})
        self.client.chat_update.assert_not_called()
        self.assertEqual((self.default(), self.default("C2")), ("sol", "sol"))
        self.press(select=["C1"])
        self.assertEqual((self.default(), self.default("C2")), (SOL["id"], "sol"))

    def test_changed_selection_blocks_the_whole_batch_but_not_a_valid_subset(self):
        self.default()
        self.default("C2")
        updates.scan(self.client)
        self.profile_for.side_effect = lambda info: (replace(self.profile, work_dir=self.root / "moved")
                                                     if info["id"] == "C2" else self.profile)
        self.press(select=["C1", "C2"])
        self.client.chat_update.assert_not_called()
        self.assertEqual((self.default(), self.default("C2")), ("sol", "sol"))
        self.press(select=["C1"])
        self.assertEqual((self.default(), self.default("C2")), (SOL["id"], "sol"))

    def test_later_request_updates_original_post_and_invalidates_old_buttons(self):
        self.default()
        updates.scan(self.client)
        updates.request(self.client, "C2", "sol")
        self.client.chat_postMessage.assert_called_once()
        self.client.chat_update.assert_called_once()
        updated = self.client.chat_update.call_args.kwargs
        self.assertEqual(updated["ts"], "200.1")
        self.press()
        self.assertEqual(self.default(), "sol")
        self.press(posted=updated, select=["C2"])
        self.assertEqual((self.default(), self.default("C2")), ("sol", SOL["id"]))

    def test_efforts_share_a_card_and_are_rechecked_once_each_after_expiry(self):
        for ch in ("C1", "C2", "C3"):
            self.default(ch)
        self.profile_for.side_effect = lambda info: (replace(self.profile, effort="low")
                                                     if info["id"] == "C3" else self.profile)
        updates.scan(self.client)
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual(self.run.call_count, 2)
        self.clock.time.return_value += updates.DAY + 1
        self.press(select=["C1", "C2", "C3"])
        self.assertEqual(self.run.call_count, 4)
        self.assertEqual(self.discover.call_count, 2)
        for ch in ("C1", "C2", "C3"):
            self.assertEqual(self.default(ch), SOL["id"])

    def test_distinct_versions_are_separate_and_failed_effort_is_excluded(self):
        for ch in ("C1", "C2", "C3"):
            self.default(ch)
        self.profile_for.side_effect = lambda info: {
            "C1": self.profile, "C2": replace(self.profile, effort="low"), "C3": replace(self.profile, model="opus")
        }[info["id"]]
        with patch.object(updates, "_available", side_effect=lambda candidate, effort: effort != "low"):
            updates.scan(self.client)
        messages = [call.kwargs["text"] for call in self.client.chat_postMessage.call_args_list]
        self.assertEqual(len(messages), 2)
        self.assertIn(SOL["id"], messages[0])
        self.assertIn(OPUS["id"], messages[1])
        self.assertNotIn("C2", str(messages))
        self.assertNotIn("C2", threadstate.get(updates.KEY)["cards"])

    def test_daily_scan_keeps_a_pending_request_for_a_different_family(self):
        with patch.object(updates, "_available", return_value=True):
            updates.request(self.client, "C1", "opus")
            self.default("C2")
            updates.scan(self.client)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.press(number=1)
        self.assertEqual((self.default(), self.default("C2")), (OPUS["id"], "sol"))

    def test_incomplete_checkbox_state_cannot_dismiss_a_missing_group(self):
        for i in range(11):
            self.default(f"C{i}")
        updates.scan(self.client)
        block = self.client.chat_postMessage.call_args.kwargs["blocks"][1]
        options = block["elements"][0]["options"]
        self.press(state={"values": {block["block_id"]: {"model_targets": {
            "type": "checkboxes", "selected_options": options,
        }}}})
        self.client.chat_update.assert_not_called()
        self.assertEqual(self.default("C0"), "sol")

    def test_extra_channels_wait_for_the_next_scan_if_the_post_is_full(self):
        for ch in ("C1", "C2", "C3"):
            self.default(ch)
        with patch.object(updates, "MAX_TARGETS", 2):
            updates.scan(self.client)
            self.clock.time.return_value += updates.DAY + 1
            updates.scan(self.client)
            self.client.chat_update.assert_not_called()
            self.press(apply=False)
            self.clock.time.return_value += updates.DAY + 1
            updates.scan(self.client)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertIn("C3", self.client.chat_postMessage.call_args.kwargs["text"])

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
        self.assertEqual(updates.defaults_for("C1", replace(self.profile, name="default")), ("sol", "high"))
        self.assertEqual(updates.defaults_for("C1", replace(self.profile, model="opus")), ("opus", "high"))

    def test_display_names_and_ids_share_the_same_verified_proposal(self):
        for name in ("Sol 6.3", "GPT-6.3 Sol", "6.3 Sol", "Sol GPT-6.3", SOL["id"], "sol"):
            with self.subTest(name=name):
                self.assertIn("提案", updates.request(self.client, "C1", name))
        self.run.assert_called_once()
        argv = self.run.call_args.args[0]
        self.assertEqual(argv[argv.index("--model") + 1], SOL["id"])
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual(self.default(), "sol")
        self.press()
        self.assertEqual(self.default(), SOL["id"])
        self.assertIn("使用中", updates.request(self.client, "C1", "Sol 6.3"))
        self.run.assert_called_once()
        self.client.chat_postMessage.assert_called_once()

    def test_old_or_unknown_versions_are_never_replaced_by_an_available_version(self):
        for model in ("gpt-6.1-sol", "gpt-6.2-sol", "claude-opus-5-5", "gpt-6.3-sol-preview", "unknown",
                      "Sol 6", "Sol 6.30", "6.4 Sol", "Opus 5.5", "GPT-5.6 Opus", "Claude Sol 6.3",
                      "6.3", "Sol 6.3 preview", "Sol 6.3 6.4", "Opus 5.6 or Sol 6.3"):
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
        self.assertIn("確認できません", updates.request(self.client, "C1", "Sol 6.3"))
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

    def test_availability_probes_record_usage_without_polluting_a_thread(self):
        done = {"type": "turn.completed", "usage": {"input_tokens": 9, "cached_input_tokens": 4, "output_tokens": 1}}
        self.run.return_value = Mock(returncode=0, stdout=codex_reply().splitlines()[0] + "\n" + json.dumps(done))
        self.assertTrue(updates._available(SOL, "medium"))
        self.run.return_value = Mock(returncode=0, stdout=json.dumps({
            "result": "private", "modelUsage": {OPUS["id"]: {}},
            "usage": {"input_tokens": 9, "cache_read_input_tokens": 4, "cache_creation_input_tokens": 3, "output_tokens": 1}
        }))
        self.assertTrue(updates._available(OPUS, "low"))
        self.run.side_effect = subprocess.TimeoutExpired("private", 60)
        self.assertFalse(updates._available(OPUS, "low"))
        rows = [json.loads(line) for line in (self.root / "usage.jsonl").read_text().splitlines()]
        self.assertEqual([row["total_tokens"] for row in rows], [10, 17, None])
        self.assertTrue(all(row["probe"] and row["attempts"] == 1 for row in rows))
        self.assertEqual(rows[-1]["failure"], "timeout")
        self.assertFalse((self.root / "threads.json").exists())
        self.assertNotIn("private", str(rows))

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
            updates.request(self.client, "C1", "Claude Opus 5.6")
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
