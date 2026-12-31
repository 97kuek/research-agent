"""招待されたときだけ管理先か研究の作業場を設定し、同じチャンネルに案内を1回届ける。"""

import json
import logging
import tempfile
import threading
from pathlib import Path

from . import config, controls, model_updates, profiles, registry, reply_records, scheduler, sessions
from . import research_review, slack_delivery, slack_reader, threadstate, weekly_report
from .prompts import render
from .slack_blocks import actions, labeled, plain, posted_ts
from .usage import Usage

log = logging.getLogger(__name__)
_lock = threading.Lock()
_KEY = "_onboarding"
JOINS = ("channel_join", "group_join")
TITLE = "▶︎オンボーディング"
GUIDE = ("guide", "使い方を見る")
WAIT_FOR_ADMIN = ("まず管理者に、管理用チャンネルへ Research Agent を招待してもらってください。\n"
                  "設定が済んだら、ここで @Research Agent だけ送ると研究を始められます。")


def restore():
    if not config.ADMIN_CHANNEL_ID:
        config.ADMIN_CHANNEL_ID = threadstate.get(_KEY).get("admin", "")


def _research(info):
    channel = info["id"]
    entry = profiles.configured(info)
    folder = registry.lookup(channel)
    if folder is None and entry:
        if entry["profile"] != "research":
            return None
        folder = profiles.load("research", entry).work_dir
        if not folder.is_dir():
            raise ValueError("既存の作業場を確認できません。")
    if folder is None:
        reserved = [config.WORK_DIR, *(entry["work_dir"] for _, entry in profiles.entries() if "work_dir" in entry)]
        folder = registry.create(channel, info["name"], reserved=reserved)
    return folder


def _connection_help(admin, model=None, failure=None):
    """CLI の出力や例外には機密情報が含まれ得るため、確認できた状態だけ伝える。"""
    if not admin:
        return ("ここが研究チャンネルです。初回の応答を確認できませんでした。"
                "このスレッドで質問してみてください。返信が届かなければ、管理者にこの投稿を共有してください。")
    spec = config.MODELS.get(model, {})
    cli = {"claude": "Claude Code", "codex": "Codex CLI"}.get(spec.get("provider"), "CLI")
    label = spec.get("label", "モデル")
    if failure == "unavailable":
        reason = f"{cli} が見つかりません。"
    elif failure == "timeout":
        reason = f"{label} の応答が時間内に届きませんでした。"
    else:
        reason = f"{label} の応答を確認できませんでした。"
    return (f"ここが管理チャンネルです。{reason}\n"
            f"サーバーで {cli} のインストールとログインを確認し、このスレッドに質問を送ってください。")


def _opening(client, info, key, admin, run_turn):
    """初回は接続先や研究資料を開かず、チャンネルの情報だけで声をかける。"""
    channel, ts = key.split(":", 1)
    model = usage = None
    try:
        profile = profiles.from_info(info)
        if not profile or not run_turn:
            return _connection_help(admin), None
        model, effort = model_updates.defaults_for(channel, profile)
        details = {"用途": "管理" if admin else "研究", "チャンネル名": info["name"]}
        if not admin:
            details["既存の研究フォルダを指定済み"] = bool(profiles.configured(info))
        purpose = info.get("purpose") or {}
        if purpose.get("creator") in config.ALLOWED_USER_IDS and not slack_reader.contains_private_text(purpose.get("value", "")):
            details["チャンネルの目的"] = purpose.get("value", "")[:240]
        usage = Usage(key, model, effort, None, False, onboarding=True)
        with tempfile.TemporaryDirectory() as folder:
            isolated = profiles.Profile("onboarding", render("welcome"), '{"autoMemoryEnabled":false}',
                                        work_dir=Path(folder), effort=effort)
            text, _, failed = run_turn(client, channel, ts, json.dumps(details, ensure_ascii=False), None, model,
                                       isolated, usage, {"AGENT_THREAD": key}, 0)
        text = text.strip()
        if failed or not text or text == "(返答なし)":
            raise ValueError("初回の案内を確認できません。")
        if len(text) > 240 or slack_reader.contains_private_text(text):
            usage.finish(True)
            question = "ここが管理チャンネルです。何を試しますか？" if admin else "この研究で何を確かめたいですか？"
            return f"{config.MODELS[model]['label']} から応答がありました。\n{question}", None
        usage.finish(False)
        return text, usage.reply_id
    except Exception as exc:
        log.warning("welcome generation failed (%s)", type(exc).__name__)
        if usage:
            if not usage.failure:
                usage.failed(exc)
            usage.finish(True)
        return _connection_help(admin, model, usage.failure if usage else None), None


