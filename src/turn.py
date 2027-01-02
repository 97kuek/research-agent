"""Slack の依頼1件から、両 CLI で共通の入力と、再開・配信に必要な記録を作る。"""

import json
import logging
import time
from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from . import approvals, attachments, config, controls, experiments, feedback, memory, model_updates, notion
from . import onboarding, profiles, prompts, replies, request_tools, review_card, sessions, threadstate, workspace
from . import experiment_run, memory_ui, nightly_changes, pending_actions, slack_reader, weekly_report
from .config import MODELS
from .prompts import interactive, render
from .usage import thread_usage

log = logging.getLogger(__name__)


def thread_settings(defaults, profile, selected):
    """管理者の承認とスレッドの明示指定のうち、最後に保存した設定を使う。"""
    if selected.get("model"):
        return selected["model"], selected.get("effort") or profile.effort
    model, effort = defaults
    return model, selected.get("effort") or effort


class Turn:
    """受付時に実行範囲を固定し、スレッドの順番が来てから会話とメモリーを取り込む。"""

    def __init__(self, client, event, allowed, profile, selected, model, effort, *, feedback_mode,
                 approval, saved):
        self.client = client
        self.event = event
        self.allowed = allowed
        self.owner = event.get("user")
        self.channel = event["channel"]
        self.ts = event["ts"]
        self.thread = event.get("thread_ts") or self.ts
        self.key = sessions.thread_key(self.channel, self.thread)
        self.feedback = feedback_mode
        self.approval_ids = [item["id"] for item in approval]
        self.resumed = saved is not None

        # 先頭3項目で過去の添付と親投稿の参照範囲を、全体で会話の再開範囲を照合する。
        # target は作業場、プロファイル、外部共有、設定と guard.toml の内容を含む。
        self.target = controls.scope(profile)
        self.members = replies.members(allowed)
        self.base_scope = [str(profile.work_dir.resolve()), profile.guard, self.target, self.members]
        self.use_notion = not feedback_mode and not profile.external and notion.supported(profile, self.channel)
        self.linked = notion.connection(self.owner) if self.use_notion else None
        self.scope = self._session_scope(self.owner, self.linked)
        self.use_memory = (not feedback_mode and not approval and not profile.external and memory.enabled()
                           and (profile.research or self.channel == config.ADMIN_CHANNEL_ID) and self.owner in allowed)

        # 予定に引き継ぐのは今回の明示指定だけ。会話の既定値を補う前に残す。
        self.schedule_selection = (saved or {}).get("schedule_selection") or (model, effort)
        self.defaults = model_updates.defaults_for(self.channel, profile, register=True)
        if feedback_mode:
            # 提案を話し合ったスレッドの一時指定は、管理者が始める修正に持ち込まない。
            model, effort, self.resume = feedback.session(*self.defaults)
        else:
            default_model, default_effort = thread_settings(self.defaults, profile, selected)
            model, effort = model or default_model, effort or default_effort
        self.model = model
        self.provider = MODELS[model]["provider"]
        self.profile = replace(profile, effort=effort)
        self.approval_scope = self._operation_scope(self.scope, model)
        self.env = {"AGENT_THREAD": self.key, "AGENT_SCOPE": self.approval_scope, "AGENT_OWNER": self.owner or ""}

    def _session_scope(self, user, connection):
        return [*self.base_scope, [user, connection]] if connection else self.base_scope

    def _operation_scope(self, scope, model):
        # モデル名が同じでも、実際のモデル ID や許可設定が変われば再承認する。
        return json.dumps([*scope, model, MODELS[model]["id"], self.target])

    def _scope_for(self, user):
        """別の人から質問が届いても、本人の接続に紐づく承認を取り消さない。"""
        if user == self.owner:
            return self.approval_scope
        connection = notion.connection(user) if self.use_notion else None
        return self._operation_scope(self._session_scope(user, connection), self.model)

    def can_share(self):
        if (self.owner and self.owner not in self.allowed) or replies.members(self.allowed) != self.members:
            return False
        try:
            return replies.destination(self.client, self.channel, self.owner, self.linked, self.target,
                                       refs=self.memories.refs)
        except Exception as exc:
            log.warning("reply destination unconfirmed (%s)", type(exc).__name__)
            return False

    def prepare_message(self, prompt, selected, *, automatic, saved):
        """ロックを待つ前に自分の添付を取得する。再開時も履歴を取り込むタイミングを保つ。"""
        self.request = prompt
        self.parent = {}
        self.followups = list(saved.get("followups", ()))
        self.saved_memory = saved.get("memory")
        self.latest = self.followups[-1] if self.followups else self.ts
        defer = self.ts != self.thread and (self.use_memory or bool(automatic and selected.get("turns")))
        self.deferred_history = saved.get("deferred_history", defer)
        self.prompt, self.files, self.complete = attachments.prepare(
            self.client, self.event, prompt, state=selected, scope=self.scope, saved_files=saved.get("files", ()),
            include_history=not (self.feedback or self.resumed or self.use_memory or self.deferred_history), parent=self.parent,
        )
        if self.feedback:
            profile = feedback.profile(self.profile)
            self.outbox = None
        else:
            profile = controls.improved(self.profile, self.channel)
            # 再起動から同じ依頼を再開するときだけ、作成済みの資料を引き継ぐ。
            self.outbox = workspace.outbox_dir(profile.work_dir, f"reply-{self.channel}-{self.ts}")
            profile = profiles.with_outbox(profile, self.outbox)
        settings = render("model_settings", default=MODELS[self.defaults[0]]["id"], default_effort=self.defaults[1],
                          model=MODELS[self.model]["id"], effort=profile.effort)
        self.profile = replace(profile, turn_hint="\n".join(filter(None, (profile.turn_hint, settings))))

    def record(self, automatic):
        """再開する前に必要な値だけ保存する。メモリーとセッションはロック取得後に照合する。"""
        return dict(user=self.owner, prompt=self.prompt, model=self.model, effort=self.profile.effort,
                    schedule_selection=self.schedule_selection, deferred_history=self.deferred_history,
                    automatic=automatic, resumed=self.resumed, approved=bool(self.approval_ids),
                    scope=self.scope, target=self.target, files=list(map(str, self.files)), complete=self.complete,
                    followups=self.followups)

    def prepare_context(self, current, directory, thread_brief):
        """先の依頼で変わった履歴、メモリー、実験の記録を実行直前に照合する。"""
        self.directory = directory
        if self.deferred_history:
            self.prompt, prior, complete = attachments.prepare(
                self.client, {**self.event, "files": []}, self.prompt, state=current, scope=self.scope, parent=self.parent)
            self.files = list(dict.fromkeys([*self.files, *prior]))
            self.complete = self.complete and complete
        if self.use_memory:
            self.memories = memory.prepare(self.client, self.owner, self.channel, self.target, interactive=True)
            self.profile = self.memories.profile(self.profile)
        else:
            self.memories = memory.Context(self.channel, self.owner, self.target)
        if self.saved_memory:
            self._recover_drafts()
        threadstate.remember_memory(self.key, self.ts, self.memories.refs)
        self.memories.followups.extend(self.followups)
        self.tools, self.rows = {}, {}
        self.extra = ""
        self.pending = {}
        self.review = self.after = None
        if self.feedback:
            return
        run = current.get("experiment")
        self._prepare_tools(current, run)
        self._prepare_session(current)
        self._add_context(current, run, thread_brief)
        if not self.approval_ids:
            commands = approvals.pending(self.key, scope_for=self._scope_for)
            self.pending = {item["id"]: item["command"] for item in commands if item["owner"] == self.owner}
            if self.pending:
                self.extra += "\n\n" + render("pending_review", commands=json.dumps(self.pending, ensure_ascii=False))

    def _recover_drafts(self):
        """中断前に読み取った設定も、添付を送る直前まで照合する。"""
        try:
            memory.check(self.client, self.owner, self.channel, self.target, self.saved_memory)
        except Exception as exc:
            log.warning("holding interrupted attachments (%s)", type(exc).__name__)
            # 保留に失敗した場合は古い資料を送らず、再開自体を止める。
            for path in workspace.unsent(self.outbox):
                workspace.archive(path, sent=False)
            if memory.personal_request(self.saved_memory):
                # 版が失効しても、依頼文や回答には個人設定が含まれ得る。
                self.memories.refs.update(team=self.saved_memory["team"], settings=[])
            return
        current = self.memories.refs
        for key, value in self.saved_memory.items():
            if key == "personal":
                styles = current.setdefault(key, [])
                styles.extend(ref for ref in value if ref not in styles)
            else:
                current[key] = value

    def _prepare_tools(self, current, run):
        if self.approval_ids or self.owner not in self.allowed:
            return
        self.tools, self.rows = controls.prepare(
            self.directory, self.owner, self.channel, self.thread, self.target, memories=self.memories, defaults=self.defaults,
            mentions_only=current.get("mentions_only", False), research=self.profile.research,
            experiments=self.profile.experiments, notion_access=bool(self.linked) if self.use_notion else None,
            external=self.profile.external, paper=experiments.can_publish(run, self.owner, self.channel, self.target),
        )
        self.profile = replace(self.profile, request_dir=self.directory,
                               prompt=self.profile.prompt + "\n\n" + interactive(self.tools))

    def reader(self, guide_reads):
        if not self.tools.get("activity"):
            return nullcontext()
        return serve_tools(
            self.client, self.channel, self.owner, self.allowed, self.target, self.directory, self.tools, self.env,
            connection=self.linked, memories=self.memories, request_ts=self.ts, guide_reads=guide_reads,
            pending_scope=lambda selected: self._operation_scope(self.scope, selected or self.defaults[0]),
        )

    def _prepare_session(self, current):
        previous = current.get("context", {})
        if self.tools.get("research"):
            self.review = review_card.question_for(current, self.owner, self.ts, self.target)
        same_scope = previous.get("scope") == self.scope
        last = previous.get("last_ts")
        if same_scope and last and Decimal(self.ts) < Decimal(last):
            self.after = last
            self.prompt = render("late_request") + "\n" + self.prompt
        prior_review = same_scope and any(
            threadstate.personal_review(row, self.owner, self.target) for row in previous.get("exchanges", []))
        scope = self.memories.session_scope(self.scope)
        self.resume, self.cli_scope = sessions.for_turn(
            self.key, self.provider, scope, self.owner, self.target,
            review=self.review and not self.review.get("shared"), prior_review=prior_review,
        )
        if self.profile.transient:
            sessions.detach(self.key, self.provider)
            self.resume = None

    def _add_context(self, current, run, thread_brief):
        previous = current.get("context", {})
        if self.profile.guard and (not previous or previous.get("scope", [])[:3] == self.scope[:3]):
            self.prompt += "\n\n" + thread_brief(self.client, self.key, current, self.target,
                                                   parent=self.parent, prompt=self.prompt)
        if introduction := onboarding.intro(current, self.channel, self.profile):
            self.prompt += "\n\n" + introduction
        self.extra = experiments.context(self.key, run, self.owner, self.allowed, self.target, paper=self.tools.get("paper"))
        if self.tools.get("research"):
            self.extra += experiments.research_context(self.profile.work_dir)
            if self.review:
                text = json.dumps(self.review["question"], ensure_ascii=False)
                self.extra += "\n\n" + render("review_question", question=text)
            else:
                review_card.show(self.client, self.channel, self.thread, self.owner, self.target)

    def save_session(self, session, *, confirmed=False):
        if self.profile.transient:
            return
        # 共有事項の参照や設定変更の途中で中断した履歴は、本人にも再開させない。
        checking = self.memories.interactive and not confirmed
        scope = [*self.scope, {"pending_memory_check": True}] if checking else self.cli_scope
        sessions.save(self.key, session, self.provider, scope)

    def inputs(self, session):
        """別の CLI から切り替えたときと再開に失敗したときは、足りない会話と添付を補う。"""
        history, prior = "", []
        if not self.feedback:
            history, prior = threadstate.handoff(self.key, self.scope, self.provider if session else None, self.allowed,
                                                 owner=self.owner, target=self.target)
            if prior and history:
                history += "\n前の添付ファイル\n" + "\n".join(prior)
        files = tuple(dict.fromkeys([*map(Path, prior), *self.files]))
        return self.prompt + history + self.extra, replace(self.profile, attachments=files)

    def take_followups(self, reply_id, has_followups):
        """実行を伴う依頼を追記で変更しない。まとめられる依頼だけを元のセッションに渡す。"""
        if not self.tools or self.resumed or self.profile.transient or self.pending or self.after or self.memories.restricted:
            return False
        if not has_followups(self.key, self.latest):
            return False
        if self.tools.get("notion_write") or approvals.pending(self.key):
            return False
        if any((self.directory / name).exists() for name in request_tools.FILES) or not self.can_share():
            return False
        batch = threadstate.take_followups(self.key, self.ts, reply_id)
        if not batch:
            return False
        updates = []
        for stamp, item in batch:
            self.latest = stamp
            self.memories.followups.append(stamp)
            updates.append(item["prompt"])
            self.files.extend(map(Path, item["files"]))
            self.complete = self.complete and item["complete"]
        # 前の下書きは保留し、モデルが改めて選んだファイルだけを送る。
        drafts = workspace.unsent(self.outbox)
        for path in drafts:
            workspace.archive(path, sent=False)
        held = [str(self.outbox / workspace.HELD / path.name) for path in drafts]
        self.prompt = render("thread_update", messages="\n\n".join(updates), drafts=json.dumps(held, ensure_ascii=False))
        self.request = self.request[:600] + "\n追記: " + "\n".join(updates)[-390:]
        self.extra = ""
        return True

    @property
    def through(self):
        return self.latest if not self.resumed and self.complete else None

    def reply(self, text, usage, error):
        """通常の回答は、再送だけで済むように参照範囲と配信後に残す記録も一緒に保存する。"""
        return dict(text=text, **usage.reply_fields(), error=error, owner=self.owner, scope=self.scope, target=self.target,
                    members=self.members, linked=self.linked, research=bool(self.tools.get("research")),
                    provider=self.provider, request=self.request[:1000], summary=text[:3000],
                    files=list(map(str, self.files)), review=self.review, through=self.through, memory=self.memories.refs,
                    after=self.after, latest=self.latest)


