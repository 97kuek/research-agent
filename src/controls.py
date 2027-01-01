"""対話中のツールが作った案を、依頼者と管理者がそれぞれ確認する。"""

import hashlib
import json
import logging
import secrets
import time
from dataclasses import replace
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, jobs, model_catalog, model_updates, notion, profiles, request_tools
from . import skill_execution, skill_settings, slack_delivery, slack_reader, threadstate
from .improvements import Improvements
from .slack_blocks import actions, labeled, plain, posted_ts, publish_card

log = logging.getLogger(__name__)
_ACTIONS = {"save": "登録", "update": "変更", "pause": "一時停止", "resume": "再開", "delete": "削除"}
CARD_TTL = 3600  # 実験の開始と Notion の更新を確認できる時間
_store = lru_cache(maxsize=1)(jobs.Store)


def store():
    return _store(threadstate.THREADS_FILE.with_name("jobs.sqlite3"))


def improvements():
    return Improvements(threadstate.THREADS_FILE.with_name("improvements.sqlite3"),
                        config.ADMIN_CHANNEL_ID, config.ADMIN_USER_IDS)


def improved(profile, channel):
    if profile.external:
        return profile
    instructions = improvements().instructions(channel)
    if not instructions:
        return profile
    return replace(profile, prompt=f"{profile.prompt}\n\n## 管理者が承認した伝え方と研究手順\n{instructions}")


def scope(profile):
    """同じ作業場・プロファイル・権限で動かせるか、登録時と実行・配信時に照合する。"""
    guard = config.PROFILES_DIR / profile.name / "guard.toml"
    # Bot の AGENTS.md を読み飛ばす設定だけで、従来の予定が失効するのを防ぐ。
    settings = json.loads(profile.settings)
    excluded = settings.get("claudeMdExcludes", [])
    development_file = str(config.ROOT_DIR / "AGENTS.md")
    if excluded and excluded[-1] == development_file:
        excluded.pop()
    fields = [*profiles.workspace_key(profile), json.dumps(settings, ensure_ascii=False),
              guard.read_text() if profile.guard else ""]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def current_schedule(card, owner, channel, thread, target, by_id, deleted):
    """確認待ちの一覧にも、会話で修正できる案にも、現在の版だけを渡す。"""
    values = card.get("values", {})
    if (not card.get("ts") or not card.get("token") or "result" in card
            or values.get("owner") != owner or values.get("channel") != channel or values.get("scope") != target):
        return False
    if card.get("action") == "save":
        return ("job_id" not in values and values.get("thread") == thread
                and ("restore_weekly" not in values or deleted is not None and values["restore_weekly"] == deleted))
    previous = by_id.get(values.get("job_id"))
    return (card.get("action") in _ACTIONS and "restore_weekly" not in values and previous is not None
            and values.get("revision") == previous["revision"] and values.get("thread") == (previous["thread"] or thread))


