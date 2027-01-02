"""招待されたときだけ管理先か研究の作業場を設定し、同じチャンネルに案内を1回届ける。"""

import json
import logging
import threading

from . import config, controls, isolated, model_updates, profiles, prompts, registry, reply_records, scheduler, sessions
from . import research_review, slack_delivery, slack_reader, threadstate, weekly_report
from .prompts import render
from .slack_blocks import plain, posted_ts, context_line
from .usage import Usage

log = logging.getLogger(__name__)
_lock = threading.RLock()
_KEY = "_onboarding"
JOINS = ("channel_join", "group_join")
TITLE = "▶︎オンボーディング"
WAIT_FOR_ADMIN = ("まず管理者に、管理用チャンネルへ Research Agent を招待してもらってください。\n"
                  "設定が済んだら、ここで @Research Agent に最初の依頼を送ってください。")


def restore():
    if not config.ADMIN_CHANNEL_ID:
        config.ADMIN_CHANNEL_ID = threadstate.get(_KEY).get("admin", "")


def _research(info):
    """明示した作業場か、自動作成した研究かを案内と週報で共用する。"""
    channel = info["id"]
    if registry.lookup(channel) is None:
        if entry := profiles.configured(info):
            if entry["profile"] != "research":
                return None, False
            profile = profiles.load("research", entry)
            if not profile.work_dir.is_dir():
                raise ValueError("既存の作業場を確認できません。")
            return profile, True
        reserved = [config.WORK_DIR, *(entry["work_dir"] for _, entry in profiles.entries() if "work_dir" in entry)]
        registry.create(channel, info["name"], reserved=reserved)
    return profiles.from_info(info), False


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


def _welcome(text):
    text = text.strip()
    if not text or text == "(返答なし)":
        raise ValueError("初回の案内を確認できません。")
    if len(text) > 240 or slack_reader.contains_private_text(text):
        return None
    return text


@prompts.track()
def _opening(info, key, admin, profile, configured):
    """初回は接続先や研究資料を開かず、チャンネルの情報だけで声をかける。"""
    model = usage = None
    try:
        model, effort = model_updates.defaults_for(info["id"], profile, register=True)
        details = {"用途": "管理" if admin else "研究", "チャンネル名": info["name"]}
        if not admin:
            details["既存の研究フォルダを指定済み"] = configured
        purpose = info.get("purpose") or {}
        if purpose.get("creator") in config.ALLOWED_USER_IDS and not slack_reader.contains_private_text(purpose.get("value", "")):
            details["チャンネルの目的"] = purpose.get("value", "")[:240]
        prompt = render("welcome")
        payload = json.dumps(details, ensure_ascii=False)
        usage = Usage(key, model, effort, task="onboarding")
        text = isolated.run(usage, prompt, payload, _welcome)
        if text is None:
            question = "ここが管理チャンネルです。何を試しますか？" if admin else "この研究で何を確かめたいですか？"
            return f"{config.MODELS[model]['label']} から応答がありました。\n{question}", None
        return text, usage
    except Exception as exc:
        log.warning("welcome generation failed (%s)", type(exc).__name__)
        return _connection_help(admin, model, usage.failure if usage else None), None


def _greet(client, info, ts, inviter, admin, profile, configured):
    channel = info["id"]
    key = sessions.thread_key(channel, ts)
    message, usage = _opening(info, key, admin, profile, configured)
    latest = slack_reader.internal_channel(client, channel)
    if (not latest or inviter not in config.ALLOWED_USER_IDS
            or admin != (channel == config.ADMIN_CHANNEL_ID) or profiles.from_info(latest) != profile):
        return
    state = threadstate.get(key)
    if state.get("turns") or state.get("context") or state.get("mentions_only"):
        return
    hello = f"こんにちは、<@{inviter}> さん！" if usage else f"<@{inviter}> さん、Slack に接続しました。"
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": hello, "verbatim": True}}, plain(message)]
    if usage:
        blocks.append(context_line(usage.footer))
    client = slack_delivery.without_retries(client)
    response = client.chat_postMessage(channel=channel, thread_ts=ts, text=hello + "\n" + message, mrkdwn=False,
                                       unfurl_links=False, unfurl_media=False, blocks=blocks)
    reply_ts = posted_ts(response, channel)
    threadstate.update(key, opening=message)
    if usage:
        reply_records.register(channel, ts, reply_ts, usage.reply_id)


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


