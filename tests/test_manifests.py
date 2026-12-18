"""実験の記録を、実際のラッパーと両 CLI 共通のフックから検査する。"""

import hashlib
import json
import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from eval import benchmark, reproduction
from research_agent.application.experiments import Notifications
from research_agent.infrastructure.cli import guard
from research_agent.infrastructure.settings.contracts import EXPERIMENT_WRAPPER, ROOT_DIR
from research_agent.infrastructure.storage import approvals, experiments, manifests


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.work / "outbox/100.1/.experiments/C1/200.1"
        self.folder.mkdir(parents=True)
        self.key = "C1:100.1:200.1"
        self.enterContext(mock.patch.object(experiments, "STATE_FILE", self.work / "state.json"))
        self.enterContext(mock.patch.object(approvals, "LOG_FILE", self.work / "guard.log"))
        self.event = {"channel": "C1", "thread_ts": "100.1", "ts": "200.1", "folder": self.folder, "user": "U1"}

    def lookup(self):
        return manifests.lookup(self.work, "C1", self.key)

    def launch(self, *args):
        return subprocess.run(["/bin/sh", EXPERIMENT_WRAPPER, self.folder / "result.json", "--", *args],
                              cwd=self.work, capture_output=True, timeout=10).returncode

    def notify(self):
        experiments.watch(**self.event)
        Notifications().notify_ready(experiments, lambda *_: None, lambda *_: None, lambda *_: None)

    def query(self, command, thread="C1:300.1"):
        event = {"tool_name": "Bash", "tool_input": {"command": command}}
        response = guard.dispatch(event, thread, ROOT_DIR / ".agents/access/research.guard.toml", None, work=self.work)
        return shlex.split(response["hookSpecificOutput"]["updatedInput"]["command"])[-1]

    def test_actual_conditions_frozen_and_no_secrets(self):
        config = self.work / "settings.json"
        config.write_text('{"batch_size":32}')
        digest = hashlib.sha256(config.read_bytes()).hexdigest()
        (self.work / "train.sh").write_text('echo changed > settings.json\nexit 7\n')
        (self.folder / "watch.json").write_text(json.dumps({"name": "name", "conditions": {
            "seed": 42, "budget_usd": 0, "dataset_version": "v1", "model_version": "private",
            "token": "private", "rerun_of": "C2:100.1:199.1",
        }}))
        self.assertEqual(self.launch("sh", "train.sh", "--seed=0", "--batch-size", "32", "--config", "settings.json", "--key", "private"), 7)
        (self.folder / "watch.json").write_text('{"name":"new","conditions":{"seed":99}}')
        self.assertEqual(self.launch("true"), 75)
        self.notify()
        result = self.lookup()
        self.assertEqual(result["declared"], {"dataset_version": "v1", "seed": 42, "budget_usd": 0})
        self.assertEqual(result["observed"]["seed"], 0)
        self.assertEqual(result["conflicts"], ["seed"])
        self.assertEqual(result["observed"]["batch_size"], 32)
        self.assertEqual(result["observed"]["config_sha256"], digest)
        self.assertEqual(result["result"]["status"], "failed")
        self.assertEqual(result["result"]["exit_code"], 7)
        self.assertIn("model_version", result["missing"])
        self.assertNotIn("private", (self.folder / manifests.FILE).read_text())
        self.assertNotIn("train.sh", (self.folder / manifests.FILE).read_text())
        self.assertIn("agent-experiments " + self.key, (self.work / "EXPERIMENTS.md").read_text())
        self.assertEqual(json.loads(self.query("agent-experiments " + self.key))["runs"], [result])

    def test_recovery_and_changed_artifact(self):
        self.assertEqual(self.launch("true"), 0)
        metrics = self.folder / "metrics.json"
        metrics.write_text('{"score": 4}')
        unfinished = {"C1:100.1": {"200.1": {"job_dir": str(self.folder), "user": "U1"}}}
        experiments.recover(unfinished)
        self.assertTrue(unfinished["C1:100.1"]["200.1"]["monitor_only"])
        record = experiments.load()[self.key]
        experiments.append_ledger(record, "trial", 0, False, None)
        self.assertTrue(self.lookup()["result"]["metrics_match"])
        self.assertIsNotNone(manifests.lookup(self.work, "C1", self.key, claims="score=4.0"))
        with self.assertRaisesRegex(ValueError, "指標"):
            manifests.lookup(self.work, "C1", self.key, claims="score=5")
        self.assertNotIn("score", json.dumps(self.lookup()))
        metrics.write_text('{"score": 5}')
        self.notify()
        self.assertEqual((self.work / "EXPERIMENTS.md").read_text().count("<!-- research-agent:"), 1)
        self.assertIn("original_metrics", self.lookup()["missing"])
        self.assertFalse(self.lookup()["result"]["metrics_match"])

    def test_stopped_interrupted_and_legacy_without_inferred_conditions(self):
        for i, status in enumerate(("stopped", "failed", "completed")):
            folder = self.folder.parent / f"21{i}.1"
            folder.mkdir()
            if i < 2:
                (folder / "started.json").write_text('{"started":1, "locked":true}')
                if i == 0:
                    (folder / "stopped.json").write_text('{"stopped":2}')
            else:
                (folder / "result.json").write_text('{"exit_code":0}')
            self.event.update(folder=folder, ts=folder.name)
            self.notify()
            run = manifests.lookup(self.work, "C1", "C1:100.1:" + folder.name)
            self.assertEqual(run["result"]["status"], status)
            self.assertEqual(run["observed"], {})
            self.assertIn("seed", run["missing"])
            if i < 2:
                self.assertNotIn("exit_code", run["result"])

    def test_legacy_exit_code_does_not_repair_invalid_manifests_or_infer_metrics(self):
        (self.folder / "result.json").write_text('{"exit_code":0}')
        (self.folder / "metrics.json").write_text('{"score":42}')
        path = self.folder / manifests.FILE
        for raw in ("not-json", "{}", '{"schema":1,"id":"C1:1.0:2.0"}'):
            path.write_text(raw)
            self.assertIsNone(self.lookup())
        path.write_text(json.dumps({"id": self.key, "schema": 1, "observed": {"seed": 42}}))
        run = self.lookup()
        self.assertEqual(run["observed"]["seed"], 42)
        self.assertEqual(run["result"], {"source": "markers", "status": "completed", "exit_code": 0})
        self.assertIn("metrics_sha256", run["missing"])
        self.assertNotIn("result", json.loads(path.read_text()))

    def test_scoped_read_and_comparison_only(self):
        (self.work / "test.sh").write_text("exit 0")
        self.assertEqual(self.launch("sh", "test.sh", "--seed=1"), 0)
        self.notify()
        second = self.folder.parent / "201.1"
        second.mkdir()
        self.folder = second
        self.event.update(folder=second, ts=second.name)
        self.assertEqual(self.launch("sh", "test.sh", "--seed", "2"), 0)
        self.notify()
        command = f"agent-experiments {self.key} C1:100.1:201.1"
        self.assertEqual(json.loads(self.query(command))["changes"]["observed.seed"], [1, 2])
        self.assertNotIn("observed", self.query(command, "C2:300.1"))
        self.assertNotIn("observed", self.query("agent-experiments ../../other"))
        self.assertIsNone(manifests.lookup(self.work / "other", "C1", self.key))

    def test_untrusted_files_and_metadata_are_ignored(self):
        (self.work / "test.sh").write_text("exit 0")
        (self.work / "private").write_text("private")
        (self.work / "link.json").symlink_to("private")
        os.mkfifo(self.folder / "metrics.json")
        self.assertEqual(self.launch("sh", "test.sh", "--config=link.json"), 0)
        self.notify()
        result = self.lookup()
        self.assertIn("config_sha256", result["missing"])
        self.assertIn("metrics_sha256", result["missing"])
        self.assertNotIn("metrics.json", result["result"]["files"])
        path = self.folder / manifests.FILE
        stored = json.loads(path.read_text())
        stored["observed"]["commit"] = "private"
        stored["declared"]["dataset_version"] = "private"
        stored["result"]["files"] = ["private"]
        path.write_text(json.dumps(stored))
        self.assertNotIn("private", self.query("agent-experiments " + self.key))
        path.unlink()
        path.symlink_to(self.work / "private")
        self.assertIsNone(self.lookup())

    def test_recording_error_does_not_block_notification(self):
        (self.folder / "result.json").write_text('{"exit_code":0}')
        with mock.patch.object(manifests, "finish", side_effect=OSError), self.assertLogs(experiments.log, level="WARNING"):
            self.notify()
        self.assertTrue(experiments.load()[self.key]["notified"])
        self.assertIn("終了コード 0", (self.work / "EXPERIMENTS.md").read_text())

    def test_component_evaluation(self):
        checks = benchmark.trial(reproduction.working_source(), {"component": "reproduction", "seconds": 30, "live": False})
        self.assertEqual(len(checks), 9)
        self.assertTrue(all(checks.values()), checks)

    def test_guarded_search_finds_old_failures_and_corrections_in_channel_only(self):
        ledger = self.work / "EXPERIMENTS.md"
        ledger.write_text(f"<!-- research-agent:{self.key} -->\nGPU-X\n" + "詳細"*600 + "OOM" + "記録"*2700 + "\n訂正。batch=32\n"
                          + "".join(f"<!-- research-agent:C1:100.1:{n}.1 -->\n実験\n" for n in range(300, 400))
                          + "<!-- research-agent:C2:100.1:777.1 -->\nGPU-X OOM 他の記録")
        query = "agent-experiments --find 'gpu-x OOM'"
        results = json.loads(self.query(query))
        self.assertEqual(list(results), [self.key])
        self.assertIn("OOM", results[self.key])
        self.assertIn("訂正", results[self.key])
        self.assertLessEqual(len(results[self.key]), 900)
        self.assertEqual(len(json.loads(self.query("agent-experiments --find 実験"))), 5)
        self.assertEqual(json.loads(self.query(query, "C3:100.1")), {})
        ledger.rename(self.work / "source")
        ledger.symlink_to("source")
        self.assertIn("検索できません", self.query(query))
