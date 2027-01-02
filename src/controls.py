"""対話中のツールが作った案を、依頼者と管理者がそれぞれ確認する。"""

import hashlib
import json
import logging
import secrets
import time
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from . import config, jobs, model_catalog, model_updates, notion, profiles, request_tools
from . import slack_delivery, slack_reader, threadstate
from .improvements import Improvements
from .slack_blocks import actions, labeled, plain, posted_ts, publish_card

log = logging.getLogger(__name__)
_ACTIONS = {"save": "登録", "update": "変更", "pause": "一時停止", "resume": "再開", "delete": "削除"}
CARD_TTL = 3600  # 実験の開始と Notion の更新を確認できる時間
MENTIONS_ONLY = "このスレッドではメンションされたときだけ返信します。"
_store = lru_cache(maxsize=1)(jobs.Store)


def store():
    return _store(threadstate.THREADS_FILE.with_name("jobs.sqlite3"))


def is_admin(channel, owner, *, external=False):
    return (not external and channel == config.ADMIN_CHANNEL_ID and owner in config.ADMIN_USER_IDS
            and owner in config.ALLOWED_USER_IDS)


def improvements():
    return Improvements(threadstate.THREADS_FILE.with_name("improvements.sqlite3"),
                        config.ADMIN_CHANNEL_ID, config.ADMIN_USER_IDS)


def improved(profile, channel):
    if profile.external:
        return profile
    from . import nightly_changes, prompts

    instructions = improvements().instructions(channel)
    prompt = profile.prompt
    if instructions:
        prompt += f"\n\n## 管理者が承認した伝え方と研究手順\n{instructions}"
    if rules := nightly_changes.rules():
        prompt += "\n\n## 夜間に整理した報告の工夫（未評価）\n"
        prompt += "返答、図表、発表資料の伝え方に限り、今回の依頼に合う工夫を参考にする。人が決めた方針を優先し、操作や権限の根拠から外す。\n"
        prompt += prompts.nightly_rules(rules)
    return replace(profile, prompt=prompt)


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
    if _weekly(values) and (not is_admin(channel, owner) or "task" in values and not jobs.totals_only(values)):
        return False
    if card.get("action") == "save":
        return ("job_id" not in values and values.get("thread") == thread
                and ("restore_weekly" not in values or deleted is not None and values["restore_weekly"] == deleted))
    previous = by_id.get(values.get("job_id"))
    return (card.get("action") in _ACTIONS and "restore_weekly" not in values and previous is not None
            and values.get("revision") == previous["revision"] and values.get("thread") == (previous["thread"] or thread))


def prepare(directory, owner, channel, thread, target, *, research=False, experiments=False, paper=False, mentions_only=False,
            notion_access=None, external=False, memories=None, defaults=None):
    """同じチャンネルと作業場で本人が管理する予定を渡す。配信先は Bot 側で照合する。"""
    schedules = store()
    admin = is_admin(channel, owner, external=external)
    rows = [row for row in schedules.list(owner, channel)
            if row["scope"] == target and (row["thread"] or admin)]
    by_id = {row["id"]: row for row in rows}
    fields = request_tools.SCHEDULE_FIELDS
    listing = ("id", "active", *fields, "thread", "next_at", "notion", "last_due_at", "last_status")
    research = research and not external
    context = {
        "mentions_only": mentions_only,
        "improvements": bool(not external and config.ADMIN_CHANNEL_ID and config.ADMIN_USER_IDS),
        "default_model": research or channel == config.ADMIN_CHANNEL_ID,
        "research": research,
        "admin": admin,
        "experiments": research and experiments,
        "paper": paper,
        "jobs": [{k: row[k] for k in listing if k in row} for row in rows],
        "timezone": config.SCHEDULE_TIMEZONE,
    }
    if rows:
        context["schedule_view"] = [channel, thread, defaults or ("channel", "channel")]
    if not external:
        context["activity"] = thread
        if memories:
            context.update(memories.tools())
    if notion_access is not None:
        context["notion_search"] = notion_access
    deleted = None
    if research:
        context["paper_thread"] = thread
    if admin:
        context["weekly_report"] = True
        deleted = schedules.deleted_weekly(owner, channel, target)
        if deleted:
            context["restore_weekly"] = True
    elif (research and channel != config.ADMIN_CHANNEL_ID
          and schedules.weekly_owner(channel, target) == owner):
        context["weekly_report"] = True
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