def prepare(directory, owner, channel, thread, target, *, research=False, experiments=False, paper=False, mentions_only=False,
            notion_access=None, external=False, memories=None, defaults=None, selection=None):
    """同じチャンネルと作業場で本人が管理する予定を渡す。配信先は Bot 側で照合する。"""
    schedules = store()
    rows = [row for row in schedules.list(owner, channel) if row["scope"] == target]
    by_id = {row["id"]: row for row in rows}
    fields = request_tools.SCHEDULE_FIELDS
    research = research and not external
    context = {
        "mentions_only": mentions_only,
        "improvements": bool(not external and config.ADMIN_CHANNEL_ID and config.ADMIN_USER_IDS),
        "default_model": research or channel == config.ADMIN_CHANNEL_ID,
        "research": research,
        "admin": not external and channel == config.ADMIN_CHANNEL_ID and owner in config.ADMIN_USER_IDS,
        "experiments": research and experiments,
        "paper": paper,
        "jobs": [{k: row[k] for k in ("id", "active", *fields)} for row in rows],
        "timezone": config.SCHEDULE_TIMEZONE,
    }
    if not external:
        context["activity"] = thread
        if selection and (research or context["admin"]):
            skill_settings.configure(context, owner, *selection)
        if memories:
            context.update(memories.tools())
    if notion_access is not None:
        context["notion_search"] = notion_access
    deleted = None
    if research:
        context["paper_thread"] = thread
        weekly = jobs.weekly_id(channel) in by_id
        if not weekly:
            deleted = schedules.deleted_weekly(owner, channel, target)
        if weekly or deleted:
            context["weekly_report"] = True
        if deleted:
            context["restore_weekly"] = True
    for job, row in zip(context["jobs"], rows):
        inherited = [key for key in ("model", "effort") if row[key] is None]
        if inherited:
            job["channel_defaults"] = inherited
            job["model"], job["effort"] = jobs.selection(row, defaults or ("channel", "channel"))
        if not row["thread"]:
            job["destination"] = "このチャンネルの新しい親投稿"
        elif row["thread"] != thread:
            job.update(destination="別のスレッド", thread_key=f"{channel}:{row['thread']}")
        else:
            job["destination"] = "このスレッド"
        if row["active"]:
            job["next_due_at"] = _when(row["next_at"], row["timezone"])
        if row.get("notion"):
            job["notion"] = row["notion"]
        if "last_status" in row:
            job.update(last_status=row["last_status"], last_due_at=_when(row["last_due_at"], row["timezone"]))
    card = _cards(f"{channel}:{thread}", "schedule").get(owner, {})
    values = card.get("values", {})
    if (card.get("action") in ("save", "update") and all(k in values for k in fields)
            and current_schedule(card, owner, channel, thread, target, by_id, deleted)):
        # 確認待ちのカードで時刻だけを直すときも、既定への追従を固定値に変えない。
        context["pending_schedule"] = {k: values[k] if values[k] is not None else "channel" for k in fields}
        if "restore_weekly" in values:
            context["pending_schedule"]["restore_weekly"] = True
        if "notion" in values:
            context["pending_schedule"]["notion"] = values["notion"] or "none"
        if "job_id" in values:
            context["pending_schedule"]["job_id"] = values["job_id"]
    request_tools.write_context(directory, context)
    return context, by_id


def readable_experiment(run, channel, allowed, target):
    """会話の引き継ぎと Slack 検索で実験記録の参照範囲をそろえる。"""
    return bool(run and run.get("channel") == channel and run.get("owner") in allowed
                and run.get("scope") == target)


def reader(client, channel, owner, allowed, target, directory, context, env, *,
           connection=None, memories=None, pending_scope=None, request_ts=None, profile=None, usage=None):
    """モデルにチャンネルや閲覧者を指定させない。実験の背景も参照したときだけ渡す。"""
    def experiment(key):
        run = threadstate.get(key).get("experiment")
        if readable_experiment(run, channel, allowed, target):
            return {field: run[field] for field in ("question", "source_thread") if run.get(field)}

    def authorized():
        current = profiles.current(client, channel)
        return (owner in allowed and current and not current.external and scope(current) == target
                and (not context.get("admin") or channel == config.ADMIN_CHANNEL_ID and owner in config.ADMIN_USER_IDS))

    def read(name, args):
        if owner not in allowed:
            raise ValueError("依頼者の権限を確認できません。")
        if name == "manage_skill_model":
            if not authorized():
                raise ValueError
            try:
                settings = skill_settings.manage(owner, args, skill_settings.library(context))
            except ValueError as exc:
                raise request_tools.RequestError(str(exc)) from None
            return json.dumps(settings, ensure_ascii=False)
        if name in ("read_reply_usage", "read_pending_actions"):
            profile = profiles.current(client, channel)
            if not profile or profile.external or scope(profile) != target:
                raise ValueError("このスレッドの参照範囲を確認できません。")
            key = f"{channel}:{context['activity']}"
            if name == "read_reply_usage":
                from .usage import thread_usage

                return thread_usage(key, **args)
            from . import pending_actions

            # 同じ依頼で差し替える予定のカードは、古いリンクを案内しない。
            replacing = {(key, kind) for tool, kind in request_tools.CARD_KINDS.items()
                         if (directory / request_tools.FILE_BY_TOOL[tool]).is_file()}
            return pending_actions.read(client, channel, owner, target, profile, scope_for=pending_scope,
                                        replacing=replacing, **args)
        if name in ("read_memory", "manage_memory") and memories:
            with memories.lock:
                if name == "read_memory":
                    return memories.read(client, **args)
                return memories.change(client, request_ts, **args)
        if name in ("read_usage_report", "read_paper_history", "read_experiment_timings"):
            profile = profiles.current(client, channel)
            if not profile or not profile.research or scope(profile) != target:
                raise ValueError("この研究の参照範囲を確認できません。")
            if name == "read_paper_history":
                return slack_reader.paper_history(client, channel, context["paper_thread"], **args)
            if name == "read_experiment_timings":
                from . import experiment_run

                if not profile.experiments:
                    raise ValueError("実験の設定が変わりました。")
                return experiment_run.recent_timings(channel, owner, target)
            from . import weekly_report

            report = weekly_report.on_demand(store(), owner, channel, target)
            context["weekly_read"] = True
            return report
        if name in request_tools.NOTION_TOOLS:
            if name == "add_notion_page" and ((memories and memories.restricted)
                                              or (directory / "memory.json").exists()):
                raise ValueError("メモリーの処理と Notion への書き込みを別々に依頼してください。")

            def current(profile):
                return connection and scope(profile) == target and notion.connection(owner) == connection

            if name == "add_notion_page":
                context["notion_write"] = True
            return notion.tool(client, owner, channel, name, args, current=current)
        if name == "search_slack":
            return slack_reader.search_slack(client, channel, allowed, **args)
        if name == "read_thread":
            return slack_reader.read_thread(client, channel, allowed, experiment=experiment, **args)
        raise ValueError("研究チャンネルの読み取りツールを指定してください。")

    return skill_execution.serve(directory, context, env, read, profile=profile, usage=usage, authorized=authorized)