def joined(client, event, bot_user_id):
    channel, inviter = event.get("channel"), event.get("inviter")
    if not channel or not bot_user_id or event.get("user") != bot_user_id or inviter not in config.ALLOWED_USER_IDS:
        return
    _start(client, channel, inviter)


def _notice(admin):
    """モデルの応答が届かなくても、投稿の公開範囲と自動処理は最初のカードで知らせる。"""
    lines = ["依頼、添付、返信はこのチャンネルの参加者に見えます。"]
    if config.ADMIN_USER_IDS:
        lines.append(f"自動処理（{config.SCHEDULE_TIMEZONE}）")
        lines.append("・毎晩0時に、新しい研究記録や会話を振り返ります。")
        if admin:
            lines.append("・毎週金曜19時に、全研究の合計を週報でお届けします。")
        lines.append("振り返りにはモデルの利用枠を使い、契約によっては料金がかかります。")
    return "\n".join(lines)


def ready_for_request(client, channel, owner, thread):
    """管理先やフォルダの設定待ちだった招待を、最初の依頼を受けた時点で再開する。"""
    if channel == config.ADMIN_CHANNEL_ID or not threadstate.get(channel + ":setup"):
        return True
    if channel in threadstate.get(_KEY).get("welcome", {}):
        return True
    if not config.ADMIN_CHANNEL_ID:
        offer_setup(client, channel, owner, thread=thread)
        return False
    return _start(client, channel, owner, request_thread=thread)


def _wait_for_admin(client, channel, inviter, thread):
    """招待通知が届かなかった場合も、最初に相談した人から設定を再開できるようにする。"""
    with threadstate.edit(channel + ":setup") as setup:
        setup.setdefault("inviter", setup.get("notified") or inviter)
    return slack_delivery.post_reply(client, channel, thread, WAIT_FOR_ADMIN)


def _finish_setup_cards(client, channel, admin):
    """別スレッドの案内も含め、初期設定が済んだチャンネルのボタンを閉じる。"""
    text = "管理チャンネルに設定しました。" if admin else "このチャンネルで研究を始められます。"
    for key, state in threadstate.channel_threads(channel, "setup_cards").items():
        for owner, card in state["setup_cards"].items():
            if not card.get("token") or "result" in card:
                continue
            try:
                controls.finish_card(client, key, owner, "setup", card, text)
            except Exception as exc:
                log.warning("setup result unconfirmed (%s)", type(exc).__name__)


