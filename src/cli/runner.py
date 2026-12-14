"""依頼で決定したモデルの実行と、報告役への引き渡し。"""

import logging
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from ..application.ports import ModelResult
from ..application.request import Request
from ..domain.models import REPORTER_MODEL, Model
from ..domain.profile import Profile
from ..settings import prompts
from ..settings.config import ASSISTANT_INSTRUCTIONS, PLAN_ENV, TIMEOUT_MESSAGE, TIMEOUT_SEC
from ..settings.contracts import EXPERIMENT_DIR_ENV, REPORT_MATERIALS_FILE
from ..settings.models import catalog
from .claude import run_claude, write_without_tools
from .codex import run_codex

log = logging.getLogger(__name__)


def run(request: Request, resume: str | None, on_event: Callable[[dict], None], job_dir: Path) -> ModelResult:
    runner = {"claude": run_claude, "codex": run_codex}[request.target.backend]
    env = {"AGENT_THREAD": request.key, EXPERIMENT_DIR_ENV: str(job_dir), **PLAN_ENV}
    try:
        return runner(request.prompt, resume, request.model, request.profile, on_event, env)
    except subprocess.TimeoutExpired:
        log.warning("%s timed out after %d s", request.model, TIMEOUT_SEC)
        return ModelResult(TIMEOUT_MESSAGE.format(hours=TIMEOUT_SEC // 3600), failed=True)


def write_report(job_dir, result, model_id=None, on_event=None):
    """作業役が材料を書いていれば、コードを見ない報告役に Slack の報告文を書かせる。

    作業役はコードの細部を知っているせいで、実装の言葉や造語が混ざり、考察も増えやすい。結果だけを見る報告役に書かせて読みやすくする。
    数値の正しさと次のアクションは作業役の材料が決め、報告役は言い換えるだけにする。図は作業役が outbox に置き、返信のあとに添付される。
    材料がなければ作業役の返答を、報告役が書けなければ材料をそのまま出す。
    """
    try:
        materials = (job_dir / REPORT_MATERIALS_FILE).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return result
    if not materials:
        return result
    try:
        system_prompt = ASSISTANT_INSTRUCTIONS.read_text(encoding="utf-8") + "\n\n" + prompts.REPORTER_INSTRUCTIONS
        written = write_without_tools(prompts.REPORTER_PROMPT.format(materials=materials), system_prompt, model_id or catalog.current()[REPORTER_MODEL].id, on_event=on_event)
    except Exception:
        log.exception("the reporter failed")
        written = None
    if not written and on_event:
        on_event({"type": "report_failed"})
    return written or materials


def review(prompt: str, target: Model, on_event: Callable[[dict], None]) -> str:
    """会話を引き継がず、作業場から離れて渡された根拠だけを読む。"""
    instructions = prompts.review["instructions"]
    if target.backend == "claude":
        return write_without_tools(prompt, instructions, target.id, on_event=on_event) or ""
    with tempfile.TemporaryDirectory() as folder:
        profile = Profile("review", instructions, '{"permissions":{"deny":["Edit","Write","Bash"]}}',
                          Path(folder), target=target, builtin_tools=(), toolset="local")
        result = run_codex(prompt, None, target.id, profile, on_event, timeout=600, ephemeral=True)
        return "" if result.failed else result.text