def _when(timestamp, timezone):
    return datetime.fromtimestamp(timestamp, ZoneInfo(timezone)).strftime("%Y/%m/%d %H:%M")


def _zone(timezone):
    return "日本時間" if timezone == "Asia/Tokyo" else timezone


def _schedule_fields(values, defaults, *, identify_target):
    timing = jobs.describe(values["cron"])
    lead = values["lead_minutes"]
    zone = _zone(values["timezone"])
    note = f"に配信予定（{zone}）\n・準備は{lead}分前に開始" if lead else f"に開始（{zone}）"
    model, effort = jobs.selection(values, defaults)
    selection = f"{config.MODELS[model]['label']}（{effort}）"
    if values["model"] is None and values["effort"] is None:
        selection += "　チャンネルの既定"
    elif values["model"] is None:
        selection += "　モデルはチャンネルの既定"
    elif values["effort"] is None:
        selection += "　エフォートはチャンネルの既定"
    fields = {
        "作業内容": values["task"],
        "時刻": f"{timing}{note}",
        "モデル": selection,
    }
    if values.get("notion"):
        try:
            binding, add = notion.grant(values["owner"], values["channel"], values["notion"])
            identifier = f"（{binding.source_id[:8]}）" if identify_target else ""
            fields["Notion連携"] = f"「{binding.name}」{identifier}　" + ("閲覧・新規追加" if add else "閲覧のみ")
        except ValueError:
            fields["Notion連携"] = "連携が解除されています。"
    return fields


def _description(values, defaults, previous=None):
    """変更した項目だけ前後の内容を並べ、同じ設定は一度だけ表示する。"""
    # 同名の保存先もあるため、別の保存先への切り替えに限って ID を添える。
    target = values.get("notion") or ""
    prior = (previous or {}).get("notion") or ""
    changed = target and prior and target.partition(":")[2] != prior.partition(":")[2]
    old = _schedule_fields(previous, defaults, identify_target=changed) if previous else {}
    new = _schedule_fields(values, defaults, identify_target=changed)
    lines = []
    for name in old | new:
        before, after = old.get(name, "なし"), new.get(name, "なし")
        if previous and before != after:
            lines.extend([labeled(f"これまでの{name}", before), labeled(f"これからの{name}", after)])
        else:
            lines.append(labeled(name, after))
    return "\n\n".join(lines)


