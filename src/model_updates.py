"""チャンネルの既定モデルを管理者が選ぶ。対話中のモデルや登録済みの予定は変えない。"""

import json
import logging
import secrets
import subprocess
import tempfile
import threading
import time

from . import config, model_catalog, profiles, threadstate

log = logging.getLogger(__name__)
_lock = threading.RLock()
KEY = "_channel_models"
DAY = 24 * 3600


def restore():
    """登録した完全な ID は、以前のスレッドと予定を再開するためにも残す。"""
    for model in threadstate.get(KEY).get("versions", []):
        if family := model_catalog.family(model):
            config.MODELS[model] = {"provider": config.MODELS[family]["provider"], "id": model, "label": model}


def default_for(channel, profile):
    base = profile.model or config.DEFAULT_MODEL
    if profile.name != "research":
        return base
    with _lock:
        data = threadstate.get(KEY)
        channels = data.get("channels", {})
        if channel not in channels and config.ADMIN_CHANNEL_ID and config.ADMIN_USER_IDS:
            channels[channel] = {}
            threadstate.update(KEY, channels=channels)
        choice = channels.get(channel, {})
        if choice.get("base") == base and choice.get("id") in config.MODELS:
            return choice["id"]
    return base


def _profile(client, channel):
    info = client.conversations_info(channel=channel)["channel"]
    if info["id"] != channel or not info.get("is_member") or info.get("is_archived"):
        return None
    profile = profiles.from_info(info)
    return profile if profile.name == "research" and profile.guard else None


def _available(candidate, effort):
    """公開済みの候補だけを空の作業場で一度試す。会話、添付、研究資料は渡さない。"""
    model = candidate["id"]
    if candidate["provider"] == "codex":
        cmd = [config.CODEX_BIN, "exec", "--model", model, "--json", "--ignore-user-config", "--ephemeral",
               "--skip-git-repo-check", "--sandbox", "read-only", "-c", f'model_reasoning_effort="{effort}"',
               "--disable", "shell_tool", "--disable", "unified_exec", "--disable", "hooks",
               "--disable", "apps", "--disable", "plugins", "-"]
    else:
        cmd = [config.CLAUDE_BIN, "-p", "--model", model, "--effort", effort, "--tools", "",
               "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence", "--output-format", "json"]
    try:
        with tempfile.TemporaryDirectory() as folder:
            check = subprocess.run(cmd, input="Reply with OK.", cwd=folder, env=config.CLI_ENV,
                                   text=True, capture_output=True, timeout=60)
        if check.returncode:
            return False
        if candidate["provider"] == "claude":
            reply = json.loads(check.stdout)
            return not reply.get("is_error") and model in reply.get("modelUsage", {}) and bool(reply.get("result"))
        events = [json.loads(line) for line in check.stdout.splitlines() if line]
        return (any(e.get("type") == "turn.completed" for e in events)
                and any(e.get("type") == "item.completed" and e.get("item", {}).get("type") == "agent_message"
                        and e["item"].get("phase") in (None, "final_answer")
                        and e["item"].get("text", "").strip() for e in events)
                and not any(e.get("type") in ("turn.failed", "error") for e in events))
    except (OSError, ValueError, AttributeError, TypeError, subprocess.TimeoutExpired):
        return False


