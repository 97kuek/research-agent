"""モデル向けの定型文を読み、プロトコルの定数と実行環境のパスを埋める。"""

import hashlib
import json
import os
import shlex
import tomllib
from pathlib import Path
from string import Template

from ..domain.review import REVIEW_DIRECTIVE
from ..domain.watching import UNWATCH_DIRECTIVE
from .contracts import AGENTS_DIR, EXPERIMENT_DIR_ENV, EXPERIMENT_WRAPPER, LAB_SEMINAR_TEMPLATE, LEDGER_FILE, NEW_THREAD_FILE, PLAN_MIN_STEPS, PROMPTS_DIR, REPORT_MATERIALS_FILE


def common_instructions() -> str:
    """実行役と報告役で口調を共有し、この環境だけの補足を末尾に加える。"""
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


def requested_skills(question: str) -> dict[str, str]:
    """依頼に合う手順だけを、読み取りを許可した一覧から取得する。"""
    selected = {}
    for path in skill_files():
        name = path.parent.name
        if any(word in question for word in research["skill_keywords"].get(name, ())):
            selected[name] = path.read_text(encoding="utf-8")
    return selected


def executor_instructions(name: str) -> str:
    if name == "research":
        content = research["instructions"]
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
reviewer = _read("reviewer.toml")
reporter = _read("reporter.toml")
REVIEW_HINT = Template(research["hint"]).substitute(directive=REVIEW_DIRECTIVE)
workflow = executor["workflow"]
STATUS_HINT = workflow["status_hint"]
OUTBOX_HINT = workflow["outbox_hint"]
PLAN_HINT = Template(workflow["plan_hint"]).substitute(min_steps=PLAN_MIN_STEPS)
PLAN_TOOL = workflow["plan_tool"]
THREAD_BRIEF = workflow["thread_brief"]
RESTART_PROMPT = workflow["restart_prompt"]
WATCHING_HINT = Template(workflow["watching_hint"]).substitute(unwatch=UNWATCH_DIRECTIVE)
UNREAD_FAILED = workflow["unread_failed"]
MEMORY_HINT = workflow["memory_hint"]
HISTORY_HINT = workflow["history_hint"]


experiments = executor["experiments"]
EXPERIMENT_INSTRUCTIONS = Template(experiments["start_experiment"]).substitute(directory_env=EXPERIMENT_DIR_ENV, wrapper=shlex.quote(str(EXPERIMENT_WRAPPER)))
NEW_THREAD_HINT = Template(experiments["suggest_new_thread"]).substitute(directory_env=EXPERIMENT_DIR_ENV, thread_file=NEW_THREAD_FILE)
NEW_THREAD_PROMPT = experiments["start_new_thread"]
REPORT_PROMPT = Template(experiments["prepare_report"]).substitute(directory_env=EXPERIMENT_DIR_ENV, materials_file=REPORT_MATERIALS_FILE, ledger=LEDGER_FILE)
REPORTER_INSTRUCTIONS = reporter["instructions"]
REPORTER_PROMPT = reporter["request"]
EXPERIMENT_COMMANDS_HINT = experiments["monitor_experiments"]


approvals = executor["approvals"]
APPROVE_MESSAGE = approvals["request_approval"]
DENY_MESSAGE = approvals["deny_command"]
NO_THREAD_MESSAGE = approvals["missing_thread"]
APPROVED = approvals["approved"]
REJECTED = approvals["rejected"]
UNANSWERED_APPROVAL = approvals["continue_without_approval"]

TEMPLATE_VERSION = hashlib.sha256(json.dumps([executor, reviewer, reporter], sort_keys=True).encode()).hexdigest()
