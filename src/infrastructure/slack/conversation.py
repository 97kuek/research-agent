"""1 ターンに必要な表示、作業場とスレッドの文脈を準備する。"""

import logging
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from slack_sdk import WebClient

from ...application.trace import fingerprint
from ...domain import watching
from ..settings import prompts
from ..settings.config import ALLOWED_USER_IDS, RUNTIME_DIR
from ..storage import approvals, experiments, memory, profiles, research, threadstate, workspace
from . import approval_messages, attachments, handoff, overview, replies, review
from .messages import cited_experiments, parse_mention, strip_user_mentions, thread_root
from .plan import PlanReporter
from .status import StatusReporter

log = logging.getLogger(__name__)


class SlackConversation:
    def __init__(self, client: WebClient, event: dict, start_experiment_thread):
        self.event = event
        self._state = {}
        self.client = client
        self.start_experiment_thread = start_experiment_thread

    def acknowledge(self, request):
        if request.approval and (shown := self.event.get("approval_message")):
            approval_messages.acknowledge(self.client, request.channel, request.key, shown, request.approval)

    def status(self, request):
        return StatusReporter(self.client, request.channel, request.thread_ts)

    def plan(self, request):
        return PlanReporter(self.client, request.channel, request.thread_ts, request.key, saved=self._state.get("plan", {}))

    def reply(self, request, text, seconds):
        if not request.report_key:
            threadstate.sending(request.key, request.ts)
        footer = replies.usage_footer(seconds, request.runs)
        blocks = tuple(request.reply_blocks or ())
        if request.schedule_approval:
            blocks = (approval_messages.buttons(request.schedule_approval, can_approve=True, approve="builtin_approve",
                                                reject_action="builtin_reject", description="表示された予定の設定を変更します"),)
        elif request.review and not request.review.progress:
            blocks = review.choices(request.review, request.proposals)
        if request.profile.is_research:
            if request.report_key:
                sources = (request.report_key,) if request.report_verified else ()
            elif request.review:
                sources = request.review.sources
            else:
                sources = cited_experiments(text)
            blocks += overview.evidence_button(request.channel, request.profile.work_dir, sources)
        if request.report_key:
            if request.trace.failure_stage == "model" or not text.strip():
                text = f"{experiments.report_outcome(request.report_key)}結果の分析は完了していません。\n{text}".strip()
            workspace.stage_files(request.profile.outbox, request.report_key, verified=request.report_verified)
            experiments.stage_report(request.report_key, text, footer, blocks=blocks, verified=request.report_verified, basis=request.report_basis)
            replies.deliver_report(self.client, request.report_key)
            return
        replies.reply(self.client, request.channel, request.thread_ts, text, footer=footer, blocks=blocks)

    def deliver_files_and_approvals(self, request, *, check_approvals):
        # 表示する操作か古いボタンがあるときは、送信中の承認・取り下げも反映する。
        if request.report_key:
            return
        if not request.report and (check_approvals or self._state.get("approval_messages")):
            approval_messages.post_new(self.client, request.channel, request.thread_ts, request.key, model=request.model, effort=request.profile.effort)
        replies.upload_outbox(self.client, request.channel, request.thread_ts, request.profile.outbox)

    def open_thread(self, request, title, brief):
        self.start_experiment_thread(self.client, request.channel, request.thread_ts, request.user, request.model, title, brief)

    def collect(self, request, saved_attachments):
        """依頼とスレッドの前の投稿の添付を集め、依頼にその説明を足す。saved_attachments は再起動の続きで記録から戻した添付。"""
        if request.report:
            # 終了報告は監視フォルダを使う。会話の画像や資料は再入力しない。
            return ()
        saved = attachments.download(self.event)
        if missing := len(self.event.get("files") or []) - len(saved):
            request.add_prompt(f"今回の添付のうち {missing} 件を取得できませんでした。容量上限、外部リンク、閲覧権限を確認するよう依頼者に伝えてください。未取得の内容は推測しないでください。")
        if any(path.suffix.lower() in attachments.OFFICE_SUFFIXES for path, _ in saved):
            request.add_prompt("PDF に変換できなかった Office ファイルは原本です。読めない部分は明示してください。")
        if saved:
            request.prompt = "\n\n".join([request.prompt or prompts.workflow["attachments_only"], attachments.describe(saved)])
        # セッションがまだなければ、assistant を呼ぶ前に書いた文も全部渡す。再起動の続きでは、元の依頼の記録に入っている
        if self.event.get("thread_ts"):
            new_session = not request.resumed and not request.session.id
            state = threadstate.get(request.key)
            unread = watching.unread_from(state, request.ts)
            handover, since = request.session.handoff
            # 継続中は今回の添付と保存済みの権限で足りる。以前の添付は初回・引き継ぎ・未読回収で補う。
            if request.session.seen and request.session.id and not (handover or unread or request.session.renewal_due):
                return tuple(dict.fromkeys([*saved_attachments, *saved]))
            known = (*state.get("attachment_paths", ()), *(str(path) for path, _ in saved_attachments))
            after = None if new_session or request.session.renewal_due else (since if handover else unread)
            if unread and after:
                after = min(unread, after, key=Decimal)
            if found := attachments.earlier_posts(self.client, request.channel, request.thread_ts, request.ts, new_session,
                                                   known_paths=known, after_ts=after):
                previous = [file for _, files in found for file in files]
                if request.session.handoff[0]:
                    # 本文は引き継ぎで渡す。添付の保存先と読み取り権限は別途必要。
                    if previous:
                        request.add_prompt(attachments.describe(previous))
                else:
                    request.add_prompt(attachments.describe_earlier_posts(found))
                saved.extend(previous)
        return tuple(dict.fromkeys([*saved_attachments, *saved]))

    def prepare(self, request, files):
        """outbox・好みの記憶・assistant の機能の指示をプロファイルに足し、実験の監視フォルダを返す。"""
        outbox = workspace.outbox_dir(request.profile.work_dir, request.thread_ts)
        profile = profiles.allow_edit(request.profile, outbox)
        # 作業場の絶対パス、利用者の好みを足す前の共通指示を版にする。
        request.trace.prompt_version = fingerprint(profile.prompt + "\n" + prompts.TEMPLATE_VERSION)
        fixed = [profile.prompt]
        memory_file = None
        if profile.builtin_tools is None and not request.report:
            memory_file = memory.location(RUNTIME_DIR, request.channel, profile.work_dir)
            fixed.append(prompts.EXPERIMENT_GUIDE if profile.is_research and profile.guard else prompts.EXPERIMENT_INSTRUCTIONS)
            if not profile.guard:
                fixed.append(prompts.NEW_THREAD_HINT)
            fixed.append(prompts.PLAN_HINT + prompts.PLAN_TOOL[request.target.backend])
            fixed.append(prompts.MEMORY_HINT)
        if not request.report and profile.guard:
            fixed.extend((prompts.WATCHING_HINT, prompts.EXPERIMENT_COMMANDS_HINT))
        instructions = "\n\n".join(fixed)
        request.profile = replace(profile, outbox=outbox, prompt=instructions, memory_file=memory_file, attachments=files)
        return outbox / experiments.DIRECTORY / request.channel / (request.experiment_ts or request.ts)

    def _add_brief(self, request):
        root = self.event if self.event.get("ts") == request.thread_ts and "text" in self.event else None
        request.add_prompt(thread_brief(self.client, request.channel, request.thread_ts, request.key, root=root, state=self._state))

    def restore_history(self, request):
        if request.profile.guard and not request.report and not (request.resumed or request.session.handoff[0]):
            self._add_brief(request)
        # 実行先の切り替え時に渡した差分も含め、同じ履歴から一度だけ組み直す。
        if not handoff.transcript(self.client, request) and request.profile.is_research:
            request.add_prompt(prompts.workflow["handoff_missing"])

    def add_context(self, request, files, state):
        """順番が来てから足す文脈。監視していなかった投稿を渡せたかを返す（渡せたら、返信のあとで既読にする）。"""
        key = request.key
        if request.report and request.profile.is_research:
            # 報告には参考情報だけを渡し、編集用のフックには保存先を渡さない。
            path = memory.location(RUNTIME_DIR, request.channel, request.profile.work_dir)
            if preferences := memory.instructions(path):
                request.add_prompt(preferences)
        elif request.profile.memory_file and (preferences := memory.instructions(request.profile.memory_file)):
            request.add_instructions(preferences)
        # スレッドごとに異なる保存先は、共通指示の後ろに置いてキャッシュ可能な先頭を保つ。
        if request.profile.builtin_tools is None:
            request.add_instructions(prompts.OUTBOX_HINT.format(dir=request.profile.outbox))
        self._state = state
        known = state.get("attachment_paths", [])
        paths = list(dict.fromkeys([*known, *(str(path) for path, _ in files)]))
        if paths != known:
            threadstate.update(key, attachment_paths=paths)
        request.profile = replace(request.profile, attachment_access=tuple(Path(path) for path in paths))
        try:
            request.notes = research.execution_notes(request.profile, request.channel, request.user)
        except (OSError, ValueError):
            log.warning("could not read research notes")
            request.add_prompt(prompts.research["unavailable"])
        renew = bool(request.notes and any(request.notes.values())) and _can_renew(request, state)
        unread_included = False
        if not request.report and (unread_from := watching.unread_from(state, request.ts)):
            try:
                if unread := attachments.unread(self.client, request.channel, request.thread_ts, unread_from, request.ts):
                    request.add_prompt(unread)
                unread_included = True
            except Exception as error:
                log.warning("could not read unwatched posts in %s (%s)", key, type(error).__name__)
                request.add_prompt(prompts.UNREAD_FAILED)
        needed, since = (True, None) if request.report or renew else request.session.handoff
        if request.profile.guard and not request.report and (needed or not request.session.id or request.resumed):
            self._add_brief(request)
        if needed:
            if handoff.transcript(self.client, request, since):
                request.renew_session = renew
            elif request.profile.is_research:
                request.add_prompt(prompts.workflow["handoff_missing"])
        if request.report_key:
            origin = request.report_key.rsplit(":", 1)[-1]
            source = request.profile.outbox / experiments.DIRECTORY / request.channel / origin
            request.add_prompt(f"実験 ID {request.report_key} の監視フォルダは `{source}`。")
        elif not request.report and not request.profile.guard:
            request.prompt += "\n\n" + prompts.WATCHING_HINT
        return unread_included