def serve_tools(client, channel, owner, allowed, target, directory, context, env, *,
                connection=None, memories=None, pending_scope=None, request_ts=None, guide_reads=None):
    """モデルにチャンネルや閲覧者を指定させない。実験の背景も参照したときだけ渡す。"""
    versions = prompts.versions()  # 別スレッドで作る週報の指示もこの依頼に紐付ける。
    seen_changes = set()

    def current_profile():
        profile = profiles.current(client, channel)
        if not profile or profile.external or controls.scope(profile) != target:
            raise ValueError("このチャンネルの参照範囲を確認できません。")
        return profile

    def read(name, args):
        if owner not in allowed:
            raise ValueError("依頼者の権限を確認できません。")
        if name == "nightly_changes" and memories:
            with memories.lock:
                profile = current_profile()
                if memory.enabled():
                    if context.get("notion_write") or (directory / "memory.json").exists():
                        raise ValueError("外部への書き込みや共有申請は棚卸しの確認と分けてください。")
                    memory.exclude(channel, request_ts, *memories.followups)
                    memories.refs.update(team=memory.workspace_id(), history=True)
                    threadstate.remember_memory(sessions.thread_key(channel, context["activity"]), request_ts, memories.refs)
                return nightly_changes.tool(client, owner, channel, target, profile, seen_changes, **args)
        if name in ("read_reply_usage", "read_pending_actions"):
            profile = current_profile()
            key = f"{channel}:{context['activity']}"
            if name == "read_reply_usage":
                return thread_usage(key, **args)
            # 同じ依頼で差し替える予定のカードは、古いリンクを案内しない。
            replacing = {(key, kind) for tool, kind in request_tools.CARD_KINDS.items()
                         if (directory / request_tools.FILE_BY_TOOL[tool]).is_file()}
            return pending_actions.read(client, channel, owner, target, profile, scope_for=pending_scope,
                                        replacing=replacing, **args)
        if name in ("read_memory", "manage_memory") and memories:
            with memories.lock:
                if name == "read_memory":
                    if args.get("scope") == "personal" and not memory.personal_request(memories.refs):
                        memory.exclude(channel, request_ts, *memories.followups)
                    result = memories.read(client, **args)
                else:
                    result = memory_ui.change(memories, client, request_ts, **args)
                threadstate.remember_memory(sessions.thread_key(channel, context["activity"]), request_ts, memories.refs)
                return result
        if name in ("read_usage_report", "read_paper_history", "read_experiment_timings"):
            profile = current_profile()
            if name == "read_usage_report":
                if controls.is_admin(channel, owner):
                    report = weekly_report.totals(client, controls.store(), time.time(), config.SCHEDULE_TIMEZONE)
                elif profile.research:
                    with prompts.track(versions):
                        report = weekly_report.on_demand(controls.store(), owner, channel, target)
                else:
                    raise ValueError("このチャンネルでは利用レポートを確認できません。")
                context["weekly_read"] = True
                return report
            if not profile.research:
                raise ValueError("この研究の参照範囲を確認できません。")
            if name == "read_paper_history":
                return slack_reader.paper_history(client, channel, context["paper_thread"], **args)
            if name == "read_experiment_timings":
                if not profile.experiments:
                    raise ValueError("実験の設定が変わりました。")
                return experiment_run.recent_timings(channel, owner, target)
        if name in request_tools.NOTION_TOOLS:
            if name == "add_notion_page" and ((memories and memories.restricted)
                                              or (directory / "memory.json").exists()):
                raise ValueError("メモリーの処理と Notion への書き込みを別々に依頼してください。")

            def current(profile):
                return connection and controls.scope(profile) == target and notion.connection(owner) == connection

            if name == "add_notion_page":
                context["notion_write"] = True
            return notion.tool(client, owner, channel, name, args, current=current)
        if name == "search_slack":
            return slack_reader.search_slack(client, channel, allowed, **args)
        if name == "read_thread":
            return slack_reader.read_thread(client, channel, allowed, scope=target, **args)
        raise ValueError("研究チャンネルの読み取りツールを指定してください。")

    return request_tools.serve_reader(directory, context, env, read, guide_reads=guide_reads)
