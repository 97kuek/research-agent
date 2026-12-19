"""依頼の順序、記録、実行、返信を進める。入出力は入口から受け取る。"""

import logging
import threading
import time
import weakref
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, replace
from pathlib import Path

from ..domain.profile import Attachment
from ..domain.review import REVIEW_DIRECTIVE
from ..domain.watching import split_directive
from .ports import Conversation, ModelResult, SessionNotFound, TurnServices
from .request import Request
from .usage import RunUsage

log = logging.getLogger(__name__)

_locks: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()
_locks_guard = threading.Lock()


def thread_lock(key: str) -> threading.Lock:
    """最後の利用者が離れたスレッドは、ロックを保持し続けない。"""
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def run(request: Request, chat: Conversation, services: TurnServices, saved_attachments: Sequence[Attachment], cleanup: ExitStack) -> bool:
    key = request.key
    received = request.received_at
    question = request.prompt
    status = chat.status(request)

    # 空いていれば添付の準備より先にステータスを出す。順番待ちなら、復旧用の記録を作ってから待つ
    started = _take_turn(key, status, received, cleanup, wait=False)
    request.session = services.sessions.for_turn(key, request.target, request.ts)
    files = chat.collect(request, saved_attachments)
    job_dir = chat.prepare(request, files)
    record = services.threads.record_turn(
        key, request.ts, user=request.user, prompt=request.prompt, model=request.model, effort=request.profile.effort,
        resumed=request.resumed, attachments=[(str(path), mime) for path, mime in files], reaction_ts=request.reaction_ts,
        workspace=str(request.profile.work_dir.resolve()), profile=request.profile.name, approval=request.approval,
        job_dir=str(job_dir), experiment_ts=request.experiment_ts, target=asdict(request.target),
        thread_reply=request.thread_reply, report=request.report, report_key=request.report_key,
    )
    with record, ExitStack() as stack:
        request.trace.advance("queue")
        if not started:
            _take_turn(key, status, received, stack, wait=True)
            # 順番待ちの間に直前の依頼がセッションを更新している。
            request.session = services.sessions.for_turn(key, request.target, request.ts)
        request.trace.advance("context")
        # 監視を止める判断を待つあいだに届いた返信は、メモとして残し、再開したときに渡す
        if request.thread_reply and services.watching.paused(key, request.ts):
            status.stop()
            request.trace.outcome = "skipped"
            return False
        if not request.resumed and not request.report and request.user:
            if request.approval:
                request.trace.interaction = request.approval
            elif request.reaction_ts:
                continuation = request.thread_reply or request.session.id or request.session.handoff[0]
                request.trace.interaction = "unclassified" if continuation else "initial"
                if question.strip():
                    services.tools.prepare(request)
        unread_included = chat.add_context(request, files)
        plan = chat.plan(request)
        plan.start()
        request.trace.advance("model")
        result = _run_model(request, chat, services, job_dir, plan.on_event, received)
        if not result.failed:
            # ツール用の返答にも計測タグが付いた場合、引数や報告文に混ぜない。
            result = replace(result, text=request.trace.strip_interaction(result.text))
        if result.failed:
            request.trace.failure_stage = "model"
        elif (answer := services.tools.answer(request, result.text.strip(), question)) is not None:
            # 読み取った投稿や予定の本文から、スレッドの監視を止めることはできない。
            if split_directive(answer.text)[1]:
                request.trace.failure_stage = "tool"
                result = ModelResult("ツールの結果に監視を止める指示が含まれていたため、回答を保留しました。", failed=True)
            else:
                result = answer
        elif request.profile.is_research and request.user and not request.report and result.text.strip() == REVIEW_DIRECTIVE:
            result = _review(request, services, question)
            if result.failed:
                request.trace.failure_stage = "review"
        completed = _deliver(request, chat, services, result, status, plan, job_dir, unread_included, received)
        if completed:
            request.trace.outcome = "success"
        return completed


def _take_turn(key, status, received, stack, *, wait):
    """スレッドの順番を取り、ステータスを出し始める。wait=False で空いていなければ False。返すときの後始末は stack に積む。"""
    lock = thread_lock(key)
    if not lock.acquire(blocking=wait):
        return False
    stack.callback(lock.release)
    stack.callback(status.stop)
    status.start(received)
    return True