class CardDeliveryError(ValueError):
    """Slack で提案の表示を確認できなかった。"""


def _cards(key, kind):
    return threadstate.get(key).get(f"{kind}_cards", {})


def show_card(client, key, owner, kind, *, title, body, choices, values, action=None, before_card=None,
              replace_ts=None, destination=None, body_blocks=None):
    """呼び出し側で同じ種類の提案とボタン操作を直列化する。"""
    channel, thread = key.split(":", 1)
    cards = _cards(key, kind)
    ts = replace_ts or cards.get(owner, {}).get("ts")
    token = secrets.token_hex(16)
    blocks = list(body_blocks) if body_blocks is not None else [plain(body)]
    if destination:
        blocks.append(destination)
    blocks.append(actions(kind, token, choices))
    if before_card:
        before_card()
    if ts:
        # Slack が更新した直後に通信が切れても、旧条件での実行は許可しない。
        cards[owner] = {"ts": ts}
        threadstate.update(key, **{f"{kind}_cards": cards})
    try:
        ts = publish_card(client, channel, thread, ts, text=title, blocks=blocks)
    except Exception as exc:
        log.warning("%s card unconfirmed (%s)", kind, type(exc).__name__)
        raise CardDeliveryError("カードの表示を確認できませんでした。このスレッドで、もう一度提案を依頼してください。") from None
    cards[owner] = dict(token=token, ts=ts, values=values, action=action)
    threadstate.update(key, **{f"{kind}_cards": cards})
    return body


def matching_card(key, owner, kind, ts, token, *, consume=True):
    cards = _cards(key, kind)
    card = cards.get(owner)
    if not card or not token or card["ts"] != ts or card.get("token") != token:
        return None
    if consume:
        del cards[owner]
        threadstate.update(key, **{f"{kind}_cards": cards})
    return card


def preview(client, key, owner, model, effort, target, args, rows, *, before_card=None):
    """確認カードには実行する内容を全文載せ、ボタンに操作や依頼本文を持たせない。"""
    channel, thread = key.split(":", 1)
    previous = rows.get(args.get("job_id"))
    action = args.get("action", "update" if previous else "save")
    values = dict(owner=owner, channel=channel, thread=thread, scope=target)
    if args.get("restore_weekly"):
        deleted = store().deleted_weekly(owner, channel, target)
        if not deleted or previous:
            raise ValueError("週報の設定が変わりました。最新の予定を確認してください。")
        values["restore_weekly"] = deleted
    if previous:
        # カードは依頼を受けたスレッドに出し、配信先は元の予定から引き継ぐ。
        values.update(job_id=previous["id"], revision=previous["revision"], thread=previous["thread"] or thread)
    if action in ("save", "update"):
        model = (args.get("model", model) or "channel").lower()
        effort = (args.get("effort", effort) or "channel").lower()
        selected = None if model == "channel" else model_catalog.resolve_registered(model, config.MODELS)
        if (model != "channel" and not selected) or (effort != "channel" and effort not in config.EFFORTS):
            raise ValueError("モデル名とエフォートを確認してください。")
        values.update(**{k: args[k] for k in ("cron", "timezone", "lead_minutes", "task")},
                      model=selected, effort=None if effort == "channel" else effort)
        if args.get("notion", "none") != "none":
            notion.grant(owner, channel, args["notion"])
            values["notion"] = args["notion"]
        elif previous and previous.get("notion"):
            values["notion"] = ""
    return _schedule_card(client, key, owner, values, action, before_card=before_card,
                          revise_pending=args.get("revise_pending", True))


def _unchanged(job):
    note = f"すでに{jobs.describe(job['cron'])}（{_zone(job['timezone'])}）の設定です。"
    return note if job["active"] else note + "現在は一時停止中です。"


def _schedule_destination(client, job):
    """依頼文は plain_text のまま、Slack が返した配信先だけをリンクにする。"""
    channel, thread = job["channel"], job["thread"]
    try:
        url = slack_reader.permalink(client, channel, thread)
        return {"type": "section", "text": {"type": "mrkdwn", "text": f"配信先\n<{url}|元のスレッドを開く>"}}
    except Exception as exc:
        log.warning("schedule destination link unavailable (%s)", type(exc).__name__)
    # 親投稿を削除済みでも、その予定を停止・削除できるようにする。
    return plain("配信先\n元のスレッド（リンクを取得できませんでした）")


