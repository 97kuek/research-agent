"""対話中のツールが作った案を、依頼者と管理者がそれぞれ確認する。"""

import hashlib
import json
import logging
import secrets
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, jobs, model_updates, notion, profiles, request_tools, slack_reader, threadstate
from .improvements import Improvements
from .slack_blocks import actions, plain, publish_card

log = logging.getLogger(__name__)
_ACTIONS = {"save": "登録", "update": "変更", "pause": "一時停止", "resume": "再開", "delete": "削除"}


def store():
    return jobs.Store(threadstate.THREADS_FILE.with_name("jobs.sqlite3"))


def improvements():
    return Improvements(threadstate.THREADS_FILE.with_name("improvements.sqlite3"),
                        config.ADMIN_CHANNEL_ID, config.ADMIN_USER_IDS)


def improved(profile, channel):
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
    fields = [str(profile.work_dir.resolve()), profile.name, json.dumps(settings, ensure_ascii=False),
              guard.read_text() if profile.guard else ""]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def prepare(directory, owner, channel, thread, target, *, experiments=False, paper=False, mentions_only=False,
            notion_access=None):
    """実行先や権限を決める情報は bot 側に残す。予定は本人の同じスレッド分だけ。"""
    rows = [row for row in store().list(owner, channel, thread) if row["scope"] == target]
    by_id = {row["id"]: row for row in rows}
    fields = ("task", "cron", "timezone", "lead_minutes", "model", "effort")
    context = {
        "mentions_only": mentions_only,
        "improvements": bool(config.ADMIN_CHANNEL_ID and config.ADMIN_USER_IDS),
        "experiments": experiments,
        "paper": paper,
        "jobs": [{k: row[k] for k in ("id", "active", *fields)} for row in rows],
        "timezone": config.SCHEDULE_TIMEZONE,
    }
    if notion_access is not None:
        # 保存先の名前は必要なときにだけ検索し、予定には登録された1件だけを渡す。
        context["notion"] = {}
        context["notion_search"] = notion_access
    for job, row in zip(context["jobs"], rows):
        if row.get("notion"):
            job["notion"] = row["notion"]
        if "last_status" in row:
            job.update(last_status=row["last_status"], last_due_at=_when(row["last_due_at"], row["timezone"]))
    card = _cards(f"{channel}:{thread}", "schedule").get(owner, {})
    values = card.get("values", {})
    previous = by_id.get(values.get("job_id"))
    new = card.get("action") == "save" and "job_id" not in values
    update = (card.get("action") == "update" and previous is not None
              and values.get("revision") == previous["revision"])
    if ((new or update) and card.get("ts") and card.get("token") and values.get("owner") == owner
            and values.get("channel") == channel and values.get("thread") == thread
            and values.get("scope") == target and all(k in values for k in fields)):
        context["pending_schedule"] = {k: values[k] for k in fields}
        if "notion" in values:
            context["pending_schedule"]["notion"] = values["notion"] or "none"
        if previous:
            context["pending_schedule"]["job_id"] = previous["id"]
    (Path(directory) / "context.json").write_text(json.dumps(context, ensure_ascii=False))
    return context, by_id


def readable_experiment(run, channel, allowed, target):
    """会話の引き継ぎと Slack 検索で実験記録の参照範囲をそろえる。"""
    return bool(run and run.get("channel") == channel and run.get("owner") in allowed
                and run.get("scope") == target)


def reader(client, channel, owner, allowed, target, directory, context, env, *, connection=None):
    """モデルにチャンネルや閲覧者を指定させない。実験の背景も参照したときだけ渡す。"""
    def experiment(key):
        run = threadstate.get(key).get("experiment")
        if readable_experiment(run, channel, allowed, target):
            return {field: run[field] for field in ("question", "source_thread") if run.get(field)}

    def read(name, args):
        if owner not in allowed:
            raise ValueError("依頼者の権限を確認できません。")
        if name in request_tools.NOTION_TOOLS:
            def current():
                return notion.connection(owner) == connection and scope(profiles.current(client, channel)) == target

            if name != "manage_notion" and (not connection or not current()):
                raise ValueError("Notion の接続が変わりました。")
            return notion.tool(client, owner, channel, name, args, current=current)
        if name == "search_slack":
            return slack_reader.search_slack(client, channel, allowed, **args)
        if name == "read_thread":
            return slack_reader.read_thread(client, channel, allowed, experiment=experiment, **args)
        raise ValueError("研究チャンネルの読み取りツールを指定してください。")

    key = env[request_tools.READER_KEY] = secrets.token_hex(32)
    return request_tools.serve_reader(directory, context, key, read)


def _when(timestamp, timezone):
    return datetime.fromtimestamp(timestamp, ZoneInfo(timezone)).strftime("%Y/%m/%d %H:%M")