def _start(client, channel, inviter, *, proposal=None, request_thread=None):
    # 同じ招待の参加イベントと参加メッセージが別々のスレッドで届くことがある。
    with _lock:
        state = threadstate.get(_KEY)
        sent = state.get("welcome", {})
        thread = request_thread
        if proposal:
            thread, ts, action = proposal
            key = sessions.thread_key(channel, thread)
            card = controls.matching_card(key, inviter, "setup", ts, action.get("value"), consume=False)
            if not card or ("result" not in card and action["action_id"] != "setup_" + card["action"]):
                return
        elif channel in sent:
            return True
        try:
            info = slack_reader.internal_channel(client, channel)
        except Exception as exc:
            log.warning("setup channel unavailable for %s (%s)", channel, type(exc).__name__)
            return
        if not info or not info.get("name"):
            return
        admin = not config.ADMIN_CHANNEL_ID or channel == config.ADMIN_CHANNEL_ID
        if proposal:
            if "result" in card:
                return controls.finish_card(client, key, inviter, "setup", card, card["result"])
            if channel in sent:
                return controls.finish_card(client, key, inviter, "setup", card, "このチャンネルは設定済みです。")
            if card["action"] != ("admin" if admin else "research"):
                # 表示後に管理先が変わった。古いボタンでは進めず、現在の選択肢を出し直す。
                return offer_setup(client, channel, inviter, thread=thread)
        setup = threadstate.get(channel + ":setup")
        # 旧版の notified にも、管理先の確定を待っていた最初の招待者が入っている。
        owner = setup.get("inviter") or setup.get("notified")
        if admin and config.ADMIN_USER_IDS and inviter not in config.ADMIN_USER_IDS:
            if config.ADMIN_CHANNEL_ID or proposal:
                return
            # 管理先が決まる前の招待者を残し、参加イベントが重なっても案内は1回にする。
            if not owner:
                _wait_for_admin(client, channel, inviter, thread)
            return
        try:
            profile, configured = (profiles.from_info(info, setup_admin=True), False) if admin else _research(info)
            if not profile:
                return
        except (OSError, ValueError) as exc:
            log.warning("workspace unavailable for %s (%s)", channel, type(exc).__name__)
            if admin:
                slack_delivery.post_reply(client, channel, thread, "管理用の設定を確認できません。時間をおいてもう一度お試しください。")
                return
            threadstate.update(channel + ":setup", blocked=True, inviter=owner or inviter)
            slack_delivery.post_reply(client, channel, thread, (
                "研究フォルダを作成できません。既存フォルダを使う場合は管理者が config/channels.local.toml に"
                "接続先を設定してください。設定後に Research Agent をメンションしてください。"))
            return
        if not config.ADMIN_CHANNEL_ID:
            threadstate.update(_KEY, admin=channel)
            config.ADMIN_CHANNEL_ID = channel
            scheduler.sync_defaults(controls.store())
        if admin:
            try:
                weekly_report.register(controls.store(), channel, inviter, profile)
            except Exception as exc:
                log.warning("週報は次の定期確認で登録します (%s)", type(exc).__name__)
        elif profile.research:
            owner = owner or inviter
            scope = controls.scope(profile)
            if weekly_report.remember_inviter(channel, owner, scope) and owner in config.ALLOWED_USER_IDS:
                research_review.track(channel, owner, scope)
        # 成否が分からない投稿の再送を避ける。相談はメンションと本文で始められる。
        sent[channel] = None
        threadstate.update(_KEY, welcome=sent)
        _finish_setup_cards(client, channel, admin)
        try:
            if request_thread:
                # 先に依頼が届いていれば、同じスレッドで案内し、挨拶用のモデル呼び出しを省く。
                slack_delivery.post_reply(client, channel, request_thread, _notice(admin))
                ts = request_thread
            else:
                response = slack_delivery.without_retries(client).chat_postMessage(
                    channel=channel, text=TITLE, mrkdwn=False,
                    blocks=[plain(TITLE), plain(_notice(admin))])
                ts = posted_ts(response, channel)
        except Exception as exc:
            if slack_delivery.not_sent(exc):
                del sent[channel]
                threadstate.update(_KEY, welcome=sent)
            log.warning("welcome unconfirmed for %s (%s)", channel, type(exc).__name__)
            return True
        sent[channel] = ts
        threadstate.update(_KEY, welcome=sent)
        if request_thread:
            return True
        key = sessions.thread_key(channel, ts)
        if not sessions.is_registered(key):
            threadstate.update(key, admin_intro=admin, research_intro=not admin)
            sessions.register(key)
    # モデルや Slack を待っている間に、別のチャンネルの招待も受け付ける。
    try:
        _greet(client, info, ts, inviter, admin, profile, configured)
    except Exception as exc:
        log.warning("welcome reply unconfirmed for %s (%s)", channel, type(exc).__name__)
    return True


def offer_setup(client, channel, owner, *, thread):
    """招待を受け取れなかったチャンネルで、メンションだけ届いたときに初期設定を補う。"""
    if owner not in config.ALLOWED_USER_IDS or channel == config.ADMIN_CHANNEL_ID:
        return
    if config.ADMIN_CHANNEL_ID and threadstate.get(channel + ":setup").get("blocked"):
        return _start(client, channel, owner)
    info = slack_reader.internal_channel(client, channel)
    if not info or profiles.configured(info) or registry.lookup(channel):
        return
    if config.ADMIN_CHANNEL_ID:
        text = "チャンネル名で研究フォルダを作り、この研究の記録を始めます。"
        choice = ("research", "研究フォルダを作る")
    elif not config.ADMIN_USER_IDS or owner in config.ADMIN_USER_IDS:
        text = "最初のチャンネルで、改善案や既定モデルの変更を確認できます。"
        choice = ("admin", "管理チャンネルにする")
    else:
        return _wait_for_admin(client, channel, owner, thread)
    with _lock:
        if channel not in threadstate.get(_KEY).get("welcome", {}):
            controls.show_card(client, sessions.thread_key(channel, thread), owner, "setup",
                               title=text, body=text, choices=[choice], values={}, action=choice[0])


def respond(client, body):
    channel, owner = body["channel"]["id"], body["user"]["id"]
    action = body["actions"][0]
    message = body.get("message", {})
    if owner not in config.ALLOWED_USER_IDS or not message.get("thread_ts") or not message.get("ts"):
        return
    if action["action_id"] in ("setup_research", "setup_admin"):
        return _start(client, channel, owner, proposal=(message["thread_ts"], message["ts"], action))
