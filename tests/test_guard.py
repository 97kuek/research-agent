"""ガード（guard.py）の判定を、研究チャンネルの guard.toml で確かめる。

実行: uv run python -m unittest discover -s tests
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bot_case import approval_files
from src import approvals, guard

ROOT = Path(__file__).resolve().parents[1]
RULES = guard.load_rules(ROOT / ".agents/profiles/research/guard.toml")
DELETE = "recursive-delete"


def rule_name(command):
    rule = guard.match(command, RULES)
    return rule and rule["name"]


class HeredocTest(unittest.TestCase):
    """メモの本文と、実行される可能性のある本文を区別する。"""

    def test_note_body_is_data_but_destination_and_other_commands_are_checked(self):
        note = "cat >> notes.md <<'EOF'\n記録 $(rm -r x)\nEOF"
        self.assertEqual(guard.decide(note + "\nls outputs 2>&1 | tail -2", RULES, "C0:1")[0], "allow")
        for command, rule in (
            (note + "\nrm -r build", DELETE), (note + "\nsudo ls", "sudo"),
            (note.replace("notes.md", "~/.ssh/authorized_keys"), "secrets"),
            ("cat > notes.md <<'EOF' && rm -r build\nnote\nEOF", DELETE),
        ):
            with self.subTest(command=command):
                self.assertEqual(rule_name(command), rule)

    def test_body_sent_to_an_interpreter_or_used_as_a_script(self):
        for consumer in ("bash", "sh", "zsh", "ssh server", "python3", "xargs", "eval", "bash -s"):
            for marker in ("EOF", "'EOF'"):
                with self.subTest(consumer=consumer, marker=marker):
                    self.assertEqual(rule_name(f"{consumer} <<{marker}\nrm -r x\nEOF"), DELETE)
        for command in (
            "cat <<EOF | bash\nrm -r x\nEOF", "cat <<'EOF' | ssh server bash\nrm -r x\nEOF",
            "tee log <<'EOF' | bash\nrm -r x\nEOF", "cat <<'EOF' |& bash\nrm -r x\nEOF",
            "cat > run.sh <<'EOF'\nrm -r x\nEOF\nbash run.sh",
            "cat > ~/ws/run.sh <<'EOF'\nrm -r x\nEOF\ncd ~/ws && sh ./run.sh",
            "tee run.sh <<'EOF'\nrm -r x\nEOF\nchmod +x run.sh",
            "cat > notes.md <<EOF\n$(rm -r build)\nEOF", "cat > notes.md <<EOF\nid=`rm -r build`\nEOF",
        ):
            with self.subTest(command=command):
                self.assertEqual(rule_name(command), DELETE)

    def test_unreadable_commands_are_checked_whole(self):
        for command in (
            "cat > f <<'EOF'\nrm -r x",  # 終端なし
            "cat > f <<EOF\nx \\\nEOF\ncat > g <<X\nEOF\nrm -r x\nX",  # 行継続で終端が変わる
            "cat > f <<E\"O\"F\nrm -r x\nEOF", "cat > f <<'EOF'\nrm -r x\nEOF\necho 'oops",
        ):
            with self.subTest(command=command):
                self.assertEqual(rule_name(command), DELETE)


class GpuRuleTest(unittest.TestCase):
    def test_gpu_requires_experiment_even_inside_an_approvable_command(self):
        for command in (
            "CUDA_VISIBLE_DEVICES=0 python train.py",
            "export CUDA_VISIBLE_DEVICES='0,1'",
            "unset CUDA_VISIBLE_DEVICES",
            "env -u CUDA_VISIBLE_DEVICES python train.py",
            "torchrun --nproc-per-node 2 train.py",
            "python -m torch.distributed.run train.py",
            "accelerate launch train.py",
            "deepspeed train.py",
            "vllm serve model",
            "python train.py --device cuda:0",
            "python train.py --device='cuda'",
            "python train.py --accelerator gpu",
            "python train.py --use_cuda",
            "python train.py --gpu-id 2",
            "python -c 'model.to(\"cuda\")'",
            "python -c 'x.cuda()'",
            "python -c 'os.environ[\"CUDA_VISIBLE_DEVICES\"]=\"0\"'",
            "tmux new-session -d 'CUDA_VISIBLE_DEVICES=0 python train.py'",
            "nohup torchrun train.py > log 2>&1 &",
            "rg 'torchrun' && torchrun train.py",
            'grep "$(torchrun train.py)" log',
        ):
            with self.subTest(command=command), mock.patch.object(approvals, "consume") as consume, \
                    mock.patch.object(approvals, "request") as request:
                verdict, rule, reason = guard.decide(command, RULES, "C1:1")
                self.assertEqual((verdict, rule["name"]), ("deny", "gpu"))
                self.assertIn("propose_experiment", reason)
                consume.assert_not_called()
                request.assert_not_called()

    def test_read_only_commands_do_not_ask_for_permission(self):
        for command in (
            "nvidia-smi",
            "nvidia-smi --query-gpu=index,uuid,utilization.gpu --format=csv",
            "nvidia-smi --query-compute-apps=gpu_uuid,pid --format=csv | head",
            'echo "$CUDA_VISIBLE_DEVICES"',
            "python -c 'print(torch.cuda.is_available())'",
            "python train.py --device cpu",
            "command -v torchrun",
            "pgrep -af torchrun",
            "rg -n 'CUDA_VISIBLE_DEVICES=|torchrun|git push|rm -rf' src",
            'grep -n "tmux new-session" notes.md',
            "kill -0 123",
            "gh api -X GET repos/a/b",
            "gh api repos/a/b --method=GET",
            "ls 2>&1 && echo 'a & b'",
        ):
            with self.subTest(command=command):
                self.assertIsNone(rule_name(command))

    def test_background_and_search_followed_by_a_write_still_wait(self):
        for command in ("python train.py &", "python run.py >output 2>&1 & echo done", "nohup run", "setsid run"):
            with self.subTest(command=command):
                self.assertEqual(rule_name(command), "background")
        self.assertEqual(rule_name("rg 'x' && git push"), "push")
        self.assertEqual(rule_name("grep 'x' notes; rm -rf outputs"), DELETE)
        self.assertEqual(rule_name("rg 'x' config/.env"), "secrets")

    def test_automatic_runs_never_request_or_use_individual_grants(self):
        for key in ("scheduled:job", "experiment:run"):
            with self.subTest(key=key), mock.patch.object(approvals, "consume") as consume, \
                    mock.patch.object(approvals, "request") as request:
                self.assertEqual(guard.decide("git push", RULES, key)[0], "deny")
                consume.assert_not_called()
                request.assert_not_called()


class CommandRuleTest(unittest.TestCase):
    """操作ごとに、同じ単語を含む文章・通常の操作・承認や拒否の境界を比べる。"""

    def check(self, rule, commands):
        for command in commands:
            with self.subTest(command=command, rule=rule):
                self.assertEqual(rule_name(command), rule)

    def test_kill(self):
        self.check(None, (
            'cat notes/README.md && echo ---- && ls -la notes/ && echo ---- && grep -rIl -E "kill|学習|point" notes | head -50',
            'grep -rn kill notes', 'grep -n "kill" docs/a.md | head', 'grep -n "kill 学習" notes/a.md',
            "find notes -name '*.md' | xargs grep -l kill", 'echo "kill the old process first"',
        ))
        self.check('kill', (
            'kill 123', '/bin/kill 123', 'kill -9 123', 'kill -TERM 123', 'kill -s TERM 123',
            'kill -- -123', 'kill $PID', 'kill "$PID"', 'kill $(cat pid)', 'kill `cat pid`', 'kill %1',
            'kill \\\n123', "ssh server 'kill 123'", 'ssh server "cd x && kill -9 123"',
            'for p in 1 2; do kill $p; done', 'find . -name pid -exec kill {} \\;',
            'xargs kill < pids.txt', '<pids.txt xargs -r kill',
        ))
        self.check('pattern-kill', (
            'pkill -f train', 'killall python', 'pgrep train | xargs kill',
        ))
        self.check('tmux', (
            'tmux kill-session -t x',
        ))

    def test_recursive_delete(self):
        self.check(DELETE, (
            'rm -rf build', 'rm -Rf build', 'rm -v -rf build', 'rm -r build', 'rm -R build',
            'rm -fr build', 'rm -r -f build', 'cd x && rm -rf build', "ssh server 'rm -rf build'",
            'rsync -a --delete a/ b/',
        ))
        self.check(None, (
            'rm notes.tmp', 'rm -f notes.tmp',
        ))

    def test_secrets(self):
        self.check('secrets', (
            'cat config/.env', 'cat ~/research-agent-for-slack/config/.env | head',
            'cat ~/.ssh/id_ed25519',
        ))
        self.check(None, (
            'cat config/.env.example',
        ))

    def test_gh(self):
        self.check(None, (
            'gh pr view 1 --repo a/b', 'gh pr list', 'gh pr diff 1', 'gh pr checks 1',
            'gh repo view a/b', 'gh repo clone a/b', 'gh run list', 'gh auth status', 'gh --version',
            'gh api repos/a/b --silent', "gh api repos/a/b/pulls/1/comments --paginate --jq '.[].body'",
            'gh api repos/a/b | jq -f filter.jq', 'cd ~/x && gh pr view 1 | head -5',
            'ssh server "gh pr list"', 'grep -n "gh が無い" notes/a.md', 'grep -rn high notes',
            "cat > notes.md <<'EOF'\ngh pr merge 1\nEOF", 'git config --get-all credential.helper',
        ))
        self.check('gh', (
            'gh pr create --base main --title x --body-file b.md', 'gh pr edit 1 --body-file b.md',
            'gh pr comment 1 --body x', 'gh pr merge 1', 'gh pr close 1', 'gh repo create x --public',
            'gh repo delete a/b', 'gh repo edit a/b --visibility private', 'gh release create v1',
            'gh gist create f', 'gh secret set X', 'gh workflow run w', 'gh alias set x y',
            'gh extension install a/b', 'gh some-new-command', 'gh  pr  merge 1',
            '~/.local/bin/gh pr merge 1', 'cd x && gh pr merge 1', 'gh pr view 1 && gh pr merge 1',
            "ssh server 'gh pr merge 1'",
        ))
        self.check('gh-api-write', (
            'gh api -X POST repos/a/b/issues', 'gh api -XPOST repos/a/b/issues',
            'gh api --method DELETE repos/a/b', 'gh api repos/a/b/issues -f title=x',
            'gh api repos/a/b/issues -Ftitle=x', 'gh api graphql --raw-field query=x',
            'gh api repos/a/b/contents/x --input body.json', 'gh pr view 1; gh api -X DELETE repos/a/b',
        ))
        self.check('gh-auth', (
            'gh auth token', 'gh auth login --with-token', 'gh auth logout', 'gh auth refresh',
            'gh auth setup-git', 'gh auth git-credential get', 'gh auth status --show-token',
            'gh auth status -t', '~/.local/bin/gh auth token', 'git credential fill',
            'git -C ~/x credential fill',
        ))
        self.check('secrets', (
            'cat ~/.config/gh/hosts.yml',
        ))

    def test_public_demo(self):
        self.check(None, (
            'tailscale serve --bg --https=8443 http://127.0.0.1:7860',
            "ssh gpu1 'tailscale serve status'", 'tailscale serve --https=8443 off',
            'ssh -N -L 7860:localhost:7860 gpu1', 'grep -n funnel docs/setup.md', 'which cloudflared',
            'grep -rn ngrok notes',
        ))
        self.check('public-demo', (
            'tailscale funnel 3000',
            "ssh gpu1 'tailscale funnel --bg --https=443 http://127.0.0.1:7860'",
            'tailscale --socket=/tmp/tailscaled.sock funnel 7860',
            'cloudflared tunnel --url http://127.0.0.1:7860',
            './cloudflared-linux-amd64 tunnel --url http://localhost:7860', 'ngrok http 7860',
        ))
        self.assertEqual(guard.decide("tailscale funnel --bg 7860", RULES, "C0:1")[0], "deny")

    def test_push(self):
        self.check('push', (
            'git push', 'git push -u origin feature/x', 'git -C ~/x push origin main',
            'git push origin HEAD:main 2>&1 | tail -2', 'git push https://github.com/a/b.git feature/x',
            'git push git@github.com:a/b.git feature/x', 'cd x && git push origin a && git push origin b',
            'git push origin --delete feature/x', 'git push origin :feature/x', 'git push origin +feature/x',
            'git push --tags origin', 'git push --mirror origin', "ssh server 'cd x && git push origin feature/x && echo ok'",
            'ssh server "git push origin feature/x"', "ssh server <<'EOF'\ncd x\ngit push origin feature/x\nEOF",
        ))
        self.check('force-push', (
            'git push --force origin feature/x', 'git push -f origin feature/x',
            'git push origin feature/x --force', 'git push --force-with-lease origin feature/x',
        ))
        self.check(None, (
            'git stash push -m x', "ssh server 'git stash push -m x'",
        ))


class WithdrawTest(unittest.TestCase):
    """ガードが止めた操作をせずに済ませるとき、Claude が承認の依頼を取り下げる（.agents/bin/agent-approval）。"""

    THREAD = "C1:100.1"

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, AGENT_OWNER="U1"))
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(approval_files(self.folder))

    def run_cli(self, *args, thread=THREAD):
        """bot が動かす Claude の Bash と同じく、別のプロセスで動かす。"""
        env = {**os.environ, "AGENT_THREAD": thread, "AGENT_RUNTIME": str(self.folder)}
        return subprocess.run([ROOT / ".agents/bin/agent-approval", *args], env=env, capture_output=True, text=True, timeout=60)

    def test_cli_allows_only_own_withdrawal_and_never_approval(self):
        command = "git push"
        self.assertEqual(guard.decide(command, RULES, self.THREAD)[0], "pending")
        request, = approvals.pending(self.THREAD)
        rid = request["id"]
        with mock.patch.dict(os.environ, AGENT_OWNER="U2"):
            self.assertNotEqual(self.run_cli("--withdraw", rid).returncode, 0)
        self.assertNotEqual(self.run_cli("--approve", rid).returncode, 0)
        self.assertFalse(approvals.consume(self.THREAD, command))
        self.assertEqual(approvals.pending(self.THREAD), [request])
        self.assertEqual(self.run_cli("--withdraw", rid).returncode, 0)
        self.assertEqual(approvals.pending(self.THREAD), [])