def _zone(timezone):
    return "日本時間" if timezone == "Asia/Tokyo" else timezone


def _weekly(values):
    return (values.get("restore_weekly") is not None
            or values.get("job_id", values.get("id")) == jobs.weekly_id(values["channel"]))


def _check_weekly(values, profile):
    if not _weekly(values):
        return
    if not is_admin(values["channel"], values["owner"], external=profile.external):
        raise ValueError("合計の週報は管理チャンネルで管理者が変更できます。")
    if "task" in values and not jobs.totals_only(values):
        raise ValueError("合計の週報は配信時刻の変更、一時停止、再開、削除ができます。")


def _schedule_fields(values, defaults, *, identify_target):
    timing = jobs.describe(values["cron"])
    lead = values["lead_minutes"]
    zone = _zone(values["timezone"])
    note = f"に配信予定（{zone}）\n・準備は{lead}分前に開始" if lead else f"に開始（{zone}）"
    if _weekly(values):
        return {"作業内容": jobs.WEEKLY_TASK, "時刻": f"{timing}に配信（{zone}）"}
    model, effort = jobs.selection(values, defaults)
    selection = f"{model_catalog.model_spec(model, config.MODELS)['label']}（{effort}）"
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


def _description(values, profile, previous=None):
    """変更した項目だけ前後の内容を並べ、同じ設定は一度だけ表示する。"""
    # 同名の保存先もあるため、別の保存先への切り替えに限って ID を添える。
    target = values.get("notion") or ""
    prior = (previous or {}).get("notion") or ""
    changed = target and prior and target.partition(":")[2] != prior.partition(":")[2]
    defaults = None if _weekly(values) else model_updates.defaults_for(values["channel"], profile)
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


@dataclass(frozen=True)
class CardReceipt:
    text: str
    ts: str | None = None
    updated: bool = False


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
    if ts:
        # 本文やカードの送信前に旧ボタンを無効にする。
        cards[owner] = {"ts": ts}
        threadstate.update(key, **{f"{kind}_cards": cards})
    if before_card:
        before_card()
    try:
        posted = publish_card(client, channel, thread, ts, text=title, blocks=blocks)
    except Exception as exc:
        log.warning("%s card unconfirmed (%s)", kind, type(exc).__name__)
        raise CardDeliveryError("カードの表示を確認できませんでした。このスレッドで、もう一度提案を依頼してください。") from None
    cards[owner] = dict(token=token, ts=posted, values=values, action=action)
    threadstate.update(key, **{f"{kind}_cards": cards})
    return CardReceipt(body, posted, posted == ts)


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
        model, effort = None, None
    if previous:
        # カードは依頼を受けたスレッドに出し、配信先は元の予定から引き継ぐ。
        values.update(job_id=previous["id"], revision=previous["revision"], thread=previous["thread"] or thread)
    if action in ("save", "update"):
        model = (args.get("model", model) or "channel").strip().lower()
        effort = (args.get("effort", effort) or "channel").lower()
        if effort != "channel" and effort not in config.EFFORTS:
            raise ValueError("モデル名とエフォートを確認してください。")
        selected = None if model == "channel" else model_catalog.resolve_registered(model, config.MODELS)
        if model != "channel" and not selected:
            # 時刻などを直すときは、既存の予定や承認待ちの案の固定版を引き継ぐ。
            pending = _cards(key, "schedule").get(owner, {}).get("values", {})
            revising = (args.get("revise_pending", True) and pending.get("scope") == target
                        and pending.get("job_id") == args.get("job_id") and pending.get("model") == model)
            if not model_catalog.family(model) or not (revising or (previous or {}).get("model") == model):
                raise ValueError("登録済みのモデル名か版を指定してください。")
            selected = model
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
            # 確認中の変更を元の条件に戻したときだけ、その案を閉じる。別の案は残す。
            pending = _cards(key, "schedule").get(owner, {})
            receipt = None
            if (revise_pending and pending.get("action") == "update"
                    and all(pending["values"].get(k) == values[k] for k in ("job_id", "revision", "scope"))):
                receipt = finish_card(client, key, owner, "schedule", pending, note)
            if before_card:
                before_card()
            if receipt:
                return receipt
            raise ValueError(note)
    profile = profiles.for_channel(client, values["channel"])
    if not profile or scope(profile) != values["scope"]:
        raise ValueError("作業場か権限が変わりました。改めて依頼してください。")
    _check_weekly(values, profile)
    if action in ("save", "update"):
        due = jobs.next_time(values["cron"], values["timezone"], values["lead_minutes"], time.time())
        text = _description(values, profile, previous)
        paused = previous and not previous["active"]
        text += "\n\n" + ("一時停止中" if paused else labeled("次回予定", jobs.display_time(due, values["timezone"])))
    else:
        text = _description(previous, profile)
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
        when = jobs.display_time(previous["last_due_at"], previous["timezone"])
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
            slack_delivery.post_reply(client, channel, thread, "作業場を確認できません。時間をおいてもう一度ボタンを押してください。")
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
            _check_weekly(values, profile)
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
                text = f"定期実行を{_ACTIONS[operation]}しました。\n\n{_description(row, profile)}"
                if row["active"]:
                    text += "\n\n" + labeled("次回予定", jobs.display_time(row["next_at"], row["timezone"]))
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


