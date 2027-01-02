"""CLI セッションとスレッドの保存を、一時ファイルだけで確認する。"""

import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from bot_case import sessions, threadstate
from src import controls, state_file, thread_store


class StateTests(unittest.TestCase):
    key = "C1:100.1"

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "runtime"
        self.legacy = root / "threads.json"
        self.backup = root / "threads.json.bak"
        self.enterContext(patch.object(threadstate, "THREADS_FILE", root / "threads.sqlite3"))
        self.sessions = root / "sessions.json"

    def test_import_keeps_the_whole_record_and_only_one_worker_resumes_it(self):
        turn = {"100.2": {"user": "U1", "prompt": "続き", "model": "opus"}}
        run = {"id": "r1", "phase": "running"}
        state = {
            self.key: {"turns": {**turn, "100.3": {}, "100.4": {}},
                       "deliveries": {"100.4": {"status": "sent", "reply_id": "old"}},
                       "experiment": run, "replies": {"100.3": {"retry_at": 42}},
                       "approval_messages": [{"ts": "100.4", "ids": ["a"]}],
                       "context": {"exchanges": [{"text": "比較", "user": "U1"}]},
                       "future": [False, None, {"値": [0, "0", "改行\nあり"]}]},
            "C10:100.1": {"model": "sol"},
            "_onboarding": {"admin": "C1"},
            "_channel_models": {"channels": {"C1": {"id": "astra", "effort": "high"}}},
            "_research_review:C1": {"pending": {"owner": "U1"}},
        }
        state_file.write(self.legacy, state)
        original = self.legacy.read_bytes()
        with ThreadPoolExecutor(max_workers=2) as pool:
            resumed = [pool.submit(threadstate.take_unfinished_turns) for _ in range(2)]
            self.assertCountEqual([f.result() for f in resumed], [{self.key: turn}, {}])
        del state[self.key]["turns"]
        state[self.key]["deliveries"]["100.2"] = {"status": "interrupted", "reply_id": None}
        self.assertEqual({k: threadstate.get(k) for k in state}, state)
        self.assertEqual(threadstate.channel_threads("C1"), {self.key: state[self.key]})
        self.assertEqual(threadstate.channel_threads("C1", "setup_cards"), {})
        self.assertEqual(threadstate.channel_threads("C1", "approval_messages", "schedule_cards"),
                         {self.key: {"approval_messages": state[self.key]["approval_messages"]}})
        self.assertEqual(threadstate.review_targets(), {"C1": state["_research_review:C1"]})
        self.assertEqual(threadstate.experiment_threads()[self.key]["experiment"], run)
        self.assertEqual(threadstate.due_replies(42), [(self.key, "100.3")])
        self.assertFalse(self.legacy.exists())
        self.assertEqual(self.backup.read_bytes(), original)
        self.assertEqual(threadstate.take_unfinished_turns(), {})
        # DB を失っても、移行時点に残っていた実行中の依頼は再開しない。
        threadstate.THREADS_FILE.unlink()
        with self.assertRaises((ValueError, sqlite3.Error, OSError)):
            threadstate.take_unfinished_turns()
        self.assertEqual(self.backup.read_bytes(), original)

    def test_invalid_legacy_file_can_be_repaired_and_imported_without_partial_updates(self):
        self.legacy.parent.mkdir()
        for data in ('{"C1:100.1":', '{"C1:100.1":{"old":true},"C2:1":null}', '{"C1:1":{},"C1:1":{}}'):
            with self.subTest(data=data):
                self.legacy.write_text(data)
                with self.assertRaises((ValueError, sqlite3.Error, OSError)):
                    threadstate.update(self.key, model="astra")
                self.assertEqual(self.legacy.read_text(), data)
        state_file.write(self.legacy, {self.key: {"model": "opus"}})
        self.assertEqual(threadstate.get(self.key), {"model": "opus"})
        # DB の確定後、元ファイルの退避前に停止した場合は、内容が一致するときだけ続行できる。
        self.backup.rename(self.legacy)
        thread_store.initialize(threadstate.THREADS_FILE)
        threadstate.update(self.key, model="astra")
        self.backup.rename(self.legacy)
        with self.assertRaises(ValueError):
            thread_store.initialize(threadstate.THREADS_FILE)
        self.legacy.rename(self.backup)
        self.assertEqual(threadstate.get(self.key), {"model": "astra"})

    def test_reply_after_review_is_not_merged_into_the_earlier_request(self):
        turn = dict(user="U1", model="opus", effort="medium", scope=[], target="lab", automatic=True,
                    deferred_history=True, prompt="依頼", files=[], followups=[])
        turns = {"100.1": turn, "100.2": dict(turn, prompt="補足"), "100.4": dict(turn, prompt="そうして")}
        threadstate.update(self.key, turns=turns, review_question=dict(ts="100.3", scope="lab", question="続けますか？"))
        batch = threadstate.take_followups(self.key, "100.1", "reply")
        self.assertEqual([ts for ts, _ in batch], ["100.2"])
        self.assertEqual(threadstate.get(self.key)["turns"]["100.4"]["prompt"], "そうして")

    def test_failed_write_rolls_back_and_releases_the_thread(self):
        threadstate.update(self.key, model="astra")
        with self.assertRaises(TypeError):
            threadstate.update(self.key, model=object())
        self.assertEqual(threadstate.get(self.key), {"model": "astra"})
        threadstate.update(self.key, model="opus")
        self.assertEqual(threadstate.get(self.key), {"model": "opus"})
        self.assertFalse(self.legacy.exists())

    def test_poll_rechecks_deadlines_and_separates_active_from_completed_runs(self):
        retry = {"phase": "sent", "result_card": {"retry_at": 20}}
        threadstate.update(self.key, experiment=retry, replies={"101.1": {"retry_at": 20}})
        threadstate.update("C2:200.1", experiment={"phase": "unconfirmed"}, replies={"201.1": None})
        self.assertFalse(threadstate.due_replies(19))
        active = threadstate.experiment_threads()
        self.assertEqual(list(active), [self.key])
        active[self.key]["experiment"]["result_card"].clear()
        self.assertEqual(threadstate.due_replies(20), [(self.key, "101.1")])
        self.assertEqual(threadstate.experiment_threads()[self.key]["experiment"], retry)
        sent = {"phase": "sent"}
        threadstate.update(self.key, experiment=sent, replies={})
        threadstate.update("C2:200.1", replies={})
        self.assertFalse(threadstate.experiment_threads())
        self.assertFalse(threadstate.due_replies(21))
        self.assertEqual(threadstate.experiments(), {self.key: sent, "C2:200.1": {"phase": "unconfirmed"}})

    def test_only_actionable_cards_remain_in_the_poll_index_after_upgrade(self):
        stale = {"U1": {"ts": "1"}, "U2": {"ts": "2", "values": {"at": 1}, "result": "取消"}}
        active = {"U3": {"ts": "3", "values": {"at": 2}, "token": "active"}}
        source = {self.key: {"experiment_cards": stale}, "C1:2": {"experiment_cards": stale | active}}
        state_file.write(self.legacy, source)
        thread_store.initialize(threadstate.THREADS_FILE)
        # 旧版の取り込み直後、原本を退避する直前に中断した状態。
        self.backup.rename(self.legacy)
        with thread_store.connect(threadstate.THREADS_FILE, write=True) as db:
            db.execute("UPDATE threads SET pending=1")
        thread_store.initialize(threadstate.THREADS_FILE)
        self.assertTrue(self.backup.exists())
        self.assertEqual(threadstate.get(self.key), source[self.key])
        with thread_store.connect(threadstate.THREADS_FILE) as db:
            self.assertEqual(list(thread_store.pending(db)), ["C1:2"])
        self.assertEqual(threadstate.experiment_threads()["C1:2"]["experiment_cards"], active)
        threadstate.update("C1:2", experiment_cards=stale)
        self.assertFalse(threadstate.experiment_threads())

    def test_unregistered_research_uses_latest_allowed_owner_and_gpu_check_ignores_finished_history(self):
        threadstate.update("_research_review:C1", owner="U1", scope="first")
        with thread_store.connect(threadstate.THREADS_FILE, write=True) as db:
            for channel in ("C1", "C10"):
                for i in range(100):
                    run = dict(uuid="GPU-a", phase="sent", channel=channel, started=i, scope=str(i),
                               owner="U2" if i < 99 else "removed")
                    thread_store.put(db, f"{channel}:{i}", {"experiment": run})
        self.assertEqual(threadstate.review_targets(include_experiments_for={"U1", "U2"}), {
            "C1": {"owner": "U1", "scope": "first"}, "C10": {"owner": "U2", "scope": "98"}})
        self.assertFalse(thread_store.gpu_reserved(threadstate.THREADS_FILE, "GPU-a"))
        threadstate.update("C2:1", experiment={"uuid": "GPU-b", "phase": "running"})
        self.assertTrue(thread_store.gpu_reserved(threadstate.THREADS_FILE, "GPU-b"))
        self.assertFalse(thread_store.gpu_reserved(threadstate.THREADS_FILE, "GPU-a"))

    def test_damaged_records_are_never_overwritten(self):
        state_file.write(self.legacy, {self.key: {"model": "opus"}})
        for data in ('{', '{"a":{},"a":{}}', '{"a":{"claude":[]}}'):
            self.sessions.write_text(data)
            with self.assertRaises(ValueError):
                sessions.register(self.key)
            self.assertEqual(self.sessions.read_text(), data)
            self.assertTrue(self.legacy.exists())
        self.sessions.write_text("{}")
        sessions.register(self.key)
        threadstate.THREADS_FILE.write_text("{")
        with self.assertRaises((sqlite3.Error, OSError, ValueError)):
            threadstate.update("C1:100.2")
        self.assertEqual(threadstate.THREADS_FILE.read_text(), "{")

    def test_sessions_join_v1_threads_without_changing_registration_or_scope(self):
        # スレッドを SQLite に移行済みの環境。既存のモデル設定も保持する。
        threadstate.update(self.key, model="sol")
        threadstate.update("C1:8", model="opus")
        with sqlite3.connect(threadstate.THREADS_FILE) as db:
            db.execute("DROP TABLE sessions")
            db.execute("PRAGMA user_version=1")
        db.close()
        records = {self.key: {"codex": {"id": "c", "scope": ["lab"]},
                              "claude": {"id": "a", "scope": ["private"]}},
                   "C1:2": None, "C1:3": {}}
        state_file.write(self.sessions, records)
        original = self.sessions.read_bytes()
        with patch.object(Path, "rename", side_effect=OSError("中断")), self.assertRaises(OSError):
            thread_store.initialize(threadstate.THREADS_FILE)
        self.assertEqual(self.sessions.read_bytes(), original)
        thread_store.initialize(threadstate.THREADS_FILE)
        self.assertEqual(self.sessions.with_suffix(".json.bak").read_bytes(), original)
        self.assertEqual(threadstate.get(self.key), {"model": "sol"})
        self.assertTrue(all(sessions.is_registered(key) for key in records))
        self.assertFalse(sessions.is_registered("C1:8"))
        self.assertEqual(sessions.get(self.key), records[self.key])
        for provider, expected in (("codex", "c"), ("claude", None)):
            session, _ = sessions.for_turn(self.key, provider, ["lab"], "U1", "lab", review=None, prior_review=False)
            self.assertEqual(session, expected)
        sessions.detach(self.key, "codex")
        thread_store.initialize(threadstate.THREADS_FILE)
        self.assertEqual(sessions.get(self.key), {"claude": records[self.key]["claude"]})
        self.assertFalse(self.sessions.exists())

    def test_old_ids_and_cards_cannot_resume_work_or_override_current_records(self):
        old = {"id": "old", "card": "101.1", "owner": "U1", "scope": "lab", "channel": "C1",
               "at": 10, "title": "比較"}
        card = {"ts": "101.2", "token": "new", "values": {"owner": "U2", "scope": "lab"}}
        state_file.write(self.sessions, {self.key: "claude-id", "C1:2": "untouched"})
        threadstate.update(self.key, experiment_card=old, experiment_cards={"U2": card})
        self.assertEqual(sessions.registered_state(self.key), threadstate.get(self.key))
        for provider in ("claude", "codex"):
            session, _ = sessions.for_turn(self.key, provider, ["lab"], "U1", "lab", review=None, prior_review=False)
            self.assertIsNone(session)
        self.assertIsNone(controls.matching_card(self.key, "U1", "experiment", "101.1", "old"))
        self.assertEqual(controls._cards(self.key, "experiment"), {"U2": card})
        sessions.save(self.key, "new", "codex", ["lab"])
        self.assertEqual(sessions.get(self.key), {"codex": {"id": "new", "scope": ["lab"]}})
        self.assertEqual(sessions.registered_state("C1:2"), {})
        self.assertIsNone(sessions.registered_state("C1:3"))

    def test_delayed_or_replayed_watch_changes_do_not_overwrite_newer_instructions(self):
        self.assertTrue(threadstate.set_watch(self.key, "123.000001", enabled=False))
        self.assertFalse(threadstate.set_watch(self.key, "122.999999", enabled=True))
        self.assertFalse(threadstate.set_watch(self.key, "123.000001", enabled=True))
        self.assertFalse(threadstate.accepts_reply(threadstate.get(self.key), "124.1"))
        self.assertTrue(threadstate.set_watch(self.key, "124.2", enabled=True))
        self.assertFalse(threadstate.accepts_reply(threadstate.get(self.key), "124.1"))
        self.assertTrue(threadstate.accepts_reply(threadstate.get(self.key), "124.3"))

    def test_concurrent_turns_keep_both_sessions_and_exchanges(self):
        self.enterContext(threadstate.running())
        with self.assertRaises(RuntimeError), threadstate.running():
            self.fail("同じ Bot を二重起動できてしまいました")
        barrier = threading.Barrier(2, timeout=5)

        def record(provider):
            with threadstate.turn(self.key, provider, user="U1"):
                barrier.wait()
                sessions.save(self.key, provider + "-id", provider, ["lab"])
                threadstate.remember(self.key, "scope", "claude", "U1", provider, "回答", [provider])
                barrier.wait()
                self.assertEqual(set(threadstate.get(self.key)["turns"]), {"claude", "codex"})
                barrier.wait()

        providers = ["claude", "codex"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(record, providers))
        self.assertEqual(threadstate.get(self.key)["turns"], {})
        text, files = threadstate.handoff(self.key, "scope", "codex", {"U1"})
        self.assertCountEqual(files, providers)
        sessions.register(self.key)
        for provider in providers:
            self.assertIn(provider, text)
            session, _ = sessions.for_turn(self.key, provider, ["lab"], "U1", "target", review=None, prior_review=False)
            self.assertEqual(session, provider + "-id")
