"""招待されたときだけ管理先か研究の作業場を設定し、同じチャンネルに案内を1回届ける。"""

import logging
import threading

from . import config, controls, notion, profiles, registry, scheduler, sessions, slack_delivery, slack_reader, threadstate
from .slack_blocks import actions, plain, posted_ts

log = logging.getLogger(__name__)
_lock = threading.Lock()
_KEY = "_onboarding"
JOINS = ("channel_join", "group_join")


def restore():
    if not config.ADMIN_CHANNEL_ID:
        config.ADMIN_CHANNEL_ID = threadstate.get(_KEY).get("admin", "")


def _admin():
    permissions = ("改善案と既定モデルの変更は、ここで管理者が確認できます。"
                   if config.ADMIN_USER_IDS else
                   "承認する人は未設定です。サーバーの ADMIN_USER_IDS に管理者の Slack メンバー ID を設定してください。")
    return ("ここが管理チャンネルです。\n" + permissions +
            "\n次は、研究ごとのチャンネルに Research Agent を招待してください。"), (("guide", "研究の始め方"),)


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
    return (f"研究フォルダ　{folder.name}\nこの研究で、何を確かめたいですか？\n"
            "このスレッドに一文で返信してください。目的と、最初に試すことを一緒に整理します。"), (
                ("files", "記録の場所"), ("notion", "Notion を接続"))


def joined(client, event, bot_user_id):
    channel, inviter = event.get("channel"), event.get("inviter")
    if not channel or not bot_user_id or event.get("user") != bot_user_id or inviter not in config.ALLOWED_USER_IDS:
        return
    _start(client, channel, inviter)


def _start(client, channel, inviter, *, expected=None):
    # 同じ招待の参加イベントと参加メッセージが別々のスレッドで届くことがある。
    with _lock:
        state = threadstate.get(_KEY)
        sent = state.get("welcome", {})
        if channel in sent:
            return
        if expected and expected != ("research" if config.ADMIN_CHANNEL_ID else "admin"):
            return
        info = slack_reader.member_channel(client, channel)
        if not info or not info.get("name") or info.get("is_ext_shared") is not False:
            return
        if not config.ADMIN_CHANNEL_ID:
            if config.ADMIN_USER_IDS and inviter not in config.ADMIN_USER_IDS:
                return
            threadstate.update(_KEY, admin=channel)
            config.ADMIN_CHANNEL_ID = channel
            scheduler.sync_review(controls.store())
        admin = channel == config.ADMIN_CHANNEL_ID
        if admin and config.ADMIN_USER_IDS and inviter not in config.ADMIN_USER_IDS:
            return
        try:
            welcome = _admin() if admin else _research(info)
        except (OSError, ValueError) as exc:
            log.warning("workspace unavailable for %s (%s)", channel, type(exc).__name__)
            threadstate.update(channel + ":setup", blocked=True)
            client.chat_postEphemeral(user=inviter, channel=channel, text=(
                "研究フォルダを作成できません。既存フォルダを使う場合は管理者が config/channels.local.toml に"
                "接続先を設定してください。設定後に Research Agent をメンションしてください。"))
            return
        if not welcome:
            return
        text, choices = welcome
        # 成否が分からない投稿の再送を避ける。案内はメンションだけで再表示できる。
        sent[channel] = None
        threadstate.update(_KEY, welcome=sent)
        try:
            response = slack_delivery.without_retries(client).chat_postMessage(
                channel=channel, text=text, mrkdwn=False, blocks=[plain(text), actions("setup", channel, choices)])
            ts = posted_ts(response, channel)
        except Exception as exc:
            if slack_delivery.not_sent(exc):
                del sent[channel]
                threadstate.update(_KEY, welcome=sent)
            log.warning("welcome unconfirmed for %s (%s)", channel, type(exc).__name__)
            return
        sent[channel] = ts
        threadstate.update(_KEY, welcome=sent)
        if not admin:
            key = sessions.thread_key(channel, ts)
            threadstate.update(key, research_intro=True)
            sessions.register(key)


def help_menu(client, channel, owner):
    """既存チャンネルでもメンションだけで本人用の案内を開ける。"""
    if owner not in config.ALLOWED_USER_IDS:
        return False
    info = slack_reader.member_channel(client, channel)
    if not info or info.get("is_ext_shared") is not False:
        return False
    if channel == config.ADMIN_CHANNEL_ID:
        text, choices = _admin()
    else:
        text, choices = "", ()
    profile = profiles.from_info(info)
    if profile and profile.name == "research" and profile.guard:
        text += ("\n" if text else "") + "研究の目的や、次に試したいことをメンションに続けて書いてください。"
        choices += (("files", "記録の場所"),)
    if notion.supported(profile, channel):
        label = "Notion の接続状況" if owner in config.notion_tokens() else "Notion を接続"
        choices += (("notion", label),)
    if not choices:
        if profiles.configured(info):
            return False
        if config.ADMIN_CHANNEL_ID:
            text = "チャンネル名で研究フォルダを作り、この研究の記録を始めます。"
            choices = (("research", "研究フォルダを作る"),)
        elif not config.ADMIN_USER_IDS or owner in config.ADMIN_USER_IDS:
            text = "最初のチャンネルで、改善案や既定モデルの変更を確認できます。"
            choices = (("admin", "管理チャンネルにする"),)
        else:
            return False
    client.chat_postEphemeral(user=owner, channel=channel, text=text,
                              blocks=[plain(text), actions("setup", channel, choices)])
    return True


def respond(client, body):
    channel, owner = body["channel"]["id"], body["user"]["id"]
    action = body["actions"][0]
    if owner not in config.ALLOWED_USER_IDS or action.get("value") != channel:
        return
    if action["action_id"] in ("setup_research", "setup_admin"):
        return _start(client, channel, owner, expected=action["action_id"].removeprefix("setup_"))
    if action["action_id"] == "setup_notion":
        notion.menu(client, owner, channel)
        return
    info = slack_reader.member_channel(client, channel)
    if not info or info.get("is_ext_shared") is not False:
        return
    if action["action_id"] == "setup_guide" and channel == config.ADMIN_CHANNEL_ID:
        text = ("1. 研究ごとに Slack チャンネルを作り、Research Agent を招待します。\n"
                "2. 案内のスレッドに研究の目的を返信します。\n"
                "3. 実験は提案の「開始」を押すと、専用スレッドで進みます。")
    elif action["action_id"] == "setup_files":
        profile = profiles.from_info(info)
        if not profile or profile.name != "research" or not profile.guard:
            return
        text = (f"研究フォルダ　{profile.work_dir}\n"
                "RESEARCH.md　研究の問い、今の方針と理由\n"
                "AGENTS.md　繰り返し守ると合意した原則\n"
                "実験ノート　条件と測定値は最初の実験から EXPERIMENTS.sqlite3 に自動記録")
    else:
        return
    client.chat_postEphemeral(user=owner, channel=channel, text=text, blocks=[plain(text)])
