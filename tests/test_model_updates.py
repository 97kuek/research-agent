"""モデル変更の提案と承認。公式情報、CLI、Slack を差し替え、一時的な threads.sqlite3 だけを使う。"""

import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from slack_sdk.errors import SlackApiError

from bot_case import config
from src import model_catalog, model_updates as updates, profiles, threadstate

# 検証用の架空の更新候補。実際の提供状況には依存しない。
SOL = dict(provider="codex", id="gpt-6.3-sol", url="https://developers.openai.com/api/docs/models")
OPUS = dict(provider="claude", id="claude-opus-5-6", url="https://platform.claude.com/docs/en/models/overview")
CODEX_REPLY = '{"type":"item.completed","item":{"type":"agent_message","text":"OK"}}\n{"type":"turn.completed"}'


class ModelUpdateTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(threadstate, "THREADS_FILE", self.root / "threads.sqlite3"))
        self.enterContext(patch.dict(config.MODELS))
        self.enterContext(patch.multiple(config, ADMIN_USER_IDS={"U9"}, ADMIN_CHANNEL_ID="C9", CLI_ENV={}))
        self.profile = profiles.Profile("research", "private", "{}", self.root / "work",
                                        guard=True, model="sol", effort="high")
        self.admin_profile = replace(self.profile, name="default", guard=False, model=None, effort="medium")
        self.enterContext(patch.object(config, "ADMIN_MODEL", "astra"))
        self.profile_for = self.enterContext(patch.object(profiles, "from_info", side_effect=lambda info:
                                            self.admin_profile if info["id"] == "C9" else self.profile))
        self.discover = self.enterContext(patch.object(model_catalog, "discover", return_value={"sol": SOL, "opus": OPUS}))
        self.run = Mock(return_value=Mock(returncode=0, stdout=CODEX_REPLY))
        cli = Mock(run=self.run, TimeoutExpired=subprocess.TimeoutExpired)
        self.enterContext(patch.object(updates, "subprocess", cli))
        self.clock = self.enterContext(patch.object(updates, "time"))
        self.clock.time.return_value = 1_800_000_000
        self.client = Mock()
        self.notice = self.enterContext(patch.object(updates.slack_delivery, "post_reply"))
        self.admin = {"id": "C9", "is_member": True, "is_ext_shared": False}
        self.client.conversations_info.side_effect = lambda channel: {
            "channel": self.admin if channel == "C9" else {"id": channel, "is_member": True, "is_ext_shared": False}}
        self.client.conversations_replies.side_effect = lambda **kw: {"messages": [{"ts": kw["ts"]}]}
        self.client.chat_postMessage.side_effect = lambda **kw: {
            "ok": True, "channel": kw["channel"], "ts": f"200.{self.client.chat_postMessage.call_count}",
        }
        self.client.chat_update.side_effect = lambda **kw: {"ok": True, "channel": kw["channel"], "ts": kw["ts"]}

    def press(self, *, apply=True, number=1, user="U9", channel="C9", ts=None, token=None, select=(), state=None,
              updated=None):
        posted = updated or self.client.chat_postMessage.call_args_list[number - 1].kwargs
        button = posted["blocks"][-1]["elements"][0 if apply else 1]
        self.assertEqual(button["action_id"], "model_apply" if apply else "model_dismiss")
        values = {}
        for block in posted["blocks"][1:-1]:
            boxes = block["elements"][0]
            self.assertEqual(boxes["action_id"], "model_targets")
            selected = [opt for opt in boxes["options"] if opt["value"] in select]
            values[block["block_id"]] = {"model_targets": {"type": "checkboxes", "selected_options": selected}}
        updates.respond(self.client, {
            "user": {"id": user}, "channel": {"id": channel}, "message": {"ts": ts or posted.get("ts", f"200.{number}")},
            "actions": [{**button, "value": token or button["value"]}],
            "state": {"values": values} if state is None else state,
        })

    def default(self, channel="C1"):
        return updates.defaults_for(channel, self.profile, register=True)[0]

    def offer_to_both_channels(self):
        self.assertEqual((self.default(), self.default("C2")), ("sol", "sol"))
        updates.scan(self.client)

    def test_initial_models_respect_installed_clis_explicit_settings_and_previous_approvals(self):
        study = replace(self.profile, model=None, effort="medium")
        threadstate.update(updates.KEY, channels={"C2": dict(id="haiku", base="sonnet",
                                                             effort="high", base_effort="medium")})
        for binaries, expected in [({"codex"}, ("sol", "astra")), ({"claude"}, ("opus", "opus")),
                                   ({"codex", "claude"}, ("sol", "astra"))]:
            with (self.subTest(binaries=binaries), patch.multiple(config, CODEX_BIN="codex", CLAUDE_BIN="claude"),
                  patch("shutil.which", side_effect=binaries.__contains__)):
                research_model, admin_model = config._initial_models()
                with patch.multiple(config, DEFAULT_MODEL=research_model, ADMIN_MODEL=admin_model):
                    self.assertEqual(updates.defaults_for("C1", study), (expected[0], "medium"))
                    self.assertEqual(updates.defaults_for("C9", self.admin_profile), (expected[1], "medium"))
                    self.assertEqual(updates.defaults_for("C2", study), ("haiku", "high"))
                    self.assertEqual(updates.defaults_for("C9", self.profile), ("sol", "high"))
        self.assertEqual(set(threadstate.get(updates.KEY)["channels"]), {"C2"})
        self.default()
        with patch.object(updates, "_lock", new=None):
            self.assertEqual(self.default(), "sol")

    def test_admin_default_changes_only_after_confirmation_and_survives_restart(self):
        admin = self.admin_profile
        self.assertEqual(updates.defaults_for("C9", admin), ("astra", "medium"))
        with patch.object(self.client, "chat_postMessage", side_effect=ValueError):
            self.assertIn("確認できません", updates.request(self.client, "C9", "Sol"))
        self.assertIsNone(updates.request(self.client, "C9", "Sol"))
        self.assertIn("修正案", self.client.chat_postMessage.call_args.kwargs["text"])
        self.assertIn("提案済み", updates.request(self.client, "C9", "Sol"))
        self.press(user="U1")
        self.assertEqual(updates.defaults_for("C9", admin), ("astra", "medium"))
        self.press()
        self.assertIn("棚卸し", self.client.chat_update.call_args.kwargs["text"])
        config.MODELS.pop(SOL["id"])
        updates.restore()
        self.assertEqual(updates.defaults_for("C9", admin), (SOL["id"], "medium"))
        self.assertEqual(self.default(), "sol")
        self.admin["is_ext_shared"] = True
        updates.request(self.client, "C9", effort="high")
        self.client.chat_postMessage.assert_called_once()

    def test_effort_only_preserves_claude_alias_and_checks_the_actual_family(self):
        self.profile = replace(self.profile, model="sonnet", effort="medium")
        for name in ("claude-opus-5-5", "claude-sonnet-5-5"):
            self.run.return_value = Mock(returncode=0, stdout=json.dumps({"result": "OK", "modelUsage": {name: {}}}))
            updates.request(self.client, "C1", effort="high")
            if "opus" in name:
                self.client.chat_postMessage.assert_not_called()
        self.assertEqual(updates.defaults_for("C1", self.profile), ("sonnet", "medium"))
        self.press()
        self.assertEqual(updates.defaults_for("C1", self.profile), ("sonnet", "high"))
        self.assertEqual(updates.defaults_for("C2", self.profile), ("sonnet", "medium"))

    def test_reclick_only_redisplays_the_saved_selection_to_the_original_admin(self):
        self.offer_to_both_channels()
        self.enterContext(patch.object(config, "ALLOWED_USER_IDS", {"U1"}))
        for channel, owner, thread in [("C1", "U1", "10.1"), ("C1", "U1", "10.1"), ("C1", "U1", "10.2"),
                                       ("C1", "U2", "10.3"), ("C2", "U1", "10.4")]:
            receipt = updates.request(self.client, channel, "sol", thread=thread, owner=owner,
                                      pending_message="変更を申請しました。", approved_message="承認されました！")
            self.assertIn("変更を申請しました。", receipt)
        self.client.chat_postMessage.assert_called_once()
        with patch.object(self.client, "chat_update", side_effect=TimeoutError) as first:
            self.press(select=["C1"])
        self.assertEqual((self.default(), self.default("C2")), (SOL["id"], "sol"))
        self.notice.assert_called_once()
        self.assertEqual(self.notice.call_args.args[:3], (self.client, "C9", "200.1"))
        self.assertNotIn("U9", self.notice.call_args.args[3])
        self.clock.time.return_value += updates.DAY + 1
        self.press(token="wrong")
        self.press(ts="201.1")
        with patch.object(config, "ADMIN_USER_IDS", {"U8", "U9"}):
            self.press(user="U8")
        with patch.dict(self.admin, is_ext_shared=True):
            self.press()
        with patch.object(self, "profile", replace(self.profile, work_dir=self.root / "moved")):
            self.press()
        self.client.chat_update.assert_not_called()
        self.press(select=["C2"])
        self.press(apply=False)
        self.client.chat_update.assert_called_once_with(**first.call_args.kwargs)
        self.assertEqual((self.default(), self.default("C2")), (SOL["id"], "sol"))
        self.run.assert_called_once()
        sent = [call.kwargs for call in self.client.chat_postMessage.call_args_list[1:]]
        self.assertCountEqual([(post["channel"], post["thread_ts"]) for post in sent],
                              [("C1", "10.1"), ("C1", "10.2")])
        self.assertTrue(all(post["text"] == "承認されました！\nSol 6.3（high）" for post in sent))

    def test_stale_result_cannot_replace_a_new_offer_for_part_of_the_group(self):
        self.offer_to_both_channels()
        with patch.object(self.client, "chat_update", return_value={"ts": "200.1", "channel": "C8"}):
            self.press(apply=False)
        self.notice.assert_called_once()
        updates.request(self.client, "C1", "sol")
        self.press(number=1, select=["C2"])
        self.client.chat_update.assert_not_called()
        self.press(number=2)
        self.assertEqual((self.default(), self.default("C2")), (SOL["id"], "sol"))
        self.assertEqual(self.client.chat_update.call_args.kwargs["ts"], "200.2")

    def test_same_request_during_model_checks_keeps_only_the_live_origin_threads(self):
        self.enterContext(patch.object(config, "ALLOWED_USER_IDS", {"U1"}))

        def request(thread):
            return updates.request(self.client, "C1", "sol", thread=thread, owner="U1",
                                   pending_message="確認中です。", approved_message="承認されました！")

        def concurrent_probe(*_):
            with patch.object(updates, "_available", return_value=True):
                request("10.1")
            return True

        with patch.object(updates, "_available", side_effect=concurrent_probe):
            request("10.2")
        self.client.chat_postMessage.assert_called_once()
        self.assertNotIn("承認されました", str(self.client.chat_postMessage.call_args))
        self.clock.time.return_value += updates.DAY + 1
        self.client.conversations_replies.side_effect = lambda **kw: {
            "messages": [{"ts": kw["ts"], "subtype": "tombstone" if kw["ts"] == "10.1" else ""}]}
        with patch.object(updates, "_available", side_effect=lambda *_: bool(request("10.3"))):
            self.press()
        self.press()
        self.assertEqual(self.default(), SOL["id"])
        self.assertCountEqual([call.kwargs["thread_ts"] for call in self.client.chat_postMessage.call_args_list[1:]],
                              ["10.2", "10.3"])

    def test_new_effort_offer_survives_redisplay_of_a_dismissed_card(self):
        updates.request(self.client, "C1", effort="low")
        with patch.object(self.client, "chat_update", side_effect=TimeoutError):
            self.press(apply=False)

        def offer_while_displaying(**message):
            self.assertIn("見送り", message["text"])
            updates.request(self.client, "C1", effort="medium")
            return {"ok": True, "channel": "C9", "ts": message["ts"]}

        with patch.object(self.client, "chat_update", side_effect=offer_while_displaying):
            self.press()
        self.assertEqual(updates.defaults_for("C1", self.profile), ("sol", "high"))
        self.press(number=2)
        self.assertEqual(updates.defaults_for("C1", self.profile), ("sol", "medium"))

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

    def test_model_offer_cannot_downgrade_a_retargeted_alias(self):
        updates.request(self.client, "C1", "sol")
        before = threadstate.get(updates.KEY)["cards"]["C1"]["details"]
        self.assertEqual(before["old_id"], config.MODELS["sol"]["id"])
        with patch.dict(config.MODELS["sol"], id="gpt-6.4-sol"):
            self.press()
            self.assertEqual(self.default(), "sol")
            self.client.chat_update.assert_not_called()
            self.notice.assert_called_once()
            self.assertEqual(self.notice.call_args.args[:3], (self.client, "C9", "200.1"))

    def test_legacy_offer_needs_a_new_confirmation_of_the_full_source_id(self):
        updates.request(self.client, "C1", "sol")
        with threadstate.edit(updates.KEY) as data:
            del data["cards"]["C1"]["details"]["old_id"]
        self.press()
        self.assertEqual(self.default(), "sol")
        updates.request(self.client, "C1", "sol")
        revised = self.client.chat_update.call_args.kwargs
        self.assertIn(config.MODELS["sol"]["id"], revised["text"])
        self.press()
        self.assertEqual(self.default(), "sol")
        self.press(updated=revised)
        self.assertEqual(self.default(), SOL["id"])

    def test_joint_request_stays_pending_during_scan_and_needs_explicit_approval(self):
        self.assertIn("確認待ち", updates.request(self.client, "C1", "Sol 6.3", "low"))
        self.discover.assert_called_once_with(provider="codex")
        self.assertIn('model_reasoning_effort="low"', self.run.call_args.args[0])
        card = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn(f"変更前\n{config.MODELS['sol']['id']}（high）\n\n変更後\n{SOL['id']}（low）", card)
        updates.scan(self.client)
        self.client.chat_update.assert_not_called()
        self.assertEqual(updates.defaults_for("C1", self.profile), ("sol", "high"))
        self.press()
        self.assertEqual(updates.defaults_for("C1", self.profile), (SOL["id"], "low"))

    def test_daily_scan_batches_checks_and_does_not_repeat_pending_or_dismissed_offers(self):
        self.offer_to_both_channels()
        updates.scan(self.client)
        self.discover.assert_called_once()
        self.run.assert_called_once()
        self.client.chat_postMessage.assert_called_once()
        posted = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(posted["channel"], "C9")
        for field in ("C1", "C2", SOL["id"], SOL["url"]):
            self.assertIn(field, str(posted))
        self.assertNotIn("private", str(posted))
        self.assertNotIn(str(self.root), str(posted))
        self.clock.time.return_value += updates.DAY + 1
        updates.scan(self.client)
        self.client.conversations_replies.assert_called_once_with(channel="C9", ts="200.1", limit=1)
        self.client.chat_update.assert_not_called()
        self.press(apply=False, select=["C2"])
        self.press(select=["C1"])
        self.clock.time.return_value += updates.DAY + 1
        updates.scan(self.client)
        self.client.chat_postMessage.assert_called_once()
        self.client.chat_update.assert_called_once()
        self.run.assert_called_once()
        self.assertEqual((self.default(), self.default("C2")), ("sol", "sol"))

    def test_only_confirmed_deletion_reopens_a_pending_request(self):
        updates.request(self.client, "C1", "sol")
        self.assertIn("提案済み", updates.request(self.client, "C1", "sol"))
        self.client.conversations_replies.side_effect = [
            TimeoutError(), {"messages": []}, SlackApiError("denied", {"error": "missing_scope"}),
            SlackApiError("deleted", {"error": "thread_not_found"}),
        ]
        for _ in range(3):
            self.assertIn("確認できません", updates.request(self.client, "C1", "sol"))
        self.client.chat_postMessage.assert_called_once()
        self.run.assert_called_once()
        updates.request(self.client, "C1", "sol")
        self.press(number=1)
        self.assertEqual(self.default(), "sol")
        self.press(number=2)
        self.assertEqual(self.default(), SOL["id"])

    def test_replacing_a_deleted_group_card_preserves_all_targets_and_requires_a_new_selection(self):
        updates.request(self.client, "C1", "sol")
        with patch.object(self.client, "chat_update", side_effect=SlackApiError("deleted", {"error": "message_not_found"})):
            updates.request(self.client, "C2", "sol")
        self.press(number=1)
        self.press(number=2)
        self.assertEqual((self.default(), self.default("C2")), ("sol", "sol"))
        self.press(number=2, select=["C1", "C2"])
        self.assertEqual((self.default(), self.default("C2")), (SOL["id"], SOL["id"]))

    def test_only_selected_channels_change_across_checkbox_groups_and_restart(self):
        channels = [f"C{i:02}" for i in range(11)]
        for channel in channels:
            self.default(channel)
        updates.scan(self.client)
        posted = self.client.chat_postMessage.call_args.kwargs
        boxes = [block["elements"][0] for block in posted["blocks"][1:-1]]
        self.assertTrue(all("initial_options" not in box for box in boxes))
        for box in boxes:
            for option in box["options"]:
                self.assertIn(f"<#{option['value']}>\n変更前\n", option["text"]["text"])
        chosen = {"C00", "C10"}
        self.press(select=chosen)
        self.press(select=["C03"])
        self.client.chat_update.assert_called_once()
        config.MODELS.pop(SOL["id"])
        updates.restore()
        for channel in channels:
            self.assertEqual(self.default(channel), SOL["id"] if channel in chosen else "sol")

    def test_missing_wrong_or_unauthorized_selection_never_changes_defaults(self):
        self.offer_to_both_channels()
        self.press()
        for change in (dict(state={}), dict(user="U1"), dict(ts="100.1"), dict(token="wrong"), dict(channel="C1")):
            with self.subTest(change=change):
                self.press(select=["C1"], **change)
                self.client.chat_update.assert_not_called()
        with patch.dict(self.admin, is_ext_shared=True):
            self.press(select=["C1"])
        block = self.client.chat_postMessage.call_args.kwargs["blocks"][1]["block_id"]
        for name, channels in [(block, ["C1", "C3"]), ("wrong", ["C1"])]:
            self.press(state={"values": {name: {"model_targets": {
                "type": "checkboxes", "selected_options": [{"value": ch} for ch in channels],
            }}}})
        self.client.chat_update.assert_not_called()
        self.assertEqual((self.default(), self.default("C2")), ("sol", "sol"))

    def test_workspace_change_during_probe_blocks_the_whole_batch_but_not_a_valid_subset(self):
        self.offer_to_both_channels()
        self.clock.time.return_value += updates.DAY + 1

        def move_workspace(candidate, effort):
            moved = replace(self.profile, work_dir=self.root / "moved")
            self.profile_for.side_effect = lambda info: moved if info["id"] == "C2" else self.profile
            return True

        with patch.object(updates, "_available", side_effect=move_workspace):
            self.press(select=["C1", "C2"])
        self.client.chat_update.assert_not_called()
        self.assertEqual((self.default(), self.default("C2")), ("sol", "sol"))
        self.press(select=["C1"])
        self.assertEqual((self.default(), self.default("C2")), (SOL["id"], "sol"))

    def test_workspace_change_during_initial_probe_stops_publication(self):
        def move_workspace(candidate, effort):
            self.profile = replace(self.profile, work_dir=self.root / "moved")
            return True

        with patch.object(updates, "_available", side_effect=move_workspace):
            self.assertIn("変わりました", updates.request(self.client, "C1", "sol"))
        self.client.chat_postMessage.assert_not_called()

    def test_codex_checks_requested_version_and_rejects_replaced_button(self):
        for model in ("gpt-6.1-sol", "gpt-6.3-sol-preview", "Sol 6.30", "Claude Sol 6.3"):
            with self.subTest(model=model):
                updates.request(self.client, "C1", model)
                self.run.assert_not_called()
                self.client.chat_postMessage.assert_not_called()
        updates.request(self.client, "C1", SOL["id"].upper())
        argv = self.run.call_args.args[0]
        self.assertEqual(argv[argv.index("--model") + 1], SOL["id"])
        self.assertIn("--ephemeral", argv)
        self.assertIn("read-only", argv)
        self.assertIn('web_search="disabled"', argv)
        for feature in ("shell_tool", "unified_exec", "computer_use"):
            self.assertEqual(argv[argv.index(feature) - 1], "--disable")
        self.assertNotIn("private", str(self.run.call_args))
        self.assertEqual(self.default(), "sol")
        self.discover.return_value = {"sol": {**SOL, "id": "gpt-7-sol"}}
        updates.request(self.client, "C1", "sol")
        self.press(number=1)
        self.client.chat_postMessage.assert_called_once()
        self.client.chat_update.assert_called_once()
        self.assertEqual(self.default(), "sol")
        self.press(updated=self.client.chat_update.call_args.kwargs)
        self.assertEqual(self.default(), "gpt-7-sol")
        self.assertNotIn(SOL["id"], config.MODELS)

    def test_manual_request_replaces_only_its_channel_and_requires_new_approval(self):
        self.offer_to_both_channels()
        # 旧版には自動通知かどうかの記録がなくても、明示的な変更依頼を優先する。
        with threadstate.edit(updates.KEY) as state:
            state["cards"]["C1"].pop("automatic")
        self.assertIn("確認待ち", updates.request(self.client, "C1", "astra"))
        remaining = self.client.chat_update.call_args.kwargs
        self.assertIn("<#C2>", remaining["text"])
        self.assertNotIn("<#C1>", remaining["text"])
        self.assertIn(SOL["url"], remaining["text"])
        self.press(number=1, select=["C1", "C2"])
        self.press(number=1, apply=False)
        self.assertEqual((self.default(), self.default("C2")), ("sol", "sol"))
        self.press(updated=remaining)
        self.press(number=2)
        self.assertEqual((self.default(), self.default("C2")), (config.MODELS["astra"]["id"], SOL["id"]))

    def test_an_explicit_request_survives_a_newer_automatic_scan_even_for_the_same_candidate(self):
        self.default()
        updates.scan(self.client)
        self.assertIn("提案済み", updates.request(self.client, "C1", "sol"))
        self.clock.time.return_value += updates.DAY + 1
        self.discover.return_value = {"sol": {**SOL, "id": "gpt-7-sol"}}
        updates.scan(self.client)
        self.run.assert_called_once()
        self.client.chat_update.assert_not_called()
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual(self.default(), "sol")

    def test_failed_replacement_preserves_the_previous_proposal(self):
        self.default()
        updates.scan(self.client)
        with patch.object(updates, "_available", return_value=False):
            self.assertIn("確認できません", updates.request(self.client, "C1", "astra"))
        self.client.chat_update.assert_not_called()
        with patch.object(self.client, "chat_update", side_effect=TimeoutError):
            self.assertIn("確認できません", updates.request(self.client, "C1", "astra"))
        self.press()
        self.assertEqual(self.default(), SOL["id"])

    def test_scan_during_manual_probe_loses_to_the_request_and_existing_destination_is_reused(self):
        updates.request(self.client, "C2", "astra")

        def during_probe(candidate, effort):
            if candidate["id"] == config.MODELS["astra"]["id"]:
                updates.scan(self.client)
            return True

        with patch.object(updates, "_available", side_effect=during_probe):
            updates.request(self.client, "C1", "astra")
        merged, retired = (call.kwargs for call in self.client.chat_update.call_args_list)
        self.assertEqual((merged["ts"], retired["ts"], retired["blocks"]), ("200.1", "200.2", []))
        self.press(number=1)
        self.press(number=2)
        self.assertEqual((self.default(), self.default("C2")), ("sol", "sol"))
        self.press(updated=merged, select=["C1"])
        self.assertEqual((self.default(), self.default("C2")), (config.MODELS["astra"]["id"], "sol"))

    def test_failed_group_refresh_is_retried_without_applying_the_stale_selection(self):
        self.offer_to_both_channels()
        with patch.object(self.client, "chat_update", side_effect=TimeoutError):
            updates.request(self.client, "C1", "astra")
        self.press(select=["C1", "C2"])
        remaining = self.client.chat_update.call_args.kwargs
        self.assertEqual((self.default(), self.default("C2")), ("sol", "sol"))
        self.press(updated=remaining)
        self.press(number=2)
        self.assertEqual((self.default(), self.default("C2")), (config.MODELS["astra"]["id"], SOL["id"]))

    def test_claude_requires_the_exact_id_in_model_usage(self):
        for actual, subtype in (("claude-opus-5-5", "success"), (OPUS["id"], "error_max_turns"),
                                (OPUS["id"], "success")):
            result = json.dumps({"result": "OK", "is_error": False, "subtype": subtype, "modelUsage": {actual: {}}})
            self.run.return_value = Mock(returncode=0, stdout=result)
            updates.request(self.client, "C1", "Claude Opus 5.6")
            if actual != OPUS["id"] or subtype != "success":
                self.client.chat_postMessage.assert_not_called()
        argv = self.run.call_args.args[0]
        self.discover.assert_called_with(provider="claude")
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
        partial = CODEX_REPLY.replace('"text":', '"phase":"commentary","text":')
        for code, output in ((1, CODEX_REPLY), (0, partial)):
            self.run.return_value = Mock(returncode=code, stdout=output)
            self.press()
            self.assertEqual(self.default(), "sol")
            self.client.chat_update.assert_not_called()
        self.run.return_value = Mock(returncode=0, stdout=CODEX_REPLY)
        self.press()
        self.assertEqual(self.default(), SOL["id"])

    def test_unconfirmed_or_misdelivered_cards_are_never_accepted(self):
        with patch.dict(self.admin, is_ext_shared=True):
            updates.request(self.client, "C1", "sol")
        self.client.chat_postMessage.assert_not_called()
        self.client.chat_postMessage.side_effect = [{"ok": False, "ts": "200.1"}, {"ts": "200.2", "channel": "C1"}]
        for index in (1, 2):
            updates.request(self.client, "C1", "sol")
            self.press(number=index)
            self.assertEqual(self.default(), "sol")
        self.client.chat_update.assert_not_called()
