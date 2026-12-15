"""止まっていたあいだに届いた依頼を、起動したときに 1 回だけ拾い直す。"""

import threading
import unittest
from unittest import mock

from support import AssistantTestCase

from research_agent.infrastructure.slack import catchup
from research_agent.infrastructure.storage import experiments

NOW = 1_000_000.0
DAY = 86400


def message(ago, user="U1", text="<@BOT> 依頼", **fields):
    return {"ts": f"{NOW - ago:.6f}", "user": user, "text": text, **fields}


class MissedTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(catchup, "ALLOWED_USER_IDS", {"U1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = mock.Mock()
        self.client.users_conversations.return_value = {"channels": [{"id": "C1"}]}
        self.replies = {}
        self.client.conversations_replies.side_effect = lambda channel, ts, **_: {"messages": self.replies[ts]}

    def missed(self, *messages):
        self.client.conversations_history.return_value = {"messages": list(messages)}
        return [(kind, event["ts"], event.get("thread_ts")) for kind, event in catchup.missed(self.client, "BOT", NOW)]

    def test_only_unanswered_recent_requests_from_allowed_users(self):
        old_parent = message(3 * DAY, text="親", latest_reply=f"{NOW - 50:.6f}")
        thread = old_parent["ts"]
        self.replies[thread] = [
            old_parent,
            message(60, text="返事のあるメモ", thread_ts=thread),
            {"ts": f"{NOW - 55:.6f}", "bot_id": "B1", "user": "BOT", "text": "返答", "thread_ts": thread},
            message(50, thread_ts=thread),
        ]
        chat = message(500, text="雑談", latest_reply=f"{NOW - 40:.6f}")
        self.replies[chat["ts"]] = [chat, message(40, text="続き", thread_ts=chat["ts"])]
        found = self.missed(
            message(100),                                                     # 未処理のメンション
            message(200, reactions=[{"name": "eyes", "users": ["BOT"]}]),     # assistant が受け付けた
            message(250, reply_users=["BOT"]),                                # assistant が返信した
            message(2 * DAY),                                                 # 24 時間より前
            message(300, user="U2"),                                          # 許可していない人
            message(400, text="メンションなし"),                                 # チャンネルへの投稿
            old_parent, chat,
        )
        self.assertEqual(found, [
            ("mention", f"{NOW - 100:.6f}", None),
            ("mention", f"{NOW - 50:.6f}", thread),
            ("reply", f"{NOW - 40:.6f}", chat["ts"]),
        ])

    def test_replies_across_pages_ignore_another_apps_messages(self):
        parent = message(100, text="親", latest_reply=str(NOW - 1))
        thread = parent["ts"]
        self.client.conversations_replies.side_effect = [
            {"messages": [message(50, thread_ts=thread)], "response_metadata": {"next_cursor": "next"}},
            {"messages": [message(40, user="BOT", bot_id="B1"), message(30, thread_ts=thread),
                          message(20, user="OTHER", bot_id="B2"), message(10, thread_ts=thread)]},
        ]
        self.assertEqual(self.missed(parent), [("mention", message(ago)["ts"], thread) for ago in (30, 10)])
        self.assertEqual(self.client.conversations_replies.call_args.kwargs["cursor"], "next")

    def test_a_channel_that_cannot_be_read_is_skipped(self):
        self.client.users_conversations.return_value = {"channels": [{"id": "C1"}, {"id": "C2"}]}
        self.client.conversations_history.side_effect = [RuntimeError("not_in_channel"), {"messages": [message(100)]}]
        with self.assertLogs("research_agent.infrastructure.slack.catchup", "WARNING"):
            found = catchup.missed(self.client, "BOT", NOW)
        self.assertEqual([event["channel"] for _, event in found], ["C2"])


class CatchUpTest(AssistantTestCase):
    def setUp(self):
        super().setUp()
        for attr, value in (("ALLOWED_USER_IDS", {"U1"}), ("seen_events", self.assistant.RecentEvents(ttl=86400))):
            patcher = mock.patch.object(self.assistant, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_repeated_restart_does_not_replay_an_experiment_or_its_approval(self):
        folder = self.folder / "experiment"
        folder.mkdir()
        (folder / "watch.json").write_text('{"name":"実験 A"}')
        (folder / "started.json").write_text('{"started":1234}')
        experiments.recover({"C1:100.1": {"201.1": {"experiment_ts": "200.1", "job_dir": str(folder), "user": "U1"}}})
        events = [("mention", {"channel": "C1", "thread_ts": "100.1", "ts": ts, "user": "U1", "text": "<@BOT> 実行"}) for ts in ("200.1", "201.1")]
        with mock.patch.object(catchup, "missed", return_value=events), mock.patch.object(threading, "Thread") as worker:
            self.assistant.catch_up(self.client)
            worker.assert_not_called()
        for _, event in events:
            self.assertFalse(self.assistant.accept(event))

    def test_a_missed_mention_runs_once_through_the_usual_path(self):
        missed = {"channel": "C1", "ts": "300.1", "user": "U1", "text": "<@BOT> 止まっていたあいだの依頼"}
        self.client.auth_test.return_value = {"user_id": "BOT"}
        with mock.patch.object(catchup, "missed", return_value=[("mention", missed)]):
            self.assistant.catch_up(self.client)
        for thread in threading.enumerate():
            if thread.name.startswith("catch-up-"):
                thread.join(5)
        # あとから同じイベントが届いても、二度は動かない
        self.assistant.on_mention(missed, self.client)
        [run] = self.runs()
        self.assertTrue(run["prompt"].startswith("止まっていたあいだの依頼"))


if __name__ == "__main__":
    unittest.main()
