"""1 ターンに必要な表示、作業場とスレッドの文脈を準備する。"""

import logging
from dataclasses import replace
from pathlib import Path

from slack_sdk import WebClient

from ...application.trace import fingerprint
from ...domain import watching
from ..settings import prompts
from ..settings.config import ALLOWED_USER_IDS, RUNTIME_DIR
from ..storage import approvals, experiments, memory, profiles, research, threadstate, workspace
from . import approval_messages, attachments, dashboard, handoff, replies, review
from .messages import parse_mention, strip_user_mentions, thread_root
from .plan import PlanReporter
from .status import StatusReporter

log = logging.getLogger(__name__)


class SlackConversation:
    def __init__(self, client: WebClient, event: dict, start_experiment_thread):
        self.event = event
        self.client = client
        self.start_experiment_thread = start_experiment_thread

    def status(self, request):
        return StatusReporter(self.client, request.channel, request.thread_ts)

    def plan(self, request):
        return PlanReporter(self.client, request.channel, request.thread_ts, request.key)

    def reply(self, request, text, seconds):
        if not request.report_key:
            threadstate.sending(request.key, request.ts)
        footer = replies.usage_footer(seconds, request.runs)
        if request.reply_file:
            dashboard.send(self.client, request.channel, request.thread_ts, f"{text}\n\n{footer}", request.reply_file)
            return
        blocks = ()
        if request.schedule_approval:
            blocks = (approval_messages.buttons(request.schedule_approval, can_approve=True, approve="builtin_approve",
                                                reject_action="builtin_reject", description="表示された予定の設定を変更します"),)
        elif request.review and not request.review.progress:
            blocks = review.choices(request.review, request.proposals)
        if request.report_key:
            if request.trace.failure_stage == "model" or not text.strip():
                code = experiments.load()[request.report_key].get("exit_code")
                outcome = "終了コードを確認できません" if code is None else f"終了コード {code}"
                text = f"実験の終了を検知しました（{outcome}）。結果の分析は完了していません。\n{text}".strip()
            experiments.stage_report(request.report_key, text, footer, blocks=blocks)
        replies.reply(self.client, request.channel, request.thread_ts, text, footer=footer, blocks=blocks, report_key=request.report_key)

    def deliver_files_and_approvals(self, request):
        approval_messages.post_new(self.client, request.channel, request.thread_ts, request.key, model=request.model, effort=request.profile.effort)
        replies.upload_outbox(self.client, request.channel, request.thread_ts, request.profile.outbox, report_key=request.report_key)

    def open_thread(self, request, title, brief):
        self.start_experiment_thread(self.client, request.channel, request.thread_ts, request.user, request.model, title, brief)

    def collect(self, request, saved_attachments):
        """依頼とスレッドの前の投稿の添付を集め、依頼にその説明を足す。saved_attachments は再起動の続きで記録から戻した添付。"""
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
            known = (*threadstate.get(request.key).get("attachment_paths", ()), *(str(path) for path, _ in saved_attachments))
            if found := attachments.earlier_posts(self.client, request.channel, request.thread_ts, request.ts, new_session, known_paths=known):
                request.add_prompt(attachments.describe_earlier_posts(found))
                saved.extend(file for _, files in found for file in files)
        return tuple(dict.fromkeys([*saved_attachments, *saved]))

    def prepare(self, request, files):
        """outbox・好みの記憶・assistant の機能の指示をプロファイルに足し、実験の監視フォルダを返す。"""
        outbox = workspace.outbox_dir(request.profile.work_dir, request.thread_ts)
        profile = profiles.allow_edit(request.profile, outbox)
        # 作業場の絶対パス、利用者の好みを足す前の共通指示を版にする。
        request.trace.prompt_version = fingerprint(profile.prompt + "\n" + prompts.TEMPLATE_VERSION)
        fixed = [profile.prompt]
        if profile.builtin_tools is None:
            # 確定した実験の終了報告には元の監視先と再実行禁止を直接渡す。
            if not (request.report and request.report_key):
                fixed.append(prompts.EXPERIMENT_GUIDE if profile.is_research and profile.guard else prompts.EXPERIMENT_INSTRUCTIONS)
            fixed.append(prompts.PLAN_HINT + prompts.PLAN_TOOL[request.target.backend])
        if profile.is_research and not request.report:
            fixed.append(prompts.REVIEW_HINT)
        instructions = "\n\n".join(fixed)
        memory_file = memory.location(RUNTIME_DIR, request.channel, profile.work_dir) if profile.builtin_tools is None else None
        request.profile = replace(profile, outbox=outbox, prompt=instructions, memory_file=memory_file, attachments=files)
        # ガードのあるチャンネルでは、スレッドを 1 つの作業の単位として進める
        if request.profile.guard and not request.resumed:
            request.add_prompt(thread_brief(self.client, request.channel, request.thread_ts, request.key))
        return outbox / experiments.DIRECTORY / request.channel / (request.experiment_ts or request.ts)

    def restore_history(self, request):
        # 実行先の切り替え時に渡した差分も含め、同じ履歴から一度だけ組み直す。
        if not handoff.transcript(self.client, request) and request.profile.is_research:
            request.add_prompt(prompts.workflow["handoff_missing"])

    def add_context(self, request, files):
        """順番が来てから足す文脈。監視していなかった投稿を渡せたかを返す（渡せたら、返信のあとで既読にする）。"""
        key = request.key
        if request.profile.memory_file:
            request.add_instructions(memory.instructions(request.profile.memory_file))
        # スレッドごとに異なる保存先は、共通指示の後ろに置いてキャッシュ可能な先頭を保つ。
        if request.profile.builtin_tools is None:
            request.add_instructions(prompts.OUTBOX_HINT.format(dir=request.profile.outbox))
        state = threadstate.get(key)
        known = state.get("attachment_paths", [])
        paths = list(dict.fromkeys([*known, *(str(path) for path, _ in files)]))
        if paths != known:
            threadstate.update(key, attachment_paths=paths)
        request.profile = replace(request.profile, attachment_access=tuple(Path(path) for path in paths))
        renew = False
        if request.profile.is_research and request.user:
            try:
                request.notes = research.Notes(request.profile, request.channel, request.user).conversation_context()
                if any(request.notes.values()):
                    renew = _can_renew(request, state)
            except (OSError, ValueError):
                log.warning("could not read research notes")
                request.add_prompt(prompts.research["unavailable"])
        unread_included = False
        if unread_from := watching.unread_from(state, request.ts):
            try:
                if unread := attachments.unread(self.client, request.channel, request.thread_ts, unread_from, request.ts):
                    request.add_prompt(unread)
                unread_included = True
            except Exception as error:
                log.warning("could not read unwatched posts in %s (%s)", key, type(error).__name__)
                request.add_prompt(prompts.UNREAD_FAILED)
        needed, since = (True, None) if renew else request.session.handoff
        if needed:
            if handoff.transcript(self.client, request, since):
                request.renew_session = renew
            elif request.profile.is_research:
                request.add_prompt(prompts.workflow["handoff_missing"])
        if request.report_key:
            origin = request.report_key.rsplit(":", 1)[-1]
            source = request.profile.outbox / experiments.DIRECTORY / request.channel / origin
            request.add_prompt(f"今回の実験 ID は {request.report_key}。元の監視フォルダは `{source}`。"
                               "結果はここにある manifest.json、metrics.json、run.log などから必要なものだけ確認する。")
        elif not request.report:
            request.prompt += _feature_hints(request)
        if request.trace.interaction == "unclassified":
            request.add_instructions(prompts.workflow["interaction_hint"])
        return unread_included