def _schedule_card(client, key, owner, values, action, *, before_card=None, replace_ts=None, revise_pending=True):
    previous = None
    if "job_id" in values:
        # モデルが提案を作る間に、結果の準備や配信が終わることがある。
        rows = store().list(owner, values["channel"], values["thread"])
        previous = next((r for r in rows if r["id"] == values["job_id"] and r["revision"] == values["revision"]), None)
        if not previous or previous["scope"] != values["scope"]:
            raise ValueError("この予定は変更済みです。最新の一覧を確認してください。")
        values.pop("cancel_due_at", None)
        if action == "update" and jobs.same_schedule(previous, values):
            note = _unchanged(previous)
            if before_card:
                before_card()
            # 確認中の変更を元の条件に戻したときだけ、その案を閉じる。別の案は残す。
            pending = _cards(key, "schedule").get(owner, {})
            if (revise_pending and pending.get("action") == "update"
                    and all(pending["values"].get(k) == values[k] for k in ("job_id", "revision", "scope"))):
                finish_card(client, key, owner, "schedule", pending, note)
                return note
            raise ValueError(note)
    profile = profiles.for_channel(client, values["channel"])
    if not profile or scope(profile) != values["scope"]:
        raise ValueError("作業場か権限が変わりました。改めて依頼してください。")
    defaults = model_updates.defaults_for(values["channel"], profile)
    if action in ("save", "update"):
        due = jobs.next_time(values["cron"], values["timezone"], values["lead_minutes"], time.time())
        text = _description(values, defaults, previous)
        paused = previous and not previous["active"]
        text += "\n\n" + ("一時停止中" if paused else labeled("次回予定", _when(due, values["timezone"])))
    else:
        text = _description(previous, defaults)
    label = _ACTIONS[action]
    title = f"この定期実行を{label}しますか？"
    if values.get("restore_weekly"):
        title = "週報をもう一度登録しますか？"
    destination = None
    if values.get("restore_weekly") or (previous and not previous["thread"]):
        text += "\n\n配信先\nこのチャンネルの新しい親投稿"
    elif previous and previous["thread"] != key.split(":", 1)[1]:
        destination = _schedule_destination(client, previous)
    confirm = "予定を" + label
    status = previous and previous.get("last_status")
    if status in ("waiting", "running", "ready"):
        values["cancel_due_at"] = previous["last_due_at"]
        when = _when(previous["last_due_at"], previous["timezone"])
        progress = {"waiting": "の実行前に接続の回復を待っています。", "running": "の結果を準備中です。",
                    "ready": "の結果が配信待ちです。"}[status]
        title += f"\n\n{when}（{_zone(previous['timezone'])}）{progress}\n今{label}すると、この結果は届きません。"
        if previous["notion"].startswith("add:"):
            title += "\nNotion に追加済みのページは残ります。"
        title += f"\n結果を受け取る場合は、配信後に{label}してください。"
        confirm = "今回の配信を取り消して" + label
    elif status == "sending":
        title += f"\n\n現在、結果を配信中です。配信後に「{confirm}」を押してください。"
    choices = (("confirm", confirm), ("dismiss", "この案を見送る"))
    return show_card(client, key, owner, "schedule", title=title, body=title + "\n\n" + text,
                     choices=choices, values=values, action=action, before_card=before_card, replace_ts=replace_ts,
                     destination=destination)


