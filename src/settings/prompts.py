"""モデル向けの定型文を読み、プロトコルの定数と実行環境のパスを埋める。"""

import hashlib
import json
import shlex
import tomllib
from string import Template

from ..domain.review import REVIEW_DIRECTIVE
from ..domain.watching import UNWATCH_DIRECTIVE
from .contracts import EXPERIMENT_DIR_ENV, EXPERIMENT_WRAPPER, LEDGER_FILE, NEW_THREAD_FILE, PLAN_MIN_STEPS, PROMPTS_DIR, REPORT_MATERIALS_FILE


def _read(filename):
    with (PROMPTS_DIR / filename).open("rb") as source:
        return tomllib.load(source)


review = _read("review.toml")
REVIEW_HINT = Template(review["hint"]).substitute(directive=REVIEW_DIRECTIVE)
workflow = _read("workflow.toml")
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


experiments = _read("experiments.toml")
EXPERIMENT_INSTRUCTIONS = Template(experiments["start_experiment"]).substitute(directory_env=EXPERIMENT_DIR_ENV, wrapper=shlex.quote(str(EXPERIMENT_WRAPPER)))
NEW_THREAD_HINT = Template(experiments["suggest_new_thread"]).substitute(directory_env=EXPERIMENT_DIR_ENV, thread_file=NEW_THREAD_FILE)
NEW_THREAD_PROMPT = experiments["start_new_thread"]
REPORT_PROMPT = Template(experiments["prepare_report"]).substitute(directory_env=EXPERIMENT_DIR_ENV, materials_file=REPORT_MATERIALS_FILE, ledger=LEDGER_FILE)
REPORTER_INSTRUCTIONS = experiments["report_writer_role"]
REPORTER_PROMPT = experiments["write_report"]
EXPERIMENT_COMMANDS_HINT = experiments["monitor_experiments"]


approvals = _read("approvals.toml")
APPROVE_MESSAGE = approvals["request_approval"]
DENY_MESSAGE = approvals["deny_command"]
NO_THREAD_MESSAGE = approvals["missing_thread"]
APPROVED = approvals["approved"]
REJECTED = approvals["rejected"]
UNANSWERED_APPROVAL = approvals["continue_without_approval"]

TEMPLATE_VERSION = hashlib.sha256(json.dumps([workflow, experiments, approvals, review], sort_keys=True).encode()).hexdigest()
