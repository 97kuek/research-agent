"""研究スレッドのセッションを、安全に引き継げる区切りで更新する。"""

import json
from unittest import mock

from support import KEY, SESSION, AssistantTestCase

from research_agent.domain.sessions import renewal_due
from research_agent.infrastructure.storage import approvals, experiments, profiles, research, sessions, threadstate

WEEK_LATER = "604900.1"


class SessionTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        self.profile = profiles.load("research", {"work_dir": str(self.folder / "work")})
        self.profile.work_dir.mkdir()
        (self.profile.work_dir / "RESEARCH.md").write_text("現在の方針")
        self.enterContext(mock.patch.object(research, "RUNTIME_DIR", self.folder))
        self.client.conversations_replies.return_value = [{"messages": [
            {"ts": "100.1", "bot_id": "B", "text": "前回の結果"},
            {"ts": "100.2", "user": "U2", "text": "別の人の投稿"},
            {"ts": WEEK_LATER, "bot_id": "B", "text": "現在の投稿"},
        ]}]
        threadstate.update(KEY, brief={"title": "試験", "url": "url"})
        self.seed()

    def seed(self):
        sessions.SESSIONS_FILE.write_text(json.dumps({KEY: {"backend": "claude", "claude": "old", "seen": {"claude": "100.1"}}}))

    def test_week_old_legacy_session_hands_off_only_previous_messages_and_notes(self):
        self.assertFalse(renewal_due(sessions.load()[KEY], "claude", "604900.0999"))
        self.request(ts=WEEK_LATER)
        run = self.runs()[0]
        self.assertIsNone(run["session"])
        for text in ("前回の結果", "現在の方針", "元の依頼"):
            self.assertIn(text, run["prompt"])
        for text in ("別の人の投稿", "現在の投稿"):
            self.assertNotIn(text, run["prompt"])
        self.assertEqual(sessions.get(KEY), SESSION)
        self.assertEqual(sessions.load()[KEY]["replies"], {"claude": 1})

    def test_reply_limit_is_per_session_and_backend(self):
        sessions.save(KEY, "other", "sol")
        for i in range(1, 21):
            sessions.mark_seen(KEY, "opus", str(101 + i))
            self.assertEqual(renewal_due(sessions.load()[KEY], "claude", "200"), i == 20)
        self.assertFalse(renewal_due(sessions.load()[KEY], "codex", "200"))
        self.request()
        self.assertIsNone(self.runs()[0]["session"])
        self.assertEqual(sessions.get(KEY, "sol"), "other")
        self.assertEqual(sessions.load()[KEY]["replies"]["claude"], 1)

    def check_continuation(self, **options):
        self.seed()
        self.request(ts=WEEK_LATER, **options)
        self.assertEqual(self.runs()[-1]["session"], "old")

    def test_preserves_active_work_and_recovery(self):
        self.check_continuation(resumed=True)
        self.check_continuation(approval="approved")
        with mock.patch.object(approvals, "pending", return_value=[{"id": "1"}]):
            self.check_continuation()
        experiments.STATE_FILE.write_text(json.dumps({KEY + ":101": {"notified": False}}))
        self.check_continuation()
        experiments.STATE_FILE.write_text("{}")
        threadstate.update(KEY, plan={"tasks": {"1": {"status": "in_progress", "subject": "調査"}}})
        self.check_continuation()

    def test_preserves_session_without_notes_or_history(self):
        with mock.patch.object(research.Notes, "request_context", return_value={}):
            self.check_continuation()
        self.client.conversations_replies.side_effect = RuntimeError()
        self.check_continuation()
