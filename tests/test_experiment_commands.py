"""無害なコマンドでは承認を求めないことと、実験の一覧・停止を、ガードのフックの入口で確かめる。"""

import json
import os
import shlex
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from research_agent.domain import commands
from research_agent.infrastructure.cli import experiment_commands, guard
from research_agent.infrastructure.settings.contracts import EXPERIMENT_WRAPPER
from research_agent.infrastructure.storage import approvals

ROOT = Path(__file__).resolve().parents[1]
GUARD_FILE = ROOT / ".agents/access/research.guard.toml"
RULES = guard.load_rules(GUARD_FILE)
THREAD = "C1:100.1"
DELETE = "recursive-delete"


def rule_name(command):
    rule = commands.match(command, RULES, str(guard.EXPERIMENT_WRAPPER))
    return rule and rule["name"]


class HarmlessCommandTest(unittest.TestCase):
    """ログに残っていた、承認を求めなくてよかったコマンド。"""

    def test_words_in_read_only_commands_pass(self):
        for command in (
            'sed -n 1,110p a.py; grep -n "07-loop\\|nohup\\|--mode" README.md | head',
            "ls outputs/nohup.log && tail -3 outputs/train.log",
            "grep -rn 'CUDA_VISIBLE_DEVICES=' scripts | head",
            "rm -rf /tmp/deckchk && mkdir /tmp/deckchk",
            "rm -r -f /tmp/a/b/",
        ):
            with self.subTest(command=command):
                self.assertIsNone(rule_name(command))

    def test_real_calls_still_wait(self):
        for command, name in (
            ("nohup python train.py &", "background"),
            ("systemctl --user restart research-agent", "systemd"),
            ("systemd-run --user python train.py", "systemd"),
            ("grep -l x notes | xargs rm -rf", DELETE),
            ("cat $(nohup x)", "background"),
            ("ls; ssh gpu 'nohup python a.py &'", "background"),
            ("CUDA_VISIBLE_DEVICES=0 python train.py", "gpu"),
            ("rm -rf /tmp/../home/example", DELETE),
            ("rm -rf /tmp/a /home/example/x", DELETE),
            ("rm -rf /tmp", DELETE),
            ("cd /tmp && rm -rf deckchk", DELETE),
        ):
            with self.subTest(command=command):
                self.assertEqual(rule_name(command), name)

    def test_denied_reads_are_still_denied(self):
        self.assertEqual(rule_name("grep Host ~/.ssh/config"), "secrets")
        self.assertEqual(rule_name("cat config/.env"), "secrets")


class HookTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for module, attr, path in (
            (approvals, "RUNTIME_DIR", self.folder), (approvals, "STATE_FILE", self.folder / "approvals.json"),
            (approvals, "LOCK_FILE", self.folder / "approvals.lock"), (approvals, "LOG_FILE", self.folder / "guard.log"),
            (experiment_commands, "EXPERIMENTS_FILE", self.folder / "experiments.json"),
        ):
            patcher = mock.patch.object(module, attr, path)
            patcher.start()
            self.addCleanup(patcher.stop)

    def hook(self, command, thread=THREAD):
        """Claude Code と Codex のフックが呼ぶ入口（guard.pre_tool_use）。止めたら理由、置き換えたら返す文、通すなら None。"""
        output = guard.pre_tool_use({"tool_name": "Bash", "tool_input": {"command": command}}, GUARD_FILE, thread)
        if output is None:
            return None
        hook = output["hookSpecificOutput"]
        return hook.get("permissionDecisionReason") or hook["updatedInput"]["command"]


