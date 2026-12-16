"""依頼の本文や任意のツール名を保存せず、実行と配送の成否を追えることを確かめる。"""

import json
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest import mock

from support import AssistantTestCase
from test_research_history import hit

from research_agent.application.dashboard import compare
from research_agent.application.health import assess
from research_agent.application.ports import ModelResult, SessionNotFound
from research_agent.application.usage import Tokens
from research_agent.infrastructure.cli import codex, runner
from research_agent.infrastructure.cli.activity import ClaudeProgress
from research_agent.infrastructure.settings.models import catalog
from research_agent.infrastructure.slack import channels, conversation, replies, retry
from research_agent.infrastructure.storage import approvals, traces


class TraceTest(AssistantTestCase):
    def records(self):
        return self._read("traces.jsonl")

    def test_followups_use_one_existing_call_and_hide_tags(self):
        event = {"channel": "C1", "thread_ts": "100.1", "user": "U1"}
        for i, (model, category) in enumerate([("opus", "correction"), ("sol", "answer"), ("opus", "other"), ("sol", None)]):
            ts = f"20{i}.1"
            text = "返答" + (f"\n[[interaction:{category}]]" if category else "")
            post = {**event, "ts": ts, "reaction_ts": ts, "thread_reply": True}
            with mock.patch.object(runner, "_execute", return_value=ModelResult(text)) as execute:
                self.dispatch.run_turn(self.client, post, "private-request", model)
                execute.assert_called_once()
                self.assertIn("[[interaction:correction]]", execute.call_args.args[4].prompt)
        self.assertEqual(self.posts(), ["返答"] * 4)
        self.assertEqual([r["interaction"] for r in self.records()], ["correction", "answer", "other", "unclassified"])
        self.assertNotIn("private-request", json.dumps(self.records()))

    def test_initial_post_approvals_and_automatic_turns_are_distinct(self):
        event = {"channel": "C1", "ts": "100.1", "user": "U1", "reaction_ts": "100.1"}
        with mock.patch.object(runner, "run", return_value=ModelResult("返答\n[[interaction:correction]]")):
            self.dispatch.run_turn(self.client, event, "最初", "opus")
            self.request(ts="201.1", approval="approved")
            self.request(ts="202.1", approval="rejected")
            self.request(ts="203.1", resumed=True)
            self.request(ts="204.1")
        self.assertEqual([r["interaction"] for r in self.records()], ["initial", "approved", "rejected", None, None])
        self.assertEqual(self.posts(), ["返答"] * 5)

    def test_trace_has_usage_and_search_counts_without_content(self):
        self.profile = replace(self.profile, research_history=True, prompt="private-instructions")
        event = {"channel": "C1", "ts": "300.1", "user": "U1", "action_token": "private-token", "reaction_ts": "300.1"}
        self.client.api_call.return_value = {"results": {"messages": [hit("201.1", "private-history"), hit("202.1", "private-other", channel="C2")]}}

        def generate(on_event):
            progress = ClaudeProgress()
            on_event(progress.translate({"type": "system", "subtype": "init", "model": "claude-opus-5-5", "session_id": "private-session"}))
            calls = [{"type": "tool_use", "id": str(i), "name": name, "input": {"command": "private-command"}}
                     for i, name in enumerate(("Bash", "mcp__private-server__private-tool", "private-tool", "mcp__claude_ai_Slack__slack_read_thread"))]
            for _ in range(2):
                on_event(progress.translate({"type": "assistant", "message": {"content": calls}}))
            on_event({"type": "usage", "tokens": Tokens(31, 4, 12)})
            approvals.request("C1:300.1", "private-command", "private-reason")

        self.during_claude = generate
        with (mock.patch.object(channels, "ALLOWED_USER_IDS", {"U1"}),
              mock.patch("support.REPLY", "[[tool]]history private-query"),
              mock.patch.object(runner, "_read_only", return_value="回答")):
            self.dispatch.run_turn(self.client, event, "private-prompt", "opus")
        [record] = self.records()
        self.assertNotIn("private", json.dumps(record))
        self.assertNotIn("C1", json.dumps(record))
        self.assertEqual(stat.S_IMODE(traces.TRACE_FILE.stat().st_mode), 0o600)
        self.assertEqual(record["outcome"], "success")
        self.assertEqual(record["pending_approvals"], 1)
        self.assertEqual(record["history"], {"status": "success", "hits": 2, "kept": 1})
        self.assertEqual(sum(record["stages_ms"].values()), record["duration_ms"])
        run, extra = record["runs"]
        self.assertEqual(extra["role"], "tool")
        self.assertEqual((run["model"], run["model_source"]), ("claude-opus-5-5", "cli"))
        self.assertEqual(run["tokens"], {"input": 31, "output": 4, "cache": 12})
        self.assertEqual(run["tools"], {"Bash": 1, "mcp": 1, "other": 1, "slack_read_thread": 1})
        self.assertEqual(run["tool_calls"], 4)

    def test_background_usage_does_not_count_as_reply_or_clear_delivery_failure(self):
        from datetime import date, timedelta

        with runner.measure(catalog.current()["opus"], "reviewer") as usage:
            usage.observe({"type": "usage", "tokens": Tokens(11, 7, 3)})
        records = self.records()
        week, _ = compare(date.today() + timedelta(days=1), records)
        self.assertEqual(week.tokens.total(), 21)
        self.assertEqual(week.models.total(), 1)
        self.assertFalse(week.days or week.outcomes or week.durations)
        failure = {"finished_at": records[0]["finished_at"], "failure_stage": "delivery"}
        self.assertIn("Slack返信", assess([failure, *records], [], 0)[1])

    def test_versions_are_independent_of_user_text_and_thread(self):
        self.request("最初")
        self.dispatch.run_turn(self.client, {"channel": "C2", "ts": "201.1"}, "別の依頼", "opus")
        self.profile = replace(self.profile, builtin_tools=("Read",))
        self.request(ts="202.1")
        self.profile = replace(self.profile, prompt="新しい指示")
        self.request(ts="203.1")
        one, two, three, four = self.records()
        self.assertNotEqual(one["request_id"], two["request_id"])
        for field in ("prompt_version", "toolset_version"):
            self.assertTrue(one[field])
            self.assertEqual(one[field], two[field])
        self.assertNotEqual(two["toolset_version"], three["toolset_version"])
        self.assertNotEqual(three["prompt_version"], four["prompt_version"])

    def test_codex_one_call_per_item_and_unknown_tokens(self):
        def execute(prompt, session, model, profile, on_event, env):
            events = codex._Events(model, session, on_event)
            for kind in ("item.started", "item.updated", "item.completed"):
                events.read({"type": kind, "item": {"id": "abc", "type": "command_execution", "command": "private"}})
            events.read({"type": "item.completed", "item": {"id": "def", "type": "web_search"}})
            return ModelResult("private-reply")

        with mock.patch.object(runner, "run_codex", execute):
            self.request(model="sol")
        [record] = self.records()
        [run] = record["runs"]
        self.assertIsNone(run["tokens"])
        self.assertEqual(run["model_source"], "configured")
        self.assertEqual(run["tools"], {"Bash": 1, "WebSearch": 1})
        self.assertNotIn("private", json.dumps(record))

    def test_separate_retries_and_reporter(self):
        def report(job_dir, result, model_id, on_event, key):
            self.assertIsNone(key)
            on_event({"type": "usage", "tokens": Tokens(0, 0, 0)})
            return result

        def retry_once(*args):
            retry.RateLimitRetry().prepare_for_next_attempt(state=mock.Mock(), request=mock.Mock(), response=mock.Mock(status_code=429, headers={"Retry-After": "0"}))
            raise SessionNotFound("private")

        with mock.patch.object(runner, "run", side_effect=[SessionNotFound("private"), ModelResult("ok")]), mock.patch.object(runner, "write_report", report):
            self.dispatch.run_turn(self.client, {"channel": "C1", "ts": "201.1", "report": True}, "報告", "opus")
        with mock.patch.object(runner, "run", side_effect=retry_once):
            self.request()
        self.request(ts="203.1")
        first, second, third = self.records()
        self.assertEqual(first["model_retries"], 1)
        self.assertEqual([run["role"] for run in first["runs"]], ["assistant", "assistant", "reporter"])
        self.assertEqual([run["failed"] for run in first["runs"]], [True, False, False])
        self.assertEqual(first["runs"][-1]["tokens"]["input"], 0)
        self.assertEqual(second["slack_retries"], 2)
        self.assertEqual(third["slack_retries"], 0)

    def test_failure_stage_and_trace_failure_do_not_change_reply(self):
        with mock.patch.object(runner, "run", side_effect=RuntimeError("private-model")):
            self.request()
        with mock.patch.object(replies, "reply", side_effect=RuntimeError("private-slack")):
            self.request(ts="201.1")
        with mock.patch.object(conversation.SlackConversation, "collect", side_effect=RuntimeError("private-file")), self.assertRaises(RuntimeError):
            self.request(ts="202.1")
        with mock.patch.object(traces, "append", side_effect=OSError("full")):
            self.request(ts="203.1")
        self.assertEqual(self.posts()[-1], "返答")
        records = self.records()
        self.assertEqual([r["failure_stage"] for r in records], ["model", "delivery", "prepare"])
        self.assertTrue(all(r["outcome"] == "failed" for r in records))
        self.assertNotIn("private", json.dumps(records))

    def test_concurrent_writers_leave_complete_lines(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(traces.append, [{"n": i} for i in range(100)]))
        self.assertEqual(sorted(r["n"] for r in self.records()), list(range(100)))
