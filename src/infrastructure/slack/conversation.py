"""1 ターンに必要な表示、作業場とスレッドの文脈を準備する。"""

import logging
from dataclasses import replace
from pathlib import Path

from slack_sdk import WebClient

from ...application.trace import fingerprint
from ..settings import prompts
from ..settings.config import ALLOWED_USER_IDS, EFFORT_PATTERN, RUNTIME_DIR
from ..storage import approvals, experiments, memory, profiles, research, sessions, threadstate, watching, workspace
from . import approval_messages, attachments, dashboard, handoff, replies, research_history, review
from .messages import strip_user_mentions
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
        return PlanReporter(self.client, request.channel, request.thread_ts, request.key,
                            requester={"user": request.user, "ts": request.ts})

    def reply(self, request, text, seconds):
        footer = replies.usage_footer(seconds, request.runs)
        if request.reply_file:
            dashboard.send(self.client, request.channel, request.thread_ts, f"{text}\n\n{footer}", request.reply_file)
            return
        blocks = ()
        if request.review and not request.review.progress:
            blocks = review.choices(request.review, request.proposals)
        if request.report_key:
            if request.trace.failure_stage == "model" or not text.strip():
                code = experiments.load()[request.report_key].get("exit_code")
                outcome = "終了コードを確認できません" if code is None else f"終了コード {code}"
                text = f"実験の終了を検知しました（{outcome}）。結果の分析は完了していません。\n{text}".strip()
            experiments.stage_report(request.report_key, text, footer, blocks=blocks)
        replies.reply(self.client, request.channel, request.thread_ts, text, footer=footer, blocks=blocks)

    def deliver_files_and_approvals(self, request):
        approval_messages.post_new(self.client, request.channel, request.thread_ts, request.key, model=request.model, effort=request.profile.effort)
        replies.upload_outbox(self.client, request.channel, request.thread_ts, request.profile.outbox)

    def open_thread(self, request, title, brief):
        self.start_experiment_thread(self.client, request.channel, request.thread_ts, request.user, request.model, title, brief)

    def collect(self, request, saved_attachments):
        """依頼とスレッドの前の投稿の添付を集め、依頼にその説明を足す。saved_attachments は再起動の続きで記録から戻した添付。"""
        saved = attachments.download(self.event)
        if saved:
            request.prompt = "\n\n".join([request.prompt or prompts.workflow["attachments_only"], attachments.describe(saved)])
        # セッションがまだなければ、assistant を呼ぶ前に書いた文も全部渡す。再起動の続きでは、元の依頼の記録に入っている
        if self.event.get("thread_ts"):
            new_session = not request.resumed and not sessions.get(request.key, request.target)
            known = (*threadstate.get(request.key).get("attachment_paths", ()), *(str(path) for path, _ in saved_attachments))
            if found := attachments.earlier_posts(self.client, request.channel, request.thread_ts, request.ts, new_session, known_paths=known):
                request.add_prompt(attachments.describe_earlier_posts(found))
                saved.extend(file for _, files in found for file in files)
        return tuple(dict.fromkeys([*saved_attachments, *saved]))

    def prepare(self, request, files):
        """outbox・好みの記憶・assistant の機能の指示をプロファイルに足し、実験の監視フォルダを返す。"""
        outbox = workspace.outbox_dir(request.profile.work_dir, request.thread_ts)
        profile = profiles.allow_edit(request.profile, outbox)
        # 作業場の絶対パス、利用者の好み、検索結果を足す前の共通指示を版にする。
        request.trace.prompt_version = fingerprint(profile.prompt + "\n" + prompts.TEMPLATE_VERSION)
        fixed = [profile.prompt]
        if profile.builtin_tools is None:
            fixed.extend((prompts.EXPERIMENT_INSTRUCTIONS, prompts.PLAN_HINT + prompts.PLAN_TOOL[request.target.backend]))
        if profile.is_research and not request.report:
            fixed.append(prompts.REVIEW_HINT)
        if profile.research_history:
            fixed.append(prompts.HISTORY_HINT)
        instructions = "\n\n".join(fixed)
        memory_file = memory.location(RUNTIME_DIR, request.channel, profile.work_dir) if profile.builtin_tools is None else None
        request.profile = replace(profile, outbox=outbox, prompt=instructions, memory_file=memory_file, attachments=files)
        # ガードのあるチャンネルでは、スレッドを 1 つの作業の単位として進める
        if request.profile.guard and not request.resumed:
            request.add_prompt(thread_brief(self.client, request.channel, request.thread_ts, request.key))
        return outbox / experiments.DIRECTORY / request.channel / (request.experiment_ts or request.ts)

    def restore_history(self, request):
        # 実行先の切り替え時に渡した差分も含め、同じ履歴から一度だけ組み直す。
        history = handoff.transcript(self.client, request.channel, request.thread_ts, None, request.ts)
        request.history = history or request.history

    def add_context(self, request, files, history_query):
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
                request.notes = research.Notes(request.profile, request.channel, request.user).request_context()
                if any(request.notes.values()):
                    renew = _can_renew(request, state)
            except (OSError, ValueError):
                log.warning("could not read research notes")
        if history_query and request.profile.research_history:
            found = research_history.retrieve(self.client, request.channel, request.thread_ts, request.ts, history_query, ALLOWED_USER_IDS,
                                              self.event.get("action_token"), trace=request.trace)
            if found:
                request.add_prompt(found)
        unread_included = False
        if unread_from := watching.unread_from(key, request.ts):
            try:
                if unread := attachments.unread(self.client, request.channel, request.thread_ts, unread_from, request.ts):
                    request.add_prompt(unread)
                unread_included = True
            except Exception as error:
                log.warning("could not read unwatched posts in %s (%s)", key, type(error).__name__)
                request.add_prompt(prompts.UNREAD_FAILED)
        needed, since = (True, None) if renew else sessions.handoff_since(key, request.target)
        if needed and (transcript := handoff.transcript(self.client, request.channel, request.thread_ts, since, request.ts)):
            # 履歴を取得できなければ既存のセッションを継続する。
            request.renew_session = renew
            request.history = transcript
        request.prompt += _feature_hints(request)
        return unread_included


def _can_renew(request, state):
    if request.resumed or request.report or request.approval or request.cancel_plan_completion:
        return False
    if not sessions.renewal_due(request.key, request.target, request.ts):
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
            root = client.conversations_replies(channel=channel, ts=thread_ts, limit=1)["messages"][0]
        except Exception:
            log.warning("could not read the first message of %s:%s", channel, thread_ts)
            return prompts.THREAD_BRIEF.format(title="分からない", url="分からない", thread_ts=thread_ts)
        # ほかの人が立てたスレッドの本文は、モデルに渡さない
        text = root.get("text", "") if root.get("user") in ALLOWED_USER_IDS else ""
        text = EFFORT_PATTERN.sub("", strip_user_mentions(text)).strip()
        brief = {"title": (text.splitlines() or [""])[0][:100], "url": replies.permalink(client, channel, thread_ts)}
        threadstate.update(key, brief=brief)
    return prompts.THREAD_BRIEF.format(title=brief["title"] or "分からない", url=brief["url"] or "分からない", thread_ts=thread_ts)