def _greet(client, info, ts, inviter, admin, run_turn):
    channel = info["id"]
    key = sessions.thread_key(channel, ts)
    message, reply_id = _opening(client, info, key, admin, run_turn)
    latest = slack_reader.internal_channel(client, channel)
    if (not latest or inviter not in config.ALLOWED_USER_IDS
            or admin != (channel == config.ADMIN_CHANNEL_ID) or profiles.from_info(latest) != profiles.from_info(info)):
        return
    state = threadstate.get(key)
    if state.get("turns") or state.get("context") or state.get("mentions_only"):
        return
    hello = f"こんにちは、<@{inviter}> さん！" if reply_id else f"<@{inviter}> さん、Slack に接続しました。"
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": hello, "verbatim": True}}, plain(message)]
    client = slack_delivery.without_retries(client)
    response = client.chat_postMessage(channel=channel, thread_ts=ts, text=hello + "\n" + message, mrkdwn=False,
                                       unfurl_links=False, unfurl_media=False, blocks=blocks)
    reply_ts = posted_ts(response, channel)
    threadstate.update(key, opening=message)
    if reply_id:
        reply_records.register(channel, ts, reply_ts, reply_id)


def intro(state, channel, profile):
    """最初の相談を始める。続きの質問と回答は通常の会話として両 CLI に引き継ぐ。"""
    if state.get("context"):
        return ""
    if state.get("admin_intro") and channel == config.ADMIN_CHANNEL_ID:
        text = render("admin_intro")
    elif state.get("research_intro") and profile.name == "research":
        text = render("research_intro")
    else:
        return ""
    if state.get("opening"):
        text += "\n最初に送った案内（参考）　" + json.dumps(state["opening"], ensure_ascii=False)
    return text


def joined(client, event, bot_user_id, *, run_turn=None):
    channel, inviter = event.get("channel"), event.get("inviter")
    if not channel or not bot_user_id or event.get("user") != bot_user_id or inviter not in config.ALLOWED_USER_IDS:
        return
    _start(client, channel, inviter, run_turn=run_turn)


def _register(channel, ts, sent):
    """Slack が確認した親投稿だけを、メンションなしで返信できるスレッドにする。"""
    key = sessions.thread_key(channel, ts)
    if sent[channel] != ts:
        sent[channel] = ts
        threadstate.update(_KEY, welcome=sent)
    if not sessions.is_registered(key):
        admin = channel == config.ADMIN_CHANNEL_ID
        threadstate.update(key, admin_intro=admin, research_intro=not admin)
        sessions.register(key)


def _notice(admin):
    """モデルの応答が届かなくても、投稿の公開範囲と自動処理は最初のカードで知らせる。"""
    lines = ["依頼、添付、返信はこのチャンネルの参加者に見えます。"]
    if config.ADMIN_USER_IDS:
        lines.append("・毎晩0時に、新しい研究記録や会話を振り返ります。")
    if not admin:
        lines.append("・週報は毎週金曜19時が初期設定です。招待した人が「週報を止めて」と頼めます。")
    if len(lines) > 1:
        lines.insert(1, f"自動処理（{config.SCHEDULE_TIMEZONE}）")
        lines.append("自動処理にもモデルの利用枠を使い、契約によっては料金がかかります。")
    return "\n".join(lines)


def _start(client, channel, inviter, *, expected=None, run_turn=None):
    # 同じ招待の参加イベントと参加メッセージが別々のスレッドで届くことがある。
    with _lock:
        state = threadstate.get(_KEY)
        sent = state.get("welcome", {})
        if channel in sent:
            return
        if expected and expected != ("research" if config.ADMIN_CHANNEL_ID else "admin"):
            # 表示後に管理先が変わった。古いボタンでは進めず、現在の選択肢を出し直す。
            return help_menu(client, channel, inviter)
        info = slack_reader.internal_channel(client, channel)
        if not info or not info.get("name"):
            return
        admin = not config.ADMIN_CHANNEL_ID or channel == config.ADMIN_CHANNEL_ID
        if admin and config.ADMIN_USER_IDS and inviter not in config.ADMIN_USER_IDS:
            # 招待イベントが二重に届く場合も、案内は本人に一度だけ。
            key = channel + ":setup"
            if threadstate.get(key).get("notified") != inviter:
                text = ("管理チャンネルです。使い方は @Research Agent だけ送ると確認できます。"
                        if config.ADMIN_CHANNEL_ID else WAIT_FOR_ADMIN)
                client.chat_postEphemeral(user=inviter, channel=channel, text=text)
                threadstate.update(key, notified=inviter)
            return
        if not config.ADMIN_CHANNEL_ID:
            threadstate.update(_KEY, admin=channel)
            config.ADMIN_CHANNEL_ID = channel
            scheduler.sync_review(controls.store())
        try:
            if not admin and _research(info) is None:
                return
        except (OSError, ValueError) as exc:
            log.warning("workspace unavailable for %s (%s)", channel, type(exc).__name__)
            threadstate.update(channel + ":setup", blocked=True)
            client.chat_postEphemeral(user=inviter, channel=channel, text=(
                "研究フォルダを作成できません。既存フォルダを使う場合は管理者が config/channels.local.toml に"
                "接続先を設定してください。設定後に Research Agent をメンションしてください。"))
            return
        # 招待者が週報の登録者。案内の送信結果や、後で案内を開いた人には依存しない。
        if not admin and (profile := profiles.from_info(info)) and profile.research:
            scope = controls.scope(profile)
            if weekly_report.remember_inviter(channel, inviter, scope):
                research_review.track(channel, inviter, scope)
                try:
                    weekly_report.register(controls.store(), channel, inviter, profile)
                except Exception as exc:
                    log.warning("週報は次の定期確認で登録します (%s)", type(exc).__name__)
        # 成否が分からない投稿の再送を避ける。案内はメンションだけで再表示できる。
        sent[channel] = None
        threadstate.update(_KEY, welcome=sent)
        try:
            response = slack_delivery.without_retries(client).chat_postMessage(
                channel=channel, text=TITLE, mrkdwn=False,
                blocks=[plain(TITLE), plain(_notice(admin)), actions("setup", channel, (GUIDE,))])
            ts = posted_ts(response, channel)
        except Exception as exc:
            if slack_delivery.not_sent(exc):
                del sent[channel]
                threadstate.update(_KEY, welcome=sent)
            log.warning("welcome unconfirmed for %s (%s)", channel, type(exc).__name__)
            return
        _register(channel, ts, sent)
    # モデルや Slack を待っている間に、別のチャンネルの招待も受け付ける。
    try:
        _greet(client, info, ts, inviter, admin, run_turn)
    except Exception as exc:
        log.warning("welcome reply unconfirmed for %s (%s)", channel, type(exc).__name__)