def _can_renew(request, state):
    if request.resumed or request.report or request.approval:
        return False
    if not request.session.renewal_due:
        return False
    plan = state.get("plan") or {}
    if (plan.get("tasks") and plan.get("title") != PlanReporter.REMAINING) or approvals.pending(request.key):
        return False
    return not any(key.startswith(request.key + ":") and not record.get("notified")
                   for key, record in experiments.load().items())


def thread_brief(client: WebClient, channel: str, thread_ts: str, key: str, *, root=None, state=None) -> str:
    """最初の題を使う。投稿へのリンクは実験記録などで必要なときだけ取得する。"""
    brief = (state if state is not None else threadstate.get(key)).get("brief")
    if not brief:
        try:
            root = root or thread_root(client, channel, thread_ts)
        except Exception:
            log.warning("could not read the first message of %s:%s", channel, thread_ts)
            return prompts.THREAD_BRIEF.format(title="分からない", thread_ts=thread_ts)
        # ほかの人が立てたスレッドの本文は、モデルに渡さない
        text = root.get("text", "") if root.get("user") in ALLOWED_USER_IDS else ""
        text = parse_mention(text)[2] if text.lstrip().startswith("<@") else strip_user_mentions(text)
        brief = {"title": (text.splitlines() or [""])[0][:100]}
        threadstate.update(key, brief=brief)
    return prompts.THREAD_BRIEF.format(title=brief["title"] or "分からない", thread_ts=thread_ts)
