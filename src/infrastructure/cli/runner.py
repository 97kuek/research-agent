"""依頼で決定したモデルの実行と、報告役への引き渡し。"""

import json
import logging
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from ...application.ports import ModelResult
from ...application.request import Request
from ...application.trace import run_record
from ...application.usage import measure_run
from ...domain.models import Model
from ...domain.profile import Profile
from ...domain.review import UnverifiedMeasurement
from ...domain.verification import grounded
from ..settings import prompts
from ..settings.config import TIMEOUT_MESSAGE, TIMEOUT_SEC
from ..settings.contracts import EXPERIMENT_DIR_ENV
from ..settings.models import catalog
from ..storage import experiments, research, sessions, traces
from .claude import run_claude, write_without_tools
from .codex import run_codex

log = logging.getLogger(__name__)


def run(request: Request, resume: str | None, on_event: Callable[[dict], None], job_dir: Path) -> ModelResult:
    env = {"AGENT_THREAD": request.key, EXPERIMENT_DIR_ENV: str(job_dir), "AGENT_USER": request.user or "",
           "AGENT_APPROVAL_DIR": str(request.profile.work_dir.resolve())}
    # 再開に失敗して新規で試す場合にも、この時点で渡す範囲を決め直す。
    if request.trace.retries:
        request.trace.session = "recovered"
    elif request.renew_session:
        request.trace.session = "renewed"
    else:
        request.trace.session = "continued" if resume else "new"
    prompt = request.prompt
    if request.history:
        prompt = request.history + "\n\n" + prompts.workflow["current_request"] + "\n" + prompt
    if request.notes is not None:
        notes = sessions.notes_to_send(request.session, None if request.resumed else resume, request.notes)
        if not resume:
            notes = research.initial_notes(request.profile, notes)
        text = research.prompt_context(notes) if notes else ""
        # 全文を送る場合は計測にも同じ文字列を使う。削除の通知はメモ本文に数えない。
        if any(request.notes.values()):
            full = text if notes == request.notes else research.prompt_context(request.notes)
            request.trace.notes_full_chars = len(full)
        request.trace.notes_sent_chars = len(text)
        if text:
            prompt += "\n\n" + text
    return _execute(request.target, prompt, resume, request.model, request.profile, on_event, env)


@contextmanager
def measure(target: Model, role: str, effort: str | None = None, *, request: Request | None = None):
    """会話中の呼び出しは依頼にまとめ、定期実行は単独で記録する。"""
    try:
        with measure_run(target.label, role, effort, runs=request.runs if request else None) as usage:
            yield usage
    finally:
        if request is None:
            try:
                traces.append({"schema": 1, "background": True, "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
                               "outcome": "failed" if usage.failed else "success", "runs": [run_record(usage, target)]})
            except Exception as error:
                log.warning("could not record background usage (%s)", type(error).__name__)


def run_scheduled(prompt: str, model: str, profile: Profile) -> ModelResult:
    """定期実行に会話のセッション、承認、監視フォルダを引き継がない。"""
    if not profile.target:
        raise ValueError("モデルが未指定です")
    with measure(profile.target, "scheduled", profile.effort) as usage:
        result = _execute(profile.target, prompt, None, model, profile, usage.observe, {"AGENT_THREAD": ""})
        usage.failed, usage.failure_kind = result.failed, result.failure_kind
        return result


def _execute(target: Model, prompt: str, resume: str | None, model: str, profile: Profile, on_event: Callable[[dict], None], env: dict[str, str]) -> ModelResult:
    runner = {"claude": run_claude, "codex": run_codex}[target.backend]
    try:
        return runner(prompt, resume, model, profile, on_event, env)
    except FileNotFoundError:
        return ModelResult(f"{target.backend} を起動できません。管理者に CLI と作業場の確認を依頼してください。", failed=True)
    except subprocess.TimeoutExpired:
        log.warning("%s timed out after %d s", model, TIMEOUT_SEC)
        return ModelResult(TIMEOUT_MESSAGE.format(hours=TIMEOUT_SEC // 3600), failed=True)


def check_report(job_dir: Path, text: str, key: str) -> str:
    """実行役の最終回答を元の実験と照合する。旧セッションの合図は配信しない。"""
    if not text.strip() or text.strip() == "材料を書いた":
        return ""
    try:
        source = research.report_source(job_dir, key, text)
        if not grounded(text, {key: source}):
            raise UnverifiedMeasurement("未確認の数値")
    except (OSError, ValueError) as error:
        log.warning("report held (%s)", type(error).__name__)
        outcome = experiments.report_outcome(key) if research.report_target(job_dir, key) else ""
        return outcome + "台帳や測定結果と照合できないため、結論を保留します。"
    return text


def write_weekly(evidence: dict, fallback: str) -> str:
    """報告役には会話や実験名を含まない週次集計だけを渡す。"""
    prompt = prompts.reporter["weekly"].format(materials=json.dumps(evidence, ensure_ascii=False))
    instructions = prompts.common_instructions() + "\n\n" + prompts.REPORTER_INSTRUCTIONS
    target = catalog.reporter()
    with measure(target, "reporter") as usage:
        try:
            if text := _read_only(prompt, instructions, target, usage.observe):
                return text
        except Exception as error:
            log.warning("the reporter failed (%s)", type(error).__name__)
        usage.observe({"type": "report_failed"})
        return fallback


def review(prompt: str, target: Model, on_event: Callable[[dict], None]) -> str:
    """会話を引き継がず、作業場から離れて渡された根拠だけを読む。"""
    return _read_only(prompt, prompts.reviewer["instructions"], target, on_event)


def interpret(target: Model, question: str, data: object, instructions: str, *, request: Request | None = None) -> str:
    """取得したデータを同じモデルに一度だけ渡す。作業場や他の操作へのアクセスは与えない。"""
    prompt = json.dumps({"question": question, "data": data}, ensure_ascii=False)
    with measure(target, "tool", request=request) as usage:
        result = _read_only(prompt, instructions, target, usage.observe).strip()
        if not result:
            raise ValueError("ツールの結果を解釈できませんでした")
        return result


def _read_only(prompt: str, instructions: str, target: Model, on_event: Callable[[dict], None]) -> str:
    if target.backend == "claude":
        return write_without_tools(prompt, instructions, target.id, on_event=on_event) or ""
    with tempfile.TemporaryDirectory() as folder:
        profile = Profile("review", instructions, '{"permissions":{"deny":["Edit","Write","Bash"]}}',
                          Path(folder), target=target, builtin_tools=(), toolset="local")
        result = run_codex(prompt, None, target.id, profile, on_event, timeout=600, ephemeral=True)
        if result.failed:
            on_event({"type": "model_failed", "failure_kind": result.failure_kind})
            return ""
        return result.text.strip()