def respond_schedule(client, key, owner, message_ts, action):
    """呼び出し側で許可利用者を照合し、スレッドのロックを持って操作する。"""
    confirm = action["action_id"] == "schedule_confirm"
    card = matching_card(key, owner, "schedule", message_ts, action.get("value"), consume=False)
    if not card:
        return
    channel, thread = key.split(":", 1)
    if confirm or "result" in card:
        # Slack の一時的な障害で作業場を確認できなければ、本人が同じカードで再試行できる。
        profile = profiles.for_channel(client, channel)
        if profile is None:
            client.chat_postEphemeral(channel=channel, thread_ts=thread, user=owner,
                                      text="作業場を確認できません。時間をおいてもう一度ボタンを押してください。")
            return
    if "result" not in card and not matching_card(key, owner, "schedule", message_ts, card["token"]):
        return
    values = card["values"]
    if "result" in card:
        text = card["result"] if scope(profile) == values["scope"] else "作業場か権限が変わりました。"
    elif not confirm:
        text = f"定期実行の{_ACTIONS[card['action']]}を見送りました。"
    else:
        operation = card["action"]
        try:
            if scope(profile) != values.get("scope"):
                raise ValueError("作業場か権限が変わりました。改めて依頼してください。")
            if operation in ("save", "update"):
                if values.get("notion"):
                    notion.grant(owner, channel, values["notion"])
                row = store().save(**values, now=time.time())
            else:
                row = store().change(**{k: v for k, v in values.items() if k != "scope"},
                                     action=operation, now=time.time())
            if operation == "update" and row["revision"] == values["revision"]:
                text = _unchanged(row)
            else:
                defaults = model_updates.defaults_for(channel, profile)
                text = f"定期実行を{_ACTIONS[operation]}しました。\n\n{_description(row, defaults)}"
                if row["active"]:
                    text += "\n\n" + labeled("次回予定", _when(row["next_at"], row["timezone"]))
                elif operation != "delete":
                    text += "\n\n一時停止中"
        except jobs.PendingDelivery:
            # 古いボタンは使用済み。提案内容を保ち、同じ投稿で新しい結果の取り消しを確認する。
            try:
                return _schedule_card(client, key, owner, values, operation, replace_ts=message_ts)
            except ValueError as exc:
                text = str(exc)
        except ValueError as exc:
            text = str(exc)
    finish_card(client, key, owner, "schedule", card, text)


def _save_result(key, owner, kind, card, text):
    """実行内容を手放し、同じ投稿の表示を直すための情報だけを残す。"""
    values = {"scope": card["values"]["scope"]}
    if kind == "notion":
        values["database"] = card["values"]["args"]["database"]
    with threadstate.edit(key) as state:
        state.setdefault(f"{kind}_cards", {})[owner] = dict(
            ts=card["ts"], token=card["token"], values=values, result=text)


def finish_card(client, key, owner, kind, card, text):
    channel, thread = key.split(":", 1)
    message_ts = card["ts"]
    if "result" not in card:
        _save_result(key, owner, kind, card, text)
    try:
        updated = client.chat_update(channel=channel, ts=message_ts, text=text, blocks=[plain(text)])
        posted_ts(updated, channel, expected=message_ts)
    except Exception as exc:
        log.warning("%s card update failed (%s)", kind, type(exc).__name__)
        client.chat_postEphemeral(channel=channel, thread_ts=thread, user=owner,
                                  text="カードの表示を更新できませんでした。同じボタンで結果を確認できます。")
    else:
        matching_card(key, owner, kind, message_ts, card["token"])


def notion_target(client, owner, channel, grant, *, delivering):
    if delivering:
        notion.checked_channel(client, owner, channel)
        notion.grant(owner, channel, grant, verify=True)
    # Notion の応答を待つ間に Slack の共有範囲や接続キーが変わることもある。
    profile = notion.checked_channel(client, owner, channel)
    notion.grant(owner, channel, grant)
    return profile