class ListExperimentsTest(HookTestCase):
    def test_research_skill_examples_pass_the_shared_hook(self):
        skills = ROOT / ".agents/skills"
        design = (skills / "experiment-design/SKILL.md").read_text()
        examples = [cmd for cmd in design.split("`") if cmd.startswith("agent-experiments --check ")]
        self.assertTrue(examples)
        for command in examples:
            with self.subTest(command=command):
                # フックが返す固定の printf だけを検査し、文書のコマンドは実行しない。
                args = shlex.split(self.hook(command))
                self.assertEqual(args[0], "printf")
                self.assertIsInstance(json.loads(args[-1]), dict)
        figures = (skills / "experiment-figures/SKILL.md").read_text()
        draw = next(cmd for cmd in figures.split("`") if cmd.startswith("uv run --offline "))
        self.assertIsNone(self.hook(draw, thread=""))  # 自動報告には操作権限を渡さない

    def test_guide_requires_a_guarded_thread(self):
        guide = self.hook("agent-experiments --help")
        self.assertIn("nohup setsid", guide)
        self.assertIn("watch.json", guide)
        self.assertIn("再起動しない", guide)
        self.assertIsNone(self.hook("agent-experiments --help", thread=""))

    def test_launch_requires_handoff_or_a_verified_rerun(self):
        folder = self.folder / "outbox/100.1/.experiments/C1/300.1"
        folder.mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, AGENT_EXPERIMENT_DIR=str(folder)))
        launch = f'nohup setsid -f /bin/sh {EXPERIMENT_WRAPPER} "$AGENT_EXPERIMENT_DIR/result.json" -- python train.py &'
        key = THREAD + ":200.1"
        state = self.folder / "experiments.json"
        records = {"C2:100.1:200.1": {}, "C1:100.11:200.1": {}}
        state.write_text(json.dumps(records))
        self.assertIsNone(self.hook(launch))
        self.assertIn("監視フォルダ", self.hook(launch.replace("$AGENT_EXPERIMENT_DIR", "/other")))
        self.assertNotIn(key, self.hook("agent-experiments --help"))

        records[key] = {"notified": True, "exit_code": 1, "status": "failed"}
        state.write_text(json.dumps(records))
        guide = self.hook("agent-experiments --help")
        self.assertIn(key, guide)
        self.assertNotIn("C2:", guide)
        self.assertLess(guide.index("new_thread.json"), guide.index("nohup"))
        self.assertIn("new_thread.json", self.hook(launch))
        records[THREAD + ":300.1"] = {"status": "pending"}
        state.write_text(json.dumps(records))
        self.assertIn("new_thread.json", self.hook("cd . && " + launch))

        previous = folder.parent / "200.1"
        previous.mkdir()
        (previous / "watch.json").write_text('{"name":"A","conditions":{"seed":7}}')
        def retry(parent, seed):
            (folder / "watch.json").write_text(json.dumps({"name": "追試", "conditions": {"rerun_of": parent, "seed": seed}}))
            return self.hook(launch)

        self.assertIn("new_thread.json", retry("C2:100.1:200.1", 7))
        self.assertIn("new_thread.json", retry(THREAD + ":999.1", 7))
        self.assertIn("new_thread.json", retry(key, 8))
        self.assertIsNone(retry(key, 7))
        records[key] = {"status": "running"}
        state.write_text(json.dumps(records))
        self.assertIsNotNone(retry(key, 7))
        state.write_text(json.dumps({key: {"status": "pending"}}))
        with mock.patch.dict(os.environ, AGENT_EXPERIMENT_DIR=str(previous)):
            self.assertIsNone(self.hook(launch))  # 同じ依頼の承認からの復帰

    def test_review_materials_are_scoped_to_the_guarded_thread(self):
        (self.folder / "EXPERIMENTS.md").write_text("<!-- research-agent:C1:1.1:2.1 -->\n比較\n<!-- research-agent:C2:1.1:2.1 -->\n別テーマ")
        event = {"tool_name": "Bash", "tool_input": {"command": "agent-experiments --review"}}
        self.assertIsNone(guard.pre_tool_use(event, GUARD_FILE, "", work=self.folder))
        self.assertIsNone(guard.pre_tool_use(event, None, THREAD, work=self.folder))
        answer = guard.pre_tool_use(event, GUARD_FILE, THREAD, work=self.folder)
        command = answer["hookSpecificOutput"]["updatedInput"]["command"]
        data = json.loads(subprocess.check_output(["/bin/sh", "-c", command], text=True, cwd=self.folder))
        self.assertEqual(data["experiments"], {"C1:1.1:2.1": "比較"})
        self.assertNotIn("version", data)

    def test_monitor_help_does_not_list_or_stop_experiments(self):
        with mock.patch.object(experiment_commands, "answer") as command:
            guide = self.hook("agent-help experiments")
            self.assertIn("agent-stop-experiment", guide)
            self.assertIn("--compare", guide)
            self.assertIn("new_thread.json", guide)
            self.assertIsNone(self.hook("agent-help experiments", thread=""))
            command.assert_not_called()

    def test_compound_call_points_back_to_the_guarded_guide(self):
        command = "true && agent-experiments"
        self.assertIsNone(self.hook(command))
        result = subprocess.run(["/bin/sh", "-c", command], cwd=self.folder, text=True, capture_output=True,
                                env={"PATH": str(ROOT / "bin")}, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertIn("agent-experiments --help", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("watch.json", result.stderr)
        self.assertIn("agent-experiments --help", self.hook("agent-experiments --help 2>&1"))
        self.assertIn('mkdir -p "$AGENT_EXPERIMENT_DIR"', self.hook("agent-experiments --help"))

    def test_progress_has_a_japan_time_reference_across_midnight(self):
        midnight = 15 * 3600  # UTC の 1 月 1 日 15 時は日本時間の翌日 0 時。
        (self.folder / "experiments.json").write_text(json.dumps({
            "C1:100.1:101.1": {"channel": "C1", "thread_ts": "100.1", "name": "計測", "folder": str(self.folder), "started": midnight - 60},
        }))
        listed = experiment_commands.describe_running("C1", now=midnight + 60)
        self.assertIn("01/01 23:59 JST", listed)
        self.assertIn("01/02 00:01 JST", listed)
        self.assertIn("2分0秒経過", listed)

    def test_waiting_for_approval_has_no_elapsed_runtime(self):
        (self.folder / "experiments.json").write_text(json.dumps({
            "C1:100.1:101.1": {"channel": "C1", "thread_ts": "100.1", "name": "準備", "folder": str(self.folder), "registered": time.time(), "approval_ids": ["a"]},
        }))
        listed = self.hook("agent-experiments")
        self.assertIn("開始待ち", listed)
        self.assertNotIn("時間経過", listed)


    def test_running_experiments_are_listed_for_the_channel(self):
        running, done = self.folder / "a", self.folder / "b"
        for folder in (running, done):
            folder.mkdir()
        (done / "result.json").write_text('{"exit_code": 0}')
        (self.folder / "experiments.json").write_text(json.dumps({
            "C1:100.1:101.1": {"channel": "C1", "thread_ts": "100.1", "name": "学習 A", "folder": str(running), "started": time.time() - 7200},
            "C1:100.1:102.1": {"channel": "C1", "thread_ts": "100.1", "name": "学習 B", "folder": str(done), "started": time.time()},
            "C2:100.1:103.1": {"channel": "C2", "thread_ts": "100.1", "name": "別チャンネル", "folder": str(running), "started": time.time()},
            "C1:100.1:104.1": {"notified": True},
        }))
        listed = self.hook("agent-experiments")
        self.assertIn("学習 A", listed)
        self.assertIn("2.0 時間経過", listed)
        self.assertNotIn("学習 B", listed)
        self.assertNotIn("別チャンネル", listed)



class StopExperimentTest(HookTestCase):
    """agent-stop-experiment は、同じチャンネルの実験だけを、子プロセスまで止める。"""

    @unittest.skipUnless(Path("/proc/self/environ").is_file(), "Linux の procfs が必要")
    def test_stops_the_wrapped_processes_and_marks_the_folder(self):
        folder = self.folder / "exp"
        folder.mkdir()
        (self.folder / "experiments.json").write_text(json.dumps({
            "C1:100.1:101.1": {"channel": "C1", "user": "U1", "thread_ts": "100.1", "name": "学習", "folder": str(folder)},
        }))
        process = subprocess.Popen(["/bin/sh", str(EXPERIMENT_WRAPPER), str(folder / "result.json"), "--",
                                    "/bin/sh", "-c", "sleep 60 & wait"])
        self.addCleanup(process.kill)
        deadline = time.time() + 5
        while len(experiment_commands.experiment_processes(str(folder / "result.json"))) < 2 and time.time() < deadline:
            time.sleep(0.05)
        self.assertIn("監視フォルダではない", self.hook(f"agent-stop-experiment {folder}", thread="C2:100.1"))
        with mock.patch.dict(os.environ, AGENT_USER="U2"):
            self.assertIn("監視フォルダではない", self.hook(f"agent-stop-experiment {folder}"))
        self.enterContext(mock.patch.dict(os.environ, AGENT_USER="U1"))
        self.assertIn("停止を要求", self.hook(f"agent-stop-experiment {folder}/"))
        process.wait(timeout=10)
        self.assertEqual(json.loads((folder / "result.json").read_text()), {"exit_code": 143})
        self.assertTrue((folder / experiment_commands.STOPPED_FILE).exists())
        self.assertEqual(experiment_commands.experiment_processes(str(folder / "result.json")), [])
        self.assertIn("もう終わっている", self.hook(f"agent-stop-experiment {folder}"))
        # kill の承認の規則には当たらない
        self.assertNotIn(json.dumps("kill"), (self.folder / "guard.log").read_text() if (self.folder / "guard.log").exists() else "")


if __name__ == "__main__":
    unittest.main()