def _offer(client, channel, profile, candidate, *, automatic, verified):
    old = default_for(channel, profile)
    current = config.MODELS[old]["id"]
    model = candidate["id"]
    if current == model or automatic and not model_catalog.is_newer(model, current):
        return "このチャンネルは指定のモデルを使用中です。"
    admin = config.ADMIN_CHANNEL_ID
    details = dict(channel=channel, admin=admin, old=old, model=model, effort=profile.effort,
                   workspace=str(profile.work_dir.resolve()))
    with _lock:
        prior = threadstate.get(KEY).get("cards", {}).get(channel, {})
        if prior.get("details") == details and (automatic or prior.get("status") == "pending"):
            return "管理チャンネルでこの変更を提案済みです。"
    pair = model, profile.effort
    if pair not in verified:
        verified[pair] = _available(candidate, profile.effort)
    if not verified[pair]:
        return "この環境で指定のモデルとエフォートを確認できませんでした。既定は変えていません。"
    token = secrets.token_hex(16)
    text = (f"<#{channel}> の既定モデルを変更しますか？\n{current} → {model}（{profile.effort}）\n"
            f"CLI で応答を確認済み。新しいスレッドから使います。 <{candidate['url']}|公式モデル情報>")
    buttons = [{"type": "button", "action_id": "model_" + action, "value": token,
                "text": {"type": "plain_text", "text": caption}}
               for action, caption in (("apply", "既定にする"), ("dismiss", "見送る"))]
    with _lock:
        cards = threadstate.get(KEY).get("cards", {})
        if cards.get(channel, {}) != prior:
            return "新しい提案を管理チャンネルで確認してください。"
        posted = client.chat_postMessage(channel=admin, text=text, unfurl_links=False,
             blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": text}},
                     {"type": "actions", "elements": buttons}])
        if not posted.get("ok", True) or not posted.get("ts") or posted.get("channel", admin) != admin:
            return "管理チャンネルへの通知を確認できませんでした。"
        cards[channel] = dict(details=details, ts=posted["ts"], token=token, status="pending", at=time.time())
        threadstate.update(KEY, cards=cards)
    return "管理チャンネルで既定モデルの変更を提案しました。"


def request(client, channel, model):
    """会話で指定した版を別の版に読み替えない。送信先と対象は Bot が決める。"""
    profile = _profile(client, channel)
    if not profile or not config.ADMIN_CHANNEL_ID or not config.ADMIN_USER_IDS:
        return "管理チャンネルと研究の作業場を確認してください。"
    model = model.lower()
    family = model_catalog.family(model) or model
    if family not in config.MODELS:
        return "モデル名とバージョンを確認してください。"
    candidate = model_catalog.discover().get(family)
    if not candidate or model not in (family, candidate["id"]):
        return "その版を公式情報と CLI で確認できません。既定は変えていません。"
    return _offer(client, channel, profile, candidate, automatic=False, verified={})


def respond(client, body):
    user = body["user"]["id"]
    admin = body["channel"]["id"]
    if admin != config.ADMIN_CHANNEL_ID or user not in config.ADMIN_USER_IDS:
        return
    action, ts = body["actions"][0], body["message"]["ts"]
    with _lock:
        cards = threadstate.get(KEY).get("cards", {})
        card = next((c for c in cards.values() if c["ts"] == ts and c["token"] == action.get("value")), None)
        if not card or card["status"] != "pending" or card["details"]["admin"] != admin:
            return
        info = card["details"]
        channel, model = info["channel"], info["model"]
        if action["action_id"] == "model_apply":
            profile = _profile(client, channel)
            if (not profile or profile.effort != info["effort"] or default_for(channel, profile) != info["old"]
                    or str(profile.work_dir.resolve()) != info["workspace"]):
                return
            if time.time() - card["at"] > DAY:
                candidate = model_catalog.discover().get(model_catalog.family(model))
                if not candidate or candidate["id"] != model or not _available(candidate, profile.effort):
                    return
            data = threadstate.get(KEY)
            channels = data["channels"]
            channels[channel] = dict(id=model, base=profile.model or config.DEFAULT_MODEL)
            card["status"] = "applied"
            threadstate.update(KEY, channels=channels, versions=sorted({model, *data.get("versions", [])}), cards=cards)
            restore()
            text = f"<#{channel}> の新しいスレッドでは {model} を使います。"
        else:
            card["status"] = "dismissed"
            threadstate.update(KEY, cards=cards)
            text = f"<#{channel}> の {model} への変更は見送りました。"
    client.chat_update(channel=admin, ts=ts, text=text, blocks=[])


def scan(client):
    """利用中の研究チャンネルの既定と同じ系統だけを調べる。確認はモデル・エフォートごとにまとめる。"""
    if not config.ADMIN_CHANNEL_ID or not config.ADMIN_USER_IDS:
        return
    data = threadstate.get(KEY)
    if not data.get("channels") or time.time() - data.get("scanned", 0) < DAY:
        return
    threadstate.update(KEY, scanned=time.time())
    catalog, verified = model_catalog.discover(), {}
    for channel in data["channels"]:
        try:
            if profile := _profile(client, channel):
                model = default_for(channel, profile)
                if candidate := catalog.get(model_catalog.family(model) or model):
                    _offer(client, channel, profile, candidate, automatic=True, verified=verified)
        except Exception:
            log.exception("model update check failed")