def _description(values):
    timing = jobs.describe(values["cron"])
    lead = values["lead_minutes"]
    note = f"に配信予定、{lead}分前に開始" if lead else "に開始"
    text = (f"{values['task']}\n{timing}{note}（{values['timezone']}）\n"
            f"{config.MODELS[values['model']]['label']}（{values['effort']}）")
    if values.get("notion"):
        try:
            binding, add = notion.grant(values["owner"], values["channel"], values["notion"])
            text += f"\nNotion「{binding.name}」　" + ("閲覧・新規追加" if add else "閲覧のみ")
        except ValueError:
            text += "\nNotion の連携が解除されています。"
    return text


class CardDeliveryError(ValueError):
    """Slack で提案の表示を確認できなかった。"""


def _cards(key, kind):
    state = threadstate.get(key)
    cards = state.get(f"{kind}_cards", {})
    # 更新前に提案した実験も同じ投稿とボタンで引き継ぐ。
    if kind == "experiment" and (run := state.get("experiment_card")):
        cards[run["owner"]] = dict(ts=run.pop("card"), token=run.pop("id"), values=run)
        threadstate.update(key, experiment_card=None, experiment_cards=cards)
    return cards


def show_card(client, key, owner, kind, *, title, body, choices, values, action=None):
    """呼び出し側で同じ種類の提案とボタン操作を直列化する。"""
    channel, thread = key.split(":", 1)
    cards = _cards(key, kind)
    ts = cards.get(owner, {}).get("ts")
    token = secrets.token_hex(16)
    blocks = [plain(body), actions(kind, token, choices)]
    if ts:
        # Slack が更新した直後に通信が切れても、旧条件での実行は許可しない。
        cards[owner] = {"ts": ts}
        threadstate.update(key, **{f"{kind}_cards": cards})
    try:
        ts = publish_card(client, channel, thread, ts, text=title, blocks=blocks)
    except Exception as exc:
        log.warning("%s card unconfirmed (%s)", kind, type(exc).__name__)
        raise CardDeliveryError("カードの表示を確認できませんでした。もう一度提案を依頼してください。") from None
    cards[owner] = dict(token=token, ts=ts, values=values, action=action)
    threadstate.update(key, **{f"{kind}_cards": cards})


def matching_card(key, owner, kind, ts, token, *, consume=True):
    cards = _cards(key, kind)
    card = cards.get(owner)
    if not card or not token or card["ts"] != ts or card.get("token") != token:
        return None
    if consume:
        del cards[owner]
        threadstate.update(key, **{f"{kind}_cards": cards})
    return card


def preview(client, key, owner, model, effort, target, args, rows):
    """確認カードには実行する内容を全文載せ、ボタンに操作や依頼本文を持たせない。"""
    channel, thread = key.split(":", 1)
    previous = rows.get(args.get("job_id"))
    action = args.get("action", "update" if previous else "save")
    values = dict(owner=owner, channel=channel, thread=thread, scope=target)
    if previous:
        values.update(job_id=previous["id"], revision=previous["revision"])
    if action in ("save", "update"):
        model = args.get("model", (previous or {}).get("model") or model).lower()
        effort = args.get("effort", (previous or {}).get("effort") or effort).lower()
        if model not in config.MODELS or effort not in config.EFFORTS:
            raise ValueError("モデル名とエフォートを確認してください。")
        due = jobs.next_time(args["cron"], args["timezone"], args["lead_minutes"], time.time())
        values.update(**{k: args[k] for k in ("cron", "timezone", "lead_minutes", "task")},
                      model=model, effort=effort)
        if args.get("notion", "none") != "none":
            notion.grant(owner, channel, args["notion"])
            values["notion"] = args["notion"]
        elif previous and previous.get("notion"):
            values["notion"] = ""
        text = _description(values)
        if previous:
            text = f"変更前\n{_description(previous)}\n変更後\n{text}"
        text += "\n" + ("一時停止中" if previous and not previous["active"] else f"次回予定　{_when(due, values['timezone'])}")
    else:
        text = _description(previous)
        if action != "resume":
            text += "\n今後の実行を止めます。すでに開始した処理は続きます。"
    label = _ACTIONS[action]
    title = f"定期実行の{label}を確認してください"
    choices = (("confirm", label + "する"), ("dismiss", "取り消す"))
    show_card(client, key, owner, "schedule", title=title, body=title + "\n" + text,
              choices=choices, values=values, action=action)