def respond_notion(client, key, owner, message_ts, action):
    """既存の列を変更する場合だけ、本人が見た内容を一度だけ反映する。"""
    def match():
        return matching_card(key, owner, "notion", message_ts, action.get("value"), consume=False)

    card = match()
    if not card:
        return
    channel, thread = key.split(":", 1)
    values = card["values"]
    unknown = "更新を確認できません。Notion で対象のページを確認してください。"
    if "result" in card:
        try:
            profile = notion_target(client, owner, channel, "read:" + values["database"], delivering=True)
            text = card["result"] if scope(profile) == values["scope"] else unknown
        except Exception as exc:
            if slack_delivery.temporary(exc) or isinstance(exc, notion.NotionTemporaryError):
                client.chat_postEphemeral(channel=channel, thread_ts=thread, user=owner,
                                          text="接続を確認できません。同じボタンで結果をもう一度確認できます。")
                return
            text = unknown
        return finish_card(client, key, owner, "notion", card, text)

    text = "Notion の更新を見送りました。"
    if action["action_id"] == "notion_confirm":
        def current(profile):
            if scope(profile) != values["scope"] or time.time() - values["at"] > CARD_TTL:
                raise notion.NotionError("期限か権限が変わりました。更新内容を再確認してください。")
            return True

        def consume():
            # PATCH の直前に実行権を消す。送信中に停止しても、再押下で許すのは結果表示だけ。
            if match() != card:
                return False
            _save_result(key, owner, "notion", card, unknown)
            return True

        try:
            text = notion.write(client, owner, channel, values["args"], current=current, consume=consume)
        except Exception as exc:
            if (slack_delivery.temporary(exc) or isinstance(exc, notion.NotionTemporaryError)) and match() == card:
                client.chat_postEphemeral(channel=channel, thread_ts=thread, user=owner,
                                          text="接続を確認できず、更新前に止まりました。同じボタンでもう一度お試しください。")
                return
            if isinstance(exc, notion.NotionError):
                text = str(exc)
            else:
                log.warning("Notion update unconfirmed (%s)", type(exc).__name__)
                text = unknown
    finish_card(client, key, owner, "notion", card, text)


def prepare_reply(key, ts, directory, context, answer, *, can_share):
    """カードや管理先への送信結果だけで答えられるときは、モデルの説明を省く。"""
    try:
        requests = {item["name"]: item for item in request_tools.read_requests(Path(directory), context)}
    except ValueError:
        return "提案の内容を読み取れなかったため、設定は変更していません。", []
    if draft := requests.get("manage_memory"):
        return None, [draft] if len(requests) == 1 else []
    include = [item["arguments"].pop("include_answer", False) for name, item in requests.items()
               if name in request_tools.CARD_KINDS or name in request_tools.ADMIN_REQUESTS]
    if include and len(include) == len(requests) and not any(include):
        return None, list(requests.values())
    if watch := requests.pop("set_thread_watch", None):
        if not can_share():
            return "返信先を確認できなかったため、返信範囲を維持しました。", []
        if not threadstate.set_watch(key, ts, **watch["arguments"]):
            answer = "新しい依頼で指定した返信範囲を維持しています。"
    return answer, list(requests.values())


def submit_admin(client, key, owner, item):
    """管理先を設定から、依頼者と提案元を Slack の投稿から確定する。"""
    channel, thread = key.split(":", 1)
    args = item["arguments"]
    try:
        if item["name"] == "propose_improvement":
            return improvements().propose(client, channel=channel, thread=thread, owner=owner, **args)
        return model_updates.request(client, channel, thread=thread, owner=owner, **args)
    except Exception as exc:
        log.warning("%s unconfirmed (%s)", item["name"], type(exc).__name__)
        return "管理チャンネルへの送信を確認できませんでした。"


def offer_card(client, key, owner, model, effort, target, item, rows, *, before_card=None):
    """検査が済んでから回答とカードを送り、引き継ぐ表示内容とエラーを区別する。"""
    from . import experiments
    args = item["arguments"]
    kind = request_tools.CARD_KINDS[item["name"]]
    try:
        if kind == "experiment":
            text = experiments.preview(client, key, owner, model, effort, target, args, before_card=before_card)
        elif kind == "schedule":
            text = preview(client, key, owner, model, effort, target, args, rows, before_card=before_card)
        else:
            body = notion.write_preview(owner, key.split(":", 1)[0], args)
            show_card(client, key, owner, kind, title="Notion の変更を確認してください", body=body,
                      choices=(("confirm", "ページを更新"), ("dismiss", "この案を見送る")),
                      values={"scope": target, "args": args, "at": time.time()}, before_card=before_card)
            text = body.splitlines()[0] + "（確認待ち）"
        return text, ""
    except ValueError as exc:
        return "", str(exc)
    except Exception as exc:
        log.warning("%s card unconfirmed (%s)", kind, type(exc).__name__)
        return "", "確認カードの送信を確認できませんでした。"
