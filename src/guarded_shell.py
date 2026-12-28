"""Codex の研究用 MCP サーバー。実行先と権限は起動時に固定し、Slack の承認を照合する。"""

import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import approvals, guard
from .prompts import PROFILES_DIR

TIMEOUT_SEC = 120
OUTPUT_LIMIT = 32 * 1024
RULES = PROFILES_DIR / "research" / "guard.toml"
_SECRET = re.compile(r"(?:^|_)(?:TOKEN|SECRET|PASSWORD|CREDENTIALS?|KEY|COOKIE)(?:_|$)", re.I)
TOOL = {
    "name": "run_command",
    "description": "研究の作業場で Bash を実行する。承認待ちなら Slack の承認を待ってターンを終える。",
    "inputSchema": {
        "type": "object",
        "properties": {"command": {"type": "string", "minLength": 1}},
        "required": ["command"],
        "additionalProperties": False,
    },
}


def _result(text, error=False):
    return {"content": [{"type": "text", "text": text}], "isError": error}


def shell_environment(values):
    """CLI の実行環境から、認証情報とガード自身の変数を除く。"""
    env = {key: value for key, value in values.items()
           if not key.startswith(("AGENT_", "SLACK_", "BASH_FUNC_")) and not _SECRET.search(key)
           and key not in ("BASH_ENV", "ENV", "ALLOWED_USER_IDS", "ADMIN_USER_IDS", "ADMIN_CHANNEL_ID")}
    return {**env, "CUDA_VISIBLE_DEVICES": ""}


def _execute(command, work_dir):
    with subprocess.Popen(
        ["/bin/bash", "-c", command], cwd=work_dir, env=shell_environment(os.environ),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
    ) as proc:
        deadline = time.monotonic() + TIMEOUT_SEC
        output = bytearray()
        try:
            # 上限を超えた分は読み捨て、長い出力でメモリやディスクを使い切らないようにする。
            while (left := deadline - time.monotonic()) > 0 and select.select([proc.stdout], [], [], left)[0]:
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                output.extend(chunk[: OUTPUT_LIMIT + 1 - len(output)])
            else:
                raise subprocess.TimeoutExpired(proc.args[0], TIMEOUT_SEC)
            code = proc.wait(timeout=deadline - time.monotonic())
        except BaseException as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if isinstance(exc, subprocess.TimeoutExpired):
                return _result(f"{TIMEOUT_SEC} 秒で実行を中断しました。再実行前に作業場の状態を確認してください。", True)
            raise
    text = output[:OUTPUT_LIMIT].decode("utf-8", errors="replace")
    if len(output) > OUTPUT_LIMIT:
        text += "\n（以降の出力を省略）"
    return _result(f"終了コード {code}\n{text}", code != 0)


def run_command(command, work_dir, thread):
    rules = guard.load_rules(RULES)
    if not rules:
        return _result("ガードの規則がありません。", True)
    verdict, rule, reason = guard.decide(command, rules, thread)
    if rule is not None:
        approvals.log({"thread": thread, "verdict": verdict, "rule": rule.get("name", ""), "command": command[:2000]})
    if verdict not in ("allow", "approved"):
        return _result(reason, True)
    # 取り下げだけは、スレッドや承認記録を子プロセスに渡さずに処理する。
    if match := re.fullmatch(r"agent-approval --withdraw ([0-9a-f]{6}(?: [0-9a-f]{6})*)", command):
        ids = match[1].split()
        removed = approvals.withdraw(thread, ids)
        for item in removed:
            approvals.log({"thread": thread, "verdict": "withdrawn", "id": item["id"], "command": item["command"][:2000]})
        count = len(removed)
        return _result(f"このスレッドの承認依頼を {count} 件取り下げました。", count != len(ids))
    return _execute(command, work_dir)


def mcp_response(request, server, tools, call):
    if "id" not in request:
        return None
    response = {"jsonrpc": "2.0", "id": request["id"]}
    method = request.get("method")
    params = request.get("params") or {}
    if method == "initialize":
        version = params.get("protocolVersion")
        response["result"] = {
            "protocolVersion": version if version in ("2024-11-05", "2025-03-26", "2025-06-18") else "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": server, "version": "1.0"},
        }
    elif method == "ping":
        response["result"] = {}
    elif method == "tools/list":
        response["result"] = {"tools": tools}
    elif method == "tools/call":
        try:
            response["result"] = call(params.get("name"), params.get("arguments", {}))
        except ValueError as exc:
            response["error"] = {"code": -32602, "message": str(exc)}
    else:
        response["error"] = {"code": -32601, "message": "Method not found"}
    return response


def serve(handle):
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("params", {}), dict):
                response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
            else:
                response = handle(request)
        if response is not None:
            print(json.dumps(response, ensure_ascii=False), flush=True)


def handle(request, run):
    def call(name, args):
        if (name != TOOL["name"] or not isinstance(args, dict) or set(args) != {"command"}
                or not isinstance(args["command"], str) or not args["command"].strip() or "\0" in args["command"]):
            raise ValueError("run_command には文字列の command だけを指定してください。")
        try:
            return run(args["command"])
        except Exception:
            return _result("ガードの照合または作業場での実行に失敗しました。", True)

    return mcp_response(request, "research", [TOOL], call)


def main():
    thread = os.environ.get("AGENT_THREAD")
    if (len(sys.argv) != 2 or not thread or not os.environ.get("AGENT_SCOPE")
            or not (work_dir := Path(sys.argv[1])).is_absolute() or not work_dir.is_dir()):
        sys.exit("作業場のガード設定が不正です。")

    def run(command):
        return run_command(command, work_dir, thread)

    serve(lambda request: handle(request, run))


if __name__ == "__main__":
    main()
