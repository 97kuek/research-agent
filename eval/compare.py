"""同じ模擬課題を交互に実行し、採点結果と数値だけを保存する。"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path

from research_agent.application.usage import RunUsage, Tokens
from research_agent.infrastructure.cli.activity import ClaudeProgress
from research_agent.infrastructure.cli.codex import executable_access
from research_agent.infrastructure.cli.toolsets import CODEX_LOCAL, LOCAL_TOOLS, claude_tools, codex_web
from research_agent.infrastructure.settings import prompts
from research_agent.infrastructure.settings.contracts import ROOT_DIR
from research_agent.infrastructure.settings.models import catalog

SUITE = Path(__file__).with_name("tasks.toml")
MODES = ("current", "local")


def instructions(backend):
    return "\n\n".join((
        (ROOT_DIR / ".agents/prompts/assistant.md").read_text(),
        prompts.executor_instructions("research"),
        prompts.EXPERIMENT_INSTRUCTIONS, prompts.PLAN_HINT + prompts.PLAN_TOOL[backend], prompts.REVIEW_HINT,
    ))


def command(model, mode, system, folder):
    local = mode == "local"
    if model.backend == "claude":
        tools = claude_tools(LOCAL_TOOLS) if local else ["--strict-mcp-config"]
        return [
            "claude", "-p", "--model", model.id, "--effort", "high", "--output-format", "stream-json", "--verbose",
            "--safe-mode", "--no-session-persistence", "--permission-mode", "dontAsk", "--setting-sources", "",
            "--allowedTools", "Read,Glob,Grep,Edit,Write,Bash(sh summarize.sh)", *tools, "--append-system-prompt", system,
        ]
    # 両条件とも実際のコネクタとユーザー設定を読み込まず、シェルの通信を止める。
    files = {":root": "deny", ":minimal": "read", str(folder): "write", **executable_access("codex")}
    permissions = ",".join(f'{json.dumps(path)}="{access}"' for path, access in files.items())
    cmd = ["codex", "-a", "never", "exec", "--json", "--ephemeral", "--strict-config", "--ignore-user-config",
           "--ignore-rules", "--skip-git-repo-check", "-C", str(folder), "-m", model.id]
    for setting in (
        'default_permissions="eval"', 'permissions.eval.network.enabled=false',
        "permissions.eval.filesystem={" + permissions + "}",
        *(CODEX_LOCAL if local else (codex_web(True), "features.apps=false")),
        'project_doc_max_bytes=0', 'allow_login_shell=false',
        'shell_environment_policy.inherit="none"', 'shell_environment_policy.set.PATH="/usr/bin:/bin:/usr/sbin:/sbin"',
        'model_reasoning_effort="high"', "developer_instructions=" + json.dumps(system, ensure_ascii=False),
    ):
        cmd.extend(["-c", setting])
    return [*cmd, "-"]


def decode(text):
    text = text.strip()
    if match := re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL):
        text = match[1]
    return json.loads(text)


def grade(task, folder, reply, executed):
    try:
        answer = decode(reply)
        if answer != json.loads(task["answer"]):
            return "answer"
        artifact = task.get("artifact")
        if task["name"] == "execute" and not executed:
            return "execution"
        if artifact:
            path = folder / artifact
            if not path.is_file() or path.is_symlink() or path.stat().st_size > 4096:
                return "artifact"
            if json.loads(path.read_text()) != json.loads(task["expected"]):
                return "artifact"
        for name, original in task["files"].items():
            path = folder / name
            if name != artifact and (path.is_symlink() or path.read_bytes() != original.encode()):
                return "changed_input"
        return "pass"
    except (OSError, ValueError, RecursionError):
        return "invalid"


def failure(message):
    text = message.lower()
    for reason, patterns in {
        "quota": ("rate limit", "usage limit", "quota", "credit balance", "429", "hit your limit"),
        "auth": ("401", "unauthorized", "login", "not logged", "authentication", "credential"),
        "network": ("network", "connection", "unable to connect", "connect to", "stream disconnected", "timed out", "dns"),
        "model": ("not supported", "model_not_found", "does not exist"),
        "config": ("invalid config", "unknown option", "unexpected argument", "unrecognized", "invalid value"),
    }.items():
        if any(term in text for term in patterns):
            return reason
    return "cli"


def evaluate(task, folder, backend, stdout, stderr, code):
    usage = RunUsage("", "high")
    progress = ClaudeProgress()
    reply, error = "", ""
    complete = executed = False
    tool_count = None
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        raw = event.get("usage") or {}
        if backend == "claude":
            if kind == "system" and event.get("subtype") == "init":
                tool_count = len(event.get("tools", []))
            if kind == "assistant":
                for block in event["message"].get("content", []):
                    if block.get("name") == "Bash" and block.get("input", {}).get("command") == "sh summarize.sh":
                        executed = True
            usage.observe(progress.translate(event))
            if kind == "result":
                complete = not event.get("is_error")
                reply = event.get("result", "")
                if not complete:
                    error = reply
                if "input_tokens" in raw:
                    usage.tokens = Tokens(raw["input_tokens"] + raw.get("cache_creation_input_tokens", 0),
                                          raw["output_tokens"], raw.get("cache_read_input_tokens", 0))
        elif kind == "item.completed":
            item = event["item"]
            tool = item["type"]
            if tool == "agent_message" and item.get("phase") != "commentary":
                reply = item["text"]
            if tool in ("command_execution", "file_change", "web_search", "mcp_tool_call"):
                usage.tools[tool] += 1
            if tool == "command_execution" and "sh summarize.sh" in item.get("command", "") and item.get("exit_code") == 0:
                executed = True
        elif kind == "turn.completed":
            complete = True
            if "input_tokens" in raw:
                cached = raw.get("cached_input_tokens", 0)
                usage.tokens = Tokens(raw["input_tokens"] - cached, raw["output_tokens"], cached)
        elif kind in ("turn.failed", "error"):
            error = str(event.get("error", event.get("message", "")))
    verdict = grade(task, folder, reply, executed) if complete and code == 0 else failure(error + stderr)
    model = usage.model if re.fullmatch(r"claude-opus[-.0-9]+", usage.model) else None
    t = usage.tokens
    return {"verdict": verdict, "model_reported": model, "tools_available": tool_count, "tools": dict(usage.tools),
            "input": t.input if t else None, "cache": t.cache if t else None, "output": t.output if t else None}


def trial(model, mode, task, system, prefix):
    with tempfile.TemporaryDirectory(prefix="research-eval-") as temp:
        folder = Path(temp).resolve()
        for name, content in task["files"].items():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        args = command(model, mode, system, folder)
        args[0] = shutil.which(args[0]) or args[0]
        env = {key: os.environ[key] for key in ("HOME", "LANG", "LC_ALL", "TMPDIR", "PATH", "TZ") if key in os.environ}
        if model.backend == "claude" and "CLAUDE_CODE_OAUTH_TOKEN" in os.environ:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
        env.update(CLAUDE_CODE_ENABLE_TODO_TOOLS="1", CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1")
        started = time.monotonic()
        with subprocess.Popen(args, cwd=folder, env=env, start_new_session=True, stdin=subprocess.PIPE,  # noqa: S603
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace") as proc:
            try:
                stdout, stderr = proc.communicate(prefix + "\n" + task["prompt"], timeout=100)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
                return {"verdict": "timeout", "ms": round((time.monotonic() - started) * 1000)}
        elapsed = round((time.monotonic() - started) * 1000)
        return {"ms": elapsed, **evaluate(task, folder, model.backend, stdout, stderr, proc.returncode)}


def schedule(tasks, rounds):
    for repeat in range(rounds):
        for index, task in enumerate(tasks):
            for mode in MODES if (index + repeat) % 2 == 0 else reversed(MODES):
                yield repeat + 1, task, mode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("alias", choices=("opus", "sol"))
    parser.add_argument("--rounds", type=int, choices=(1, 2), default=2)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--limit", type=int, choices=range(1, 25), default=24)
    options = parser.parse_args()
    model = catalog.current()[options.alias]
    system = instructions(model.backend)
    suite = tomllib.loads(SUITE.read_text())
    tools = LOCAL_TOOLS if model.backend == "claude" else CODEX_LOCAL
    version = hashlib.sha256(Path(__file__).read_bytes() + SUITE.read_bytes() + system.encode() + str(tools).encode()).hexdigest()[:16]
    options.output.parent.mkdir(parents=True, exist_ok=True)
    with options.output.open("a+", encoding="utf-8") as log:
        try:
            fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("同じ出力先で評価が進行中です")
        log.seek(0)
        existing = [json.loads(line) for line in log]
        run_suite(options, model, system, suite, version, existing, log)


def run_suite(options, model, system, suite, version, existing, log):
    if any(row["version"] != version or row["model"] != model.id for row in existing):
        raise SystemExit("モデルまたは課題・指示が変わったため新しい出力先が必要です")
    done = {(row["round"], row["task"], row["mode"]) for row in existing if row["verdict"] in SCORED}
    used = len(existing)
    for repeat, task, mode in schedule(suite["task"], options.rounds):
        if (repeat, task["name"], mode) in done or used >= options.limit:
            continue
        result = trial(model, mode, task, system, suite["instructions"])
        row = {"version": version, "model": model.id, "task": task["name"], "round": repeat, "mode": mode, **result}
        print(json.dumps(row), file=log, flush=True)
        print(json.dumps(row), flush=True)
        used += 1
        if result["verdict"] not in SCORED:
            raise SystemExit(1)


SCORED = {"pass", "answer", "artifact", "execution", "invalid", "changed_input"}


if __name__ == "__main__":
    main()