def respond(client, key, owner, message_ts, action):
    """呼び出し側で許可利用者を照合し、スレッドのロックを持って操作する。"""
    confirm = action["action_id"] == "schedule_confirm"
    if confirm:
        # Slack の一時的な障害で作業場を確認できなければ、本人が同じカードで再試行できる。
        if not matching_card(key, owner, "schedule", message_ts, action.get("value"), consume=False):
            return
        channel, thread = key.split(":", 1)
        profile = profiles.for_channel(client, channel)
        if profile is None:
            client.chat_postEphemeral(channel=channel, thread_ts=thread, user=owner,
                                      text="作業場を確認できません。時間をおいてもう一度ボタンを押してください。")
            return
    card = matching_card(key, owner, "schedule", message_ts, action.get("value"))
    if not card:
        return
    values, operation = card["values"], card["action"]
    text = "定期実行の操作を取り消しました。"
    if confirm:
        try:
            if scope(profile) != values.get("scope"):
                raise ValueError("作業場か権限が変わりました。改めて依頼してください。")
            if operation in ("save", "update"):
                if values.get("notion"):
                    notion.grant(owner, channel, values["notion"])
                row = store().save(**values, now=time.time())
            else:
                values.pop("scope")
                row = store().change(**values, action=operation, now=time.time())
            text = f"定期実行を{_ACTIONS[operation]}しました。\n{_description(row)}"
            if row["active"]:
                text += "\n次回予定　" + _when(row["next_at"], row["timezone"])
            elif operation != "delete":
                text += "\n一時停止中"
        except ValueError as exc:
            text = str(exc)
    client.chat_update(channel=values["channel"], ts=message_ts, text=text, blocks=[plain(text)])


def respond_notion(client, key, owner, message_ts, action):
    """既存の列を変更する場合だけ、本人が見た内容を一度だけ反映する。"""
    card = matching_card(key, owner, "notion", message_ts, action.get("value"))
    if not card:
        return
    channel, _ = key.split(":", 1)
    text = "更新を取り消しました。"
    if action["action_id"] == "notion_confirm":
        values = card["values"]
        try:
            profile = profiles.current(client, channel)
            if not profile or scope(profile) != values["scope"] or time.time() - values["at"] > 3600:
                text = "期限か権限が変わりました。更新内容を再確認してください。"
            else:
                text = notion.write(client, owner, channel, values["args"])
        except Exception as exc:
            log.warning("Notion update unconfirmed (%s)", type(exc).__name__)
            text = "更新を確認できません。Notion で対象のページを確認してください。"
    client.chat_update(channel=channel, ts=message_ts, text=text, blocks=[plain(text)])


def prepare_reply(client, key, ts, directory, context, answer):
    """本文と提案を分ける。実験の開始カードだけで答えられるときは本文を省く。"""
    try:
        requests = {item["name"]: item for item in request_tools.read_requests(Path(directory), context)}
    except ValueError:
        return "提案の内容を読み取れなかったため、設定は変更していません。", []
    if experiment := requests.get("propose_experiment"):
        include_answer = experiment["arguments"].pop("include_answer", False)
        if len(requests) == 1 and not include_answer:
            return None, [experiment]
    if watch := requests.pop("set_thread_watch", None):
        if not threadstate.set_watch(key, ts, **watch["arguments"]):
            answer = "新しい依頼で指定した返信範囲を維持しています。"
    change = requests.pop("propose_default_model", None)
    remaining = list(requests.values())
    if not change:
        return answer, remaining
    args = change["arguments"]
    # 管理先への送信開始後に中断しても、同じ依頼を自動で再実行しない。
    threadstate.end_turn(key, ts)
    try:
        status = model_updates.request(client, key.split(":", 1)[0], args.get("model"), args.get("effort"))
    except Exception as exc:
        log.warning("default model proposal unconfirmed (%s)", type(exc).__name__)
        status = "管理チャンネルへの送信を確認できませんでした。既定は変えていません。"
    if args.get("include_answer") or remaining:
        status += "\n\n" + answer
    return status, remaining


def submit(client, key, owner, model, effort, target, requests, rows):
    """モデルは提案のみを作る。宛先、所有者、確認済みの版は Slack の依頼から確定する。"""
    channel, thread = key.split(":", 1)
    notices = []
    for item in requests:
        args = item["arguments"]
        if item["name"] == "prepare_paper_figure":
            from . import experiments
            try:
                notices.append(experiments.publish_figure(client, key, owner, target, args))
            except ValueError as exc:
                notices.append(str(exc))
        elif item["name"] == "propose_notion_change":
            try:
                text = notion.write_preview(owner, channel, args)
                show_card(client, key, owner, "notion", title="Notion の変更を確認してください", body=text,
                          choices=(("confirm", "更新する"), ("dismiss", "取り消す")),
                          values={"scope": target, "args": args, "at": time.time()})
            except ValueError as exc:
                notices.append(str(exc))
        elif item["name"] == "propose_improvement":
            if notice := improvements().propose(client, channel=channel, thread=thread, owner=owner, **args):
                notices.append(notice)
        elif item["name"] in ("schedule_task", "manage_task"):
            try:
                preview(client, key, owner, model, effort, target, args, rows)
            except CardDeliveryError as exc:
                notices.append(str(exc))
            except ValueError:
                notices.append("予定を作れませんでした。日時、タイムゾーン、モデル、エフォートを確認してください。")
    return "\n".join(notices)