def _guide(admin, profile):
    if not admin:
        if not profile.experiments:
            return labeled("例", "@Research Agent この研究で最初に読むとよい論文を教えて")
        return (labeled("例", "@Research Agent この結果から何が分かる？ 次に何を確かめたらいい？")
                + "\n\n実験案の「開始」を押すと、専用スレッドに結果が届きます。")
    if not config.ADMIN_USER_IDS:
        return ("ここが管理チャンネルです。承認する人は未設定です。\n"
                "サーバーの ADMIN_USER_IDS に管理者の Slack メンバー ID を設定してください。\n\n"
                + labeled("例", "@Research Agent 研究チャンネルの作り方を教えて"))
    return ("ここで管理者が改善案や既定モデルの変更を確認できます。\n\n"
            + labeled("例", "@Research Agent 今後は実験結果を表にまとめてほしい")
            + "\n\n研究を始めるときは、そのチャンネルに Research Agent を招待してください。")


def _recover_welcome(channel, message):
    # 投稿直後に停止した場合は、本人が開いた実物の親投稿からだけ復旧する。
    ts = message.get("ts")
    if message.get("text") == TITLE and ts and message.get("thread_ts", ts) == ts:
        with _lock:
            sent = threadstate.get(_KEY).get("welcome", {})
            if channel in sent and sent[channel] in (None, ts):
                _register(channel, ts, sent)


def help_menu(client, channel, owner, *, welcome=None):
    """メンションだけの投稿と初回案内のボタンから、同じ本人用の案内を開く。"""
    if owner not in config.ALLOWED_USER_IDS:
        return False
    info = slack_reader.internal_channel(client, channel)
    if not info:
        return False
    profile = profiles.from_info(info)
    admin = channel == config.ADMIN_CHANNEL_ID
    research = profile and profile.research
    choices = []
    if admin or research:
        if welcome:
            _recover_welcome(channel, welcome)
        text = _guide(admin, profile) + "\n\n初回案内のスレッドではメンションを省けます。"
        text += "\n\n" + _notice(admin)
        if research:
            note = "実験条件と測定値は実験ノートに自動記録します。" if profile.experiments else "過去の実験ノートを参照できます。"
            text += "\n\n" + labeled("研究フォルダ", profile.work_dir) + "\n問いと方針は AGENTS.md に残します。\n" + note
    elif welcome is not None or profiles.configured(info):
        return False
    elif config.ADMIN_CHANNEL_ID:
        text = "チャンネル名で研究フォルダを作り、この研究の記録を始めます。"
        choices.append(("research", "研究フォルダを作る"))
    elif not config.ADMIN_USER_IDS or owner in config.ADMIN_USER_IDS:
        text = "最初のチャンネルで、改善案や既定モデルの変更を確認できます。"
        choices.append(("admin", "管理チャンネルにする"))
    else:
        text = WAIT_FOR_ADMIN
    blocks = [plain(text)]
    if choices:
        blocks.append(actions("setup", channel, choices))
    client.chat_postEphemeral(user=owner, channel=channel, text=text, blocks=blocks)
    return True


def respond(client, body, *, run_turn=None):
    channel, owner = body["channel"]["id"], body["user"]["id"]
    action = body["actions"][0]
    if owner not in config.ALLOWED_USER_IDS or action.get("value") != channel:
        return
    if action["action_id"] in ("setup_research", "setup_admin"):
        return _start(client, channel, owner, expected=action["action_id"].removeprefix("setup_"),
                      run_turn=run_turn)
    if action["action_id"] == "setup_guide":
        return help_menu(client, channel, owner, welcome=body.get("message", {}))
