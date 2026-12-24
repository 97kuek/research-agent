"""モデル向けの定型文を読み、プロトコルの定数と実行環境のパスを埋める。"""

import hashlib
import json
import os
import shlex
import tomllib
from pathlib import Path
from string import Template

from ...domain.watching import UNWATCH_DIRECTIVE
from .contracts import AGENTS_DIR, EXPERIMENT_DIR_ENV, EXPERIMENT_WRAPPER, LAB_SEMINAR_TEMPLATE, LEDGER_FILE, NEW_THREAD_FILE, PROMPTS_DIR


def common_instructions() -> str:
    """会話と定期実行で口調を共有し、この環境だけの補足を末尾に加える。"""
    configured = os.environ.get("AGENT_INSTRUCTIONS_FILE")
    if configured and (path := Path(configured).expanduser()).is_file():
        return path.read_text(encoding="utf-8")
    text = (PROMPTS_DIR / "assistant.md").read_text(encoding="utf-8")
    local = AGENTS_DIR / "prompts" / "assistant.local.md"
    if local.is_file():
        text = text.rstrip() + "\n\n" + local.read_text(encoding="utf-8")
    return text


def skill_files() -> dict[Path, str]:
    """指示と読み取り許可は同じ一覧から作る。スキルの本文は依頼ごとに必要なものだけ読む。"""
    root = AGENTS_DIR / "skills"
    files = {}
    for name, description in research["skills"].items():
        path = root / name / "SKILL.md"
        if path.is_file() and path.resolve() == path and path.parent.parent == root:
            files[path] = description
    return files


def executor_instructions(name: str) -> str:
    if name == "research":
        content = research["instructions"].replace("$report_format", experiments["report_format"])
    else:
        path = PROMPTS_DIR / name / "instructions.md"
        if not path.is_file():
            return ""
        content = path.read_text(encoding="utf-8")
    if "$research_skills" in content:
        content = content.replace("$research_skills", "\n".join(f"- {label}　`{file}`" for file, label in skill_files().items()))
    return content.replace("$lab_seminar_template", str(LAB_SEMINAR_TEMPLATE))


def _read(filename):
    with (PROMPTS_DIR / filename).open("rb") as source:
        return tomllib.load(source)


executor = _read("executor.toml")
research = executor["research"]
REVIEW_SKILL = (AGENTS_DIR / "skills" / "research-review" / "SKILL.md").read_text(encoding="utf-8")
workflow = executor["workflow"]
INLINE_HELP = "\n\n".join((workflow["jobs"], workflow["feedback"]))
OUTBOX_HINT = workflow["outbox_hint"]
PLAN_HINT = workflow["plan_hint"]
PLAN_TOOL = workflow["plan_tool"]
THREAD_BRIEF = workflow["thread_brief"]
RESTART_PROMPT = workflow["restart_prompt"]
WATCHING_HINT = Template(workflow["watching_hint"]).substitute(unwatch=UNWATCH_DIRECTIVE)
UNREAD_FAILED = workflow["unread_failed"]
MEMORY_HINT = workflow["memory_hint"]
HISTORY_HINT = workflow["history_hint"]


experiments = executor["experiments"]
EXPERIMENT_GUIDE = experiments["guide"]
EXPERIMENT_INSTRUCTIONS = Template(experiments["start_experiment"]).substitute(directory_env=EXPERIMENT_DIR_ENV, wrapper=shlex.quote(str(EXPERIMENT_WRAPPER)))
NEW_THREAD_HINT = Template(experiments["suggest_new_thread"]).substitute(directory_env=EXPERIMENT_DIR_ENV, thread_file=NEW_THREAD_FILE)
NEW_THREAD_PROMPT = experiments["start_new_thread"]
REPORT_PROMPT = Template(experiments["prepare_report"]).substitute(ledger=LEDGER_FILE, report_format=experiments["report_format"])
EXPERIMENT_COMMANDS_HINT = experiments["monitor_hint"]
TOOL_HELP = {
    "agent-help operations": workflow["tools"] + "\n" + workflow["diagnostics"],
    "agent-help jobs": workflow["jobs"] + "\n" + workflow["job_lookup"],
    "agent-help feedback": workflow["feedback"],
    "agent-help experiments": experiments["monitor_experiments"] + "\n" + NEW_THREAD_HINT,
}


approvals = executor["approvals"]
APPROVE_MESSAGE = approvals["request_approval"]
DENY_MESSAGE = approvals["deny_command"]
NO_THREAD_MESSAGE = approvals["missing_thread"]
APPROVED = approvals["approved"]
REJECTED = approvals["rejected"]
UNANSWERED_APPROVAL = approvals["continue_without_approval"]

TEMPLATE_VERSION = hashlib.sha256(json.dumps([executor, REVIEW_SKILL], sort_keys=True).encode()).hexdigest()
