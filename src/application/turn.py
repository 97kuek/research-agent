"""依頼の順序、記録、実行、返信を進める。入出力は入口から受け取る。"""

import logging
import threading
import time
import weakref
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import asdict, replace
from pathlib import Path

from ..domain.profile import Attachment
from ..domain.review import REVIEW_DIRECTIVE, InvalidReviewSource, ReviewConflict, UnverifiedMeasurement
from ..domain.watching import paused, split_directive, strip_legacy_tag
from .ports import Conversation, ModelResult, SessionNotFound, TurnServices
from .request import Request
from .usage import measure_run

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
        resumed=request.resumed, attachments=[(str(path), mime) for path, mime in files],
        workspace=str(request.profile.work_dir.resolve()), profile=request.profile.name, approval=request.approval,
        job_dir=str(job_dir), experiment_ts=request.experiment_ts, target=asdict(request.target),
        thread_reply=request.thread_reply, report=request.report, report_key=request.report_key,
    )
    with record as state, ExitStack() as stack:
        # 履歴回収は受付済みの投稿を飛ばす。先に復旧用の記録を確定する。
        chat.acknowledge(request)
        request.trace.advance("queue")
        if not started:
            _take_turn(key, status, received, stack, wait=True)
            # 順番待ちの間はセッション・監視・添付・進捗が変わり得る。
            state = services.threads.get(key)
            request.session = services.sessions.for_turn(key, request.target, request.ts)
        request.trace.advance("context")
        # 監視を止める判断を待つあいだに届いた返信は、メモとして残し、再開したときに渡す
        if request.thread_reply and paused(state, request.ts):
            status.stop()
            request.trace.outcome = "skipped"
            return False
        if not request.resumed and not request.report and request.user:
            if request.approval:
                request.trace.interaction = request.approval
            elif request.user_message:
                continuation = request.thread_reply or request.session.id or request.session.handoff[0]
                request.trace.interaction = "followup" if continuation else "initial"
                if question.strip():
                    services.tools.prepare(request)
        unread_included = chat.add_context(request, files, state)
        plan = chat.plan(request)
        plan.start()
        request.trace.advance("model")
        result = _run_model(request, chat, services, job_dir, plan.on_event, received)
        if not result.failed:
            result = replace(result, text=strip_legacy_tag(result.text))
        if result.failed:
            request.trace.failure_stage = "model"
        elif (answer := services.tools.answer(request, result.text.strip(), question)) is not None:
            # 読み取った投稿や予定の本文から、スレッドの監視を止めることはできない。
            if split_directive(answer.text)[1]:
                request.trace.failure_stage = "tool"
                result = ModelResult("ツールの結果に監視を止める指示が含まれていたため、回答を保留しました。", failed=True)
            else:
                result = answer
        elif REVIEW_DIRECTIVE in result.text:
            prefix, _, payload = result.text.partition(REVIEW_DIRECTIVE)
            if prefix.strip() or not request.profile.is_research or not request.user or request.report:
                result = ModelResult("振り返りの形式または対象を確認できませんでした。", failed=True)
            else:
                result = _review(request, services, payload.strip())
            if result.failed:
                request.trace.failure_stage = "review"
        completed = _deliver(request, chat, services, result, status, plan, job_dir, unread_included, received)
        if completed and request.trace.failure_stage is None:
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
    """会話のセッション ID はすぐに保存する。自動報告では会話を再開・上書きしない。"""
    key, model = request.key, request.model
    first_event = True

    def remember(session: str | None) -> None:
        nonlocal saved_session
        if not request.report and session and session != saved_session:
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
        def collect(event):
            usage.observe(event)
            if event.get("type") != "usage":
                on_event(event)

        with measure_run(request.target.label, "assistant", request.profile.effort, runs=request.runs) as usage:
            output = services.run_model(request, session_id, collect, job_dir)
            usage.failed, usage.failure_kind = output.failed, output.failure_kind
            return output

    try:
        saved_session = request.session.id
        resume = None if request.report or request.renew_session else saved_session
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


def _review(request: Request, services: TurnServices, text: str) -> ModelResult:
    """この応答を照合して保存する。非公開の候補や制御用の文字列は投稿しない。"""
    request.trace.advance("review")
    try:
        services.review(request, text)
        return ModelResult(request.review.summary if request.review else "今回の振り返りで新しく残す内容はありませんでした。")
    except Exception as error:
        log.warning("research review failed (%s)", type(error).__name__)
        if isinstance(error, ReviewConflict):
            reason = "振り返りに使った資料が最新版か確認できませんでした。"
        elif isinstance(error, InvalidReviewSource):
            reason = "引用した実験が今回の記録に見つかりませんでした。"
        elif isinstance(error, UnverifiedMeasurement):
            reason = "振り返りの数値が実験記録や測定結果と合っているか確認できませんでした。"
        else:
            reason = "振り返りを途中で中断しました。原因はまだ分かりません。"
        return ModelResult(reason + "このスレッドで「実験は再実行せず、最新の記録から分かったことをまとめて」と頼めます。", failed=True)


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
        if unwatch and not request.report:
            services.watching.pause(key, request.ts)
    if not is_error and request.report_key:
        request.trace.advance("reporter")
        checked = services.check_report(job_dir, result, request.report_key, request)
        request.report_verified = bool(checked and checked == result)
        # 保留の通知は配信済みにするが、報告の照合は失敗として数える。
        if not request.report_verified:
            request.trace.failure_stage = "reporter"
        elif request.profile.auto_review and request.profile.is_research and request.user:
            _review(request, services, checked)
        result = checked
    request.trace.advance("delivery")
    approval_ids = None
    approval_pending = True
    try:
        # 返信より先に、承認を待っていることを段取りに添える
        pending = [] if request.report else services.pending(key)
        approval_ids = tuple(item["id"] for item in pending if item.get("experiment_dir") in (None, str(job_dir)))
        request.trace.pending = len(pending) + int(request.schedule_approval is not None)
        approval_pending = bool(request.trace.pending)
        plan.finish(approval_pending, failed=is_error)
    except Exception:
        log.exception("failed to finish the plan")
    status.stop(approval_pending)
    if not request.report:
        services.experiments.watch(channel=channel, thread_ts=thread_ts, ts=request.experiment_ts or request.ts,
                                   user=request.user, folder=job_dir, approval_ids=approval_ids)
    try:
        if result or not unwatch or request.report_key:
            seconds = int(time.monotonic() - received)
            chat.reply(request, result, seconds)
        log.info("turn latency model=%s reply_posted_ms=%d", request.model, (time.monotonic() - received) * 1000)
        chat.deliver_files_and_approvals(request, check_approvals=approval_pending)
        if request.report_key:
            services.confirm_report(request.report_key)
        if not is_error and not request.report and (new_thread := services.experiments.new_thread_request(job_dir)):
            chat.open_thread(request, *new_thread)
        # 返信までのやりとりは、この実行先のセッションに入っている
        if not request.report and not (request.renew_session and is_error):
            services.sessions.mark_seen(key, request.target, f"{time.time():.6f}", notes=None if is_error else request.notes)
        return not is_error
    except Exception:
        request.trace.failure_stage = "delivery"
        log.exception("failed to post reply")
        status.stop()
        return False