def _run_model(request: Request, chat: Conversation, services: TurnServices, job_dir: Path, listener: Callable[[dict], None], received: float) -> ModelResult:
    """スレッドのセッションで CLI を動かし、実行結果を返す。セッション ID は分かったらすぐに残す。"""
    key, model = request.key, request.model
    first_event = True

    def remember(session: str | None) -> None:
        nonlocal saved_session
        if session and session != saved_session:
            services.sessions.save(key, session, request.target)
            saved_session = session

    def on_event(event):
        nonlocal first_event
        if first_event:
            log.info("turn latency model=%s first_cli_event_ms=%d", model, (time.monotonic() - received) * 1000)
            first_event = False
        # assistant が途中で止まっても同じセッションで続けられるよう、すぐに残す
        remember(event.get("session_id"))
        listener(event)

    def execute(session_id: str | None) -> ModelResult:
        usage = RunUsage(request.target.label, request.profile.effort)
        request.runs.append(usage)

        def collect(event):
            usage.observe(event)
            if event.get("type") != "usage":
                on_event(event)

        started = time.monotonic()
        usage.failed = True
        try:
            output = services.run_model(request, session_id, collect, job_dir)
            usage.failed = output.failed
            usage.failure_kind = output.failure_kind
            return output
        finally:
            usage.duration_ms = round((time.monotonic() - started) * 1000)

    try:
        saved_session = request.session.id
        resume = None if request.renew_session else saved_session
        log.info("turn latency model=%s cli_start_ms=%d", model, (time.monotonic() - received) * 1000)
        try:
            result = execute(resume)
        except SessionNotFound:
            # 作業場を動かすと、前のセッションは見つからなくなる
            log.warning("session %s not found in %s; starting a new one", resume, request.profile.work_dir)
            request.trace.retries += 1
            if resume:
                chat.restore_history(request)
            result = execute(None)
        remember(result.session_id)
    except Exception:
        log.exception("agent run failed (model=%s)", model)
        return ModelResult("実行エラーが発生しました。サーバーのログを確認してください。", failed=True)
    return result


def _review(request: Request, services: TurnServices, question: str) -> ModelResult:
    """手動と実験終了時に同じ振り返りを使う。失敗しても元の実験報告は届ける。"""
    request.trace.advance("review")
    usage = RunUsage(request.target.label, None, role="reviewer")
    started = time.monotonic()
    try:
        services.review(request, question, usage.observe)
        return ModelResult("" if request.review else "台帳から新たに記録できる知見はありませんでした。")
    except Exception as error:
        usage.record_failure(error)
        log.warning("research review failed (%s)", type(error).__name__)
        return ModelResult("研究の振り返りを完了できませんでした。", failed=True)
    finally:
        usage.duration_ms = round((time.monotonic() - started) * 1000)
        if usage.started or usage.failed:
            request.runs.append(usage)


def _report(request: Request, services: TurnServices, job_dir: Path, materials: str) -> str:
    reporter = RunUsage(request.target.label, None, role="reporter")

    def write():
        started = time.monotonic()
        try:
            if request.report:
                return services.write_report(job_dir, materials, request.target, reporter.observe, request.report_key)
            if request.review:
                return services.write_review(request.review, request.target, reporter.observe)
            return materials
        finally:
            reporter.duration_ms = round((time.monotonic() - started) * 1000)

    try:
        if request.report and request.report_key and request.profile.auto_review and request.profile.is_research and request.user:
            # 報告役は確定した材料を読み、振り返り役は台帳から研究メモを更新する。
            # 重なる時間は review に含め、各役の所要時間は runs に残す。
            with ThreadPoolExecutor(max_workers=1) as pool:
                written = pool.submit(write)
                _review(request, services, "")
                request.trace.advance("reporter")
                return written.result()
        request.trace.advance("reporter")
        return write()
    finally:
        if reporter.started:
            request.runs.append(reporter)


def _deliver(request, chat, services, output: ModelResult, status, plan, job_dir, unread_included, received):
    """返信と、そのあとに出すもの（承認の依頼・添付・新しいスレッド）を届ける。届けられたら True。"""
    channel, thread_ts, key = request.channel, request.thread_ts, request.key
    result, is_error = output.text, output.failed
    unwatch = False
    if not is_error:
        if unread_included:
            services.watching.mark_read(key)
        # 返信を見てすぐに書かれたメモにも反応しないよう、投稿する前に止める
        result, unwatch = split_directive(result)
        if unwatch:
            services.watching.pause(key, request.ts)
    if not is_error and (request.report or request.review):
        result = _report(request, services, job_dir, result)
    request.trace.advance("delivery")
    approval_ids = None
    approval_pending = True
    try:
        # 返信より先に、承認を待っていることを段取りに添える
        approval_ids = tuple(item["id"] for item in services.pending(key))
        request.trace.pending = len(approval_ids) + int(request.schedule_approval is not None)
        approval_pending = bool(request.trace.pending)
        plan.finish(approval_pending, failed=is_error)
    except Exception:
        log.exception("failed to finish the plan")
    status.stop(approval_pending)
    services.experiments.watch(channel=channel, thread_ts=thread_ts, ts=request.experiment_ts or request.ts,
                               user=request.user, folder=job_dir, approval_ids=approval_ids)
    try:
        if result or not unwatch or request.report_key:
            seconds = int(time.monotonic() - received)
            chat.reply(request, result, seconds)
        log.info("turn latency model=%s reply_posted_ms=%d", request.model, (time.monotonic() - received) * 1000)
        chat.deliver_files_and_approvals(request)
        if request.report_key:
            services.confirm_report(request.report_key)
        if not is_error and (new_thread := services.experiments.new_thread_request(job_dir)):
            chat.open_thread(request, *new_thread)
        # 返信までのやりとりは、この実行先のセッションに入っている
        if not (request.renew_session and is_error):
            tokens = next((run.tokens for run in reversed(request.runs) if run.role == "assistant"), None)
            services.sessions.mark_seen(key, request.target, f"{time.time():.6f}",
                                        notes=None if is_error else request.notes,
                                        new_tokens=tokens.input + tokens.output if tokens and request.profile.is_research else 0)
        return not is_error
    except Exception:
        request.trace.failure_stage = "delivery"
        log.exception("failed to post reply")
        status.stop()
        return False
