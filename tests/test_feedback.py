import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from research_agent.domain.schedule import Delivery
from research_agent.infrastructure.entrypoints import feedback, operations
from research_agent.infrastructure.storage.jobs import Jobs


class FeedbackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Jobs(Path(tmp.name) / "jobs.sqlite3")
        self.store.initialize()
        self.client = Mock()
        self.client.chat_postMessage.return_value = {"ts": "43.1"}
        self.request = Mock(user="U1", channel="C1", thread_ts="42.1")
        self.now = datetime(2026, 12, 16, 9)
        self.release = {"tag_name": "v0.10.0", "prerelease": False, "draft": False}
        for target, name, value in ((operations, "destinations", {"C1"}), (operations, "can_deliver", True),
                                    (feedback, "_get", self.release), (feedback, "version", "0.9.3")):
            mock = patch.object(target, name, return_value=value)
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)

    def test_private_draft_never_posts_to_github(self):
        for kind in ("feature", "bug"):
            data = {"kind": kind, "title": "表示 & 時刻", "body": "条件\n期待した結果"}
            result = feedback.draft(self.client, self.request, json.dumps(data))
            self.assertFalse(result.failed)
            kwargs = self.client.chat_postEphemeral.call_args.kwargs
            self.assertEqual((kwargs["user"], kwargs["channel"], kwargs["thread_ts"]), ("U1", "C1", "42.1"))
            url = urlsplit(kwargs["blocks"][1]["elements"][0]["url"])
            self.assertEqual(url.netloc, "github.com")
            params = parse_qs(url.query)
            self.assertEqual(params["template"], [kind + ".md"])
            self.assertEqual(params["title"], [data["title"]])
            self.assertTrue(params["body"][0].endswith(data["body"]))
            self.assertIn(params["body"][0], kwargs["blocks"][0]["text"]["text"])
        self.client.chat_postMessage.assert_not_called()
        self._get.assert_not_called()

    def test_private_reporting_and_invalid_data_never_create_public_links(self):
        self.assertIn("/security/advisories/new", feedback.draft(self.client, self.request, "security").text)
        for body in ("<@U1>", "https://example.org", "あ"*300, "xoxb-test", 1):
            self.assertTrue(feedback.draft(self.client, self.request, json.dumps({"title": "a", "kind": "bug", "body": body})).failed)
        self.client.chat_postEphemeral.assert_not_called()

    def test_only_newer_release_once_per_channel_across_restart(self):
        self.assertEqual(feedback.check(self.client, self.store, self.now), Delivery.DELIVERED)
        self.store.initialize()
        self.assertEqual(feedback.check(self.client, self.store, self.now), Delivery.SILENT)
        self.destinations.return_value = {"C1", "C2"}
        self.assertEqual(feedback.check(self.client, self.store, self.now), Delivery.DELIVERED)
        self.assertEqual([c.kwargs["channel"] for c in self.client.chat_postMessage.call_args_list], ["C1", "C2"])
        self.assertIn("v0.9.3", self.client.chat_postMessage.call_args.kwargs["text"])

    def test_disabled_old_and_prerelease(self):
        self.destinations.return_value = set()
        self.assertEqual(feedback.check(self.client, self.store, self.now), Delivery.NO_TARGET)
        self._get.assert_not_called()
        self.destinations.return_value = {"C1"}
        for values in ({"draft": True}, {"prerelease": True}, {"tag_name": "v0.9.3"}, {"tag_name": "v0.9.2"}):
            self._get.return_value = self.release | values
            self.assertEqual(feedback.check(self.client, self.store, self.now), Delivery.SILENT)
        self._get.return_value = self.release
        self.can_deliver.return_value = False
        feedback.check(self.client, self.store, self.now)
        self.client.chat_postMessage.assert_not_called()

    def test_ambiguous_delivery_never_repeated(self):
        self.client.chat_postMessage.side_effect = TimeoutError
        self.assertEqual(feedback.check(self.client, self.store, self.now), Delivery.UNKNOWN)
        self.assertEqual(feedback.check(self.client, self.store, self.now), Delivery.SILENT)
        self.client.chat_postMessage.assert_called_once()

    def issue(self, command, question="#12", enabled=True):
        return feedback.issue(self.store, self.request, command, question, enabled)

    def test_issue_closure_and_publication_do_not_imply_installation(self):
        item = {"number": 12, "state": "closed", "body": "do not show"}
        self._get.side_effect = [item, [self.release | {"body": "See #12"}]]
        result = self.issue("status 12", feedback.HOME + "/issues/12")
        self.assertIn("クローズ", result.text)
        self.assertIn("未確認", result.text)
        self.assertNotIn(item["body"], result.text)
        self._get.side_effect = [item, [self.release | {"body": "Fixes #12"}]]
        self.assertNotIn("導入済み", self.issue("status 12").text)
        self.version.return_value = "0.11.0"
        self._get.side_effect = [item, [self.release | {"body": "Fixes #12"}]]
        self.assertIn("導入済み", self.issue("watch 12").text)
        self.assertFalse(self.store.watches())

    def test_issue_number_scope_rejects_inferred_ids_and_pull_requests(self):
        for question in ("前の案件", "#123", "#12 #13", "other/repo#12", "https://github.com/other/repo/issues/12"):
            self.assertTrue(self.issue("watch 12", question).failed)
        self._get.assert_not_called()
        self._get.return_value = {"pull_request": {}, "number": 12}
        self.assertTrue(self.issue("watch 12").failed)
        self.assertFalse(self.store.watches())

    def test_watch_is_optional_and_cancelled_by_owner_without_github(self):
        self._get.side_effect = lambda path: {"number": 12, "state": "open"} if path == "issues/12" else []
        self.assertTrue(self.issue("watch 12", enabled=False).failed)
        for _ in range(2):
            self.issue("watch 12")
        self.assertEqual(self.store.watches(), [(12, "C1", "42.1", "U1")])
        self._get.side_effect = TimeoutError
        self.request.user = "U2"
        self.issue("unwatch 12")
        self.assertTrue(self.store.watches())
        self.request.user = "U1"
        self.issue("unwatch 12", enabled=False)
        self.assertFalse(self.store.watches())

    def test_installed_notification_once_in_original_thread_without_operations(self):
        self.destinations.return_value = set()
        self.store.watch(12, "C1", "42.1", "U1")
        self.store.initialize()
        self._get.return_value = [self.release | {"body": "Fixes #12\r\nFixes #13"}]
        self.client.conversations_members.return_value = {"members": ["U1"]}
        with (patch.object(feedback.channels, "ALLOWED_USER_IDS", {"U1"}), patch.object(feedback.channels, "current_entry", return_value={"profile": "research"})):
            self.assertEqual(feedback.check(self.client, self.store, self.now), Delivery.SILENT)
            self.version.return_value = "0.11.0"
            self.assertEqual(feedback.check(self.client, self.store, self.now), Delivery.DELIVERED)
            self.assertEqual(feedback.check(self.client, self.store, self.now), Delivery.NO_TARGET)
        call = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual((call["channel"], call["thread_ts"]), ("C1", "42.1"))
        self.assertIn("<@U1>", call["text"])
        self.client.chat_postMessage.assert_called_once()

    def test_revocation_and_lost_reply(self):
        self.destinations.return_value = set()
        self.store.watch(12, "C1", "42.1", "U1")
        self.version.return_value = "0.11.0"
        self._get.return_value = [self.release | {"body": "Fixes #12"}]
        with (patch.object(feedback.channels, "ALLOWED_USER_IDS", set()) as allowed,
              patch.object(feedback.channels, "current_entry", return_value={"profile": "research"})):
            self.client.conversations_members.return_value = {"members": ["U1"]}
            feedback.check(self.client, self.store, self.now)
            allowed.add("U1")
            self.client.conversations_members.return_value = {"members": []}
            feedback.check(self.client, self.store, self.now)
            self.client.chat_postMessage.assert_not_called()
            self.client.conversations_members.return_value = {"members": ["U1"]}
            self.client.chat_postMessage.side_effect = TimeoutError
            self.assertEqual(feedback.check(self.client, self.store, self.now), Delivery.UNKNOWN)
            self.assertEqual(feedback.check(self.client, self.store, self.now), Delivery.NO_TARGET)
            self.client.chat_postMessage.assert_called_once()