def save_card_result(key, owner, kind, card, text):
    """実行内容を手放し、同じ投稿の表示を直すための情報だけを残す。"""
    values = {} if kind == "setup" else {"scope": card["values"]["scope"]}
    if kind == "notion":
        values["database"] = card["values"]["args"]["database"]
    closed = dict(ts=card["ts"], token=card["token"], values=values, result=text)
    with threadstate.edit(key) as state:
        state.setdefault(f"{kind}_cards", {})[owner] = closed
    return closed


def finish_card(client, key, owner, kind, card, text):
    channel, thread = key.split(":", 1)
    message_ts = card["ts"]
    if "result" not in card:
        save_card_result(key, owner, kind, card, text)
    try:
        updated = client.chat_update(channel=channel, ts=message_ts, text=text, blocks=[plain(text)])
        posted_ts(updated, channel, expected=message_ts)
    except Exception as exc:
        log.warning("%s card update failed (%s)", kind, type(exc).__name__)
        notice = "カードの表示を更新できませんでした。同じボタンを押すと結果だけを表示します。"
        slack_delivery.post_reply(client, channel, thread, notice)
        return CardReceipt(notice)
    matching_card(key, owner, kind, message_ts, card["token"])
    return CardReceipt(text, message_ts, updated=True)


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
                slack_delivery.post_reply(client, channel, thread, "接続を確認できません。同じボタンで結果をもう一度確認できます。")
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
            save_card_result(key, owner, "notion", card, unknown)
            return True

        try:
            text = notion.write(client, owner, channel, values["args"], current=current, consume=consume)
        except Exception as exc:
            if (slack_delivery.temporary(exc) or isinstance(exc, notion.NotionTemporaryError)) and match() == card:
                slack_delivery.post_reply(client, channel, thread,
                                          "接続を確認できず、更新前に止まりました。同じボタンでもう一度お試しください。")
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
        else:
            context["watch_notice"] = "このスレッドの自動返信を再開しました。" if watch["arguments"]["enabled"] else MENTIONS_ONLY
            answer = answer or context["watch_notice"]
    if not answer and not requests:
        if (Path(directory) / "figure.json").exists():
            return "作図の指定を読み取れませんでした。もう一度、図の書き出しを依頼してください。", []
        return "回答を読み取れませんでした。このスレッドで進み具合を確認してください。", []
    return answer or None, list(requests.values())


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
            receipt = experiments.preview(client, key, owner, model, effort, target, args, before_card=before_card)
        elif kind == "schedule":
            receipt = preview(client, key, owner, model, effort, target, args, rows, before_card=before_card)
        else:
            body = notion.write_preview(owner, key.split(":", 1)[0], args)
            receipt = show_card(
                client, key, owner, kind, title="Notion の変更を確認してください", body=body,
                choices=(("confirm", "ページを更新"), ("dismiss", "この案を見送る")),
                values={"scope": target, "args": args, "at": time.time()}, before_card=before_card)
            receipt = replace(receipt, text=body.splitlines()[0] + "（確認待ち）")
        return receipt, ""
    except ValueError as exc:
        return None, str(exc)
    except Exception as exc:
        log.warning("%s card unconfirmed (%s)", kind, type(exc).__name__)
        return None, "確認カードの送信を確認できませんでした。"
