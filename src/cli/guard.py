"""ガード。Claude Code の PreToolUse フックとして、Bash の実行前に呼ばれる。

コマンドの全文（ssh で送る中身も含む）を、プロファイルの guard.toml の規則（正規表現）で上から順に調べ、
最初に当たった規則で決める。
- deny: 実行させない。理由を Claude に返す
- approve: このスレッドで利用者が承認したコマンドだけ通す。承認がなければ承認待ちに積み、
  承認を求めてターンを終えるよう Claude に返す（assistant が承認の案内をスレッドに出す）。
  その操作をせずに済ませるなら、Claude が承認の依頼を取り下げる（agent-approval。取り下げたものは出さない）
どれにも当たらなければ何も返さない（Bash は permissions で許可しているので、そのまま実行される）。
文字列で調べるので、スクリプトの中で何をするかまでは見ない。防ぎたいのは操作の誤りで、悪意ではない。
ただし、cat・tee でファイルに書くだけのヒアドキュメントの本文はデータなので調べない（strip_data_heredocs）。
grep や ls のような読むだけのコマンドの引数（検索語やパス）も、承認を待つ規則では調べない（strip_read_only_args）。
assistant の実験ラッパー（bin/agent-experiment）で包んだ起動は、experiment = true の規則（裏での実行・GPU・長い待ち）では調べない
（strip_experiment_launches）。assistant が終了を監視し、agent-stop-experiment で止められるため。ほかの規則は中身も調べる。
実行させない規則（鍵の読み出しなど）は、experiment = true でなければ引数も含めて調べる。

使い方: python -m research_agent.cli.guard <guard.toml>。標準入力にフックの JSON、環境変数 AGENT_THREAD にスレッド。
"""

import json
import os
import re
import shlex
import sys
import tomllib
from pathlib import Path

from ..domain import commands
from ..settings.contracts import EXPERIMENT_WRAPPER
from ..storage import approvals
from . import experiment_commands

ACTIONS = {"deny", "approve"}


def load_rules(path: str | Path) -> list[dict]:
    rules = tomllib.loads(Path(path).read_text()).get("rule", [])
    for rule in rules:
        if rule.get("action") not in ACTIONS or not rule.get("pattern") or not rule.get("reason"):
            raise ValueError(f"guard rule needs action (deny/approve), pattern and reason: {rule}")
        re.compile(rule["pattern"])
    return rules


def decide(command: str, rules: list[dict], thread: str) -> tuple[str, dict | None, str | None]:
    """(判定, 当たった規則, Claude に返す理由) を返す。判定は allow・approved・pending・deny。"""
    from ..settings import prompts

    rule = commands.match(command, rules, str(EXPERIMENT_WRAPPER))
    if rule is None:
        return "allow", None, None
    if rule["action"] == "deny":
        return "deny", rule, prompts.DENY_MESSAGE.format(reason=rule["reason"])
    if not thread:
        return "deny", rule, prompts.NO_THREAD_MESSAGE.format(reason=rule["reason"])
    if approvals.consume(thread, command):
        return "approved", rule, None
    request_id = approvals.request(thread, command, rule["reason"])
    return "pending", rule, prompts.APPROVE_MESSAGE.format(reason=rule["reason"], id=request_id)


def _decide_and_log(command, guard_file, thread):
    verdict, rule, reason = decide(command, load_rules(guard_file), thread)
    if rule is not None:
        approvals.log_decision({"thread": thread, "verdict": verdict, "rule": rule.get("name", ""), "command": command[:2000]})
    return reason


def deny_output(reason: str) -> dict:
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
    }}


def answer_output(message: str) -> dict:
    """assistant のツールの結果を固定の printf で CLI に返す。"""
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "allow",
        "updatedInput": {"command": f"printf '%s\\n' {shlex.quote(message)}"},
    }}


def pre_tool_use(event: dict, guard_file: str | Path | None, thread: str, memory_file: Path | None = None) -> dict | None:
    if event.get("tool_name") != "Bash":
        return None
    from ..settings import prompts
    from ..storage import memory

    command = event.get("tool_input", {}).get("command", "")
    private = approvals.RUNTIME_DIR / memory.DIRECTORY
    if str(private) in command or f"runtime/{memory.DIRECTORY}" in command:
        return deny_output(prompts.approvals["protect_memory"])
    if memory_file:
        try:
            if message := memory.answer(command, memory_file):
                return answer_output(message)
        except ValueError:
            return deny_output(prompts.approvals["memory_usage"])
        except OSError:
            return deny_output(prompts.approvals["memory_error"])
    if guard_file and (reason := _decide_and_log(command, guard_file, thread)):
        return deny_output(reason)
    # 実験の一覧と停止は、ガードのあるスレッドでだけ扱う
    if guard_file and thread and (message := experiment_commands.answer(command, thread)):
        return answer_output(message)
    return None


def main() -> None:
    event = json.load(sys.stdin)
    rules = sys.argv[1] or None
    memory_file = Path(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2] else None
    if output := pre_tool_use(event, rules, os.environ.get("AGENT_THREAD", ""), memory_file):
        print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # PreToolUse は終了コード 2 で操作を止める。定型文や規則を読めない場合も対象。
        print("操作の承認設定を読み取れませんでした。", file=sys.stderr)
        sys.exit(2)