def _can_renew(request, state):
    if request.resumed or request.report or request.approval:
        return False
    if not request.session.renewal_due:
        return False
    tasks = (state.get("plan") or {}).get("tasks", {})
    if any(task["status"] != "completed" for task in tasks.values()) or approvals.pending(request.key):
        return False
    return not any(key.startswith(request.key + ":") and not record.get("notified")
                   for key, record in experiments.load().items())


def _feature_hints(request):
    hints = [prompts.WATCHING_HINT]
    if request.profile.guard:
        hints.append(prompts.EXPERIMENT_COMMANDS_HINT)
    if names := experiments.thread_experiments(request.channel, request.thread_ts):
        hints.append(prompts.NEW_THREAD_HINT.format(names="、".join(f"「{name}」" for name in names[:5])))
    return "".join("\n\n" + hint for hint in hints)


def thread_brief(client: WebClient, channel: str, thread_ts: str, key: str) -> str:
    """スレッドの題と URL。最初に取得した値を threadstate に残して使い回す。"""
    brief = threadstate.get(key).get("brief")
    if not brief:
        try:
            root = thread_root(client, channel, thread_ts)
        except Exception:
            log.warning("could not read the first message of %s:%s", channel, thread_ts)
            return prompts.THREAD_BRIEF.format(title="分からない", url="分からない", thread_ts=thread_ts)
        # ほかの人が立てたスレッドの本文は、モデルに渡さない
        text = root.get("text", "") if root.get("user") in ALLOWED_USER_IDS else ""
        text = parse_mention(text)[2] if text.lstrip().startswith("<@") else strip_user_mentions(text)
        brief = {"title": (text.splitlines() or [""])[0][:100], "url": replies.permalink(client, channel, thread_ts)}
        threadstate.update(key, brief=brief)
    return prompts.THREAD_BRIEF.format(title=brief["title"] or "分からない", url=brief["url"] or "分からない", thread_ts=thread_ts)
