"""チャンネルの既定モデルを管理者が選ぶ。対話中のモデルや登録済みの予定は変えない。"""

import json
import logging
import secrets
import subprocess
import tempfile
import threading
import time
from itertools import batched

from . import config, model_catalog, profiles, threadstate
from .usage import Usage

log = logging.getLogger(__name__)
_lock = threading.RLock()
KEY = "_channel_models"
DAY = 24 * 3600
# 1投稿の上限50ブロックから見出しとボタンを除き、1組10件ずつ選択肢を置く。
MAX_TARGETS = (50 - 2) * 10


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
    profile = profiles.current(client, channel)
    return profile if profile and profile.name == "research" and profile.guard else None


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
    usage = Usage(None, model, effort, None, False, probe_provider=candidate["provider"])
    available = False
    try:
        with tempfile.TemporaryDirectory() as folder:
            usage.start_attempt()
            check = subprocess.run(cmd, input="Reply with OK.", cwd=folder, env=config.CLI_ENV,
                                   text=True, capture_output=True, timeout=60)
        if candidate["provider"] == "claude":
            reply = json.loads(check.stdout)
            usage.on_event({"type": "result", "usage": reply.get("usage")})
            available = (not check.returncode and not reply.get("is_error")
                         and model in reply.get("modelUsage", {}) and bool(reply.get("result")))
        else:
            events = [json.loads(line) for line in check.stdout.splitlines() if line]
            for event in events:
                usage.on_event(event)
            available = (not check.returncode and any(e.get("type") == "turn.completed" for e in events)
                         and any(e.get("type") == "item.completed" and e.get("item", {}).get("type") == "agent_message"
                                 and e["item"].get("phase") in (None, "final_answer")
                                 and e["item"].get("text", "").strip() for e in events)
                         and not any(e.get("type") in ("turn.failed", "error") for e in events))
    except (OSError, ValueError, AttributeError, TypeError, subprocess.TimeoutExpired) as exc:
        usage.failed(exc)
    finally:
        usage.finish(not available)
    return available


def _message(candidate, group, token):
    """選択肢とボタンを同じ投稿に置き、適用を押したときの選択だけを使う。"""
    model = candidate["id"]
    link = f"<{candidate['url']}|公式モデル情報>"
    blocks = []
    if len(group) == 1:
        card = next(iter(group.values()))
        card.pop("block", None)
        info = card["details"]
        current = config.MODELS[info["old"]]["id"]
        text = (f"<#{info['channel']}> の既定モデルを変更しますか？\n{current} → {model}（{info['effort']}）\n"
                f"CLI で応答を確認済み。新しいスレッドから使います。 {link}")
        labels = ("既定にする", "見送る")
    else:
        text = (f"*{model}* を新しいスレッドの既定にするチャンネルを選んでください。\n"
                f"CLI で応答を確認済み。未選択のチャンネルは今回見送ります。 {link}")
        labels = ("選択先に適用", "すべて見送る")
        # Slack のチェックボックスは1組10件まで。投稿を更新するたびに block_id も替える。
        for index, batch in enumerate(batched(sorted(group), 10)):
            block_id = f"targets_{token}_{index}"
            options = []
            for channel in batch:
                group[channel]["block"] = block_id
                info = group[channel]["details"]
                current = config.MODELS[info["old"]]["id"]
                options.append({"text": {"type": "mrkdwn", "text": f"<#{channel}>　{current}（{info['effort']}）"},
                                "value": channel})
            blocks.append({"type": "actions", "block_id": block_id, "elements": [
                {"type": "checkboxes", "action_id": "model_targets", "options": options},
            ]})
    buttons = [{"type": "button", "action_id": "model_" + action, "value": token,
                "text": {"type": "plain_text", "text": label}}
               for action, label in zip(("apply", "dismiss"), labels)]
    return {"text": text, "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}},
                                     *blocks, {"type": "actions", "elements": buttons}]}


def _offer(client, targets, candidate, *, automatic):
    """同じ固定版の確認待ちの投稿には、後から届いた変更希望もまとめる。"""
    admin, model = config.ADMIN_CHANNEL_ID, candidate["id"]
    prior = threadstate.get(KEY).get("cards", {})
    verified, additions = {}, {}
    for channel, profile in targets.items():
        old = default_for(channel, profile)
        current = config.MODELS[old]["id"]
        if current == model or automatic and not model_catalog.is_newer(model, current):
            if not automatic:
                return "このチャンネルは指定のモデルを使用中です。"
            continue
        details = dict(channel=channel, admin=admin, old=old, model=model, effort=profile.effort,
                       workspace=str(profile.work_dir.resolve()))
        previous = prior.get(channel, {})
        if previous.get("details") == details and (automatic or previous.get("status") == "pending"):
            if not automatic:
                return "管理チャンネルでこの変更を提案済みです。"
            continue
        if previous.get("status") == "pending" and previous["details"]["admin"] == admin:
            pending = previous["details"]["model"]
            if pending != model and not model_catalog.is_newer(model, pending):
                if not automatic:
                    return "別のモデルへの変更が管理チャンネルで確認待ちです。"
                continue
        if profile.effort not in verified:
            verified[profile.effort] = _available(candidate, profile.effort)
        if verified[profile.effort]:
            additions[channel] = dict(details=details, status="pending", at=time.time())
    if not additions:
        return "この環境で指定のモデルとエフォートを確認できませんでした。既定は変えていません。"

    with _lock:
        cards = threadstate.get(KEY).get("cards", {})
        additions = {ch: card for ch, card in additions.items() if cards.get(ch) == prior.get(ch)}
        if not additions:
            return "新しい提案を管理チャンネルで確認してください。"
        group = {ch: card for ch, card in cards.items() if card["status"] == "pending"
                 and card["details"]["model"] == model and card["details"]["admin"] == admin}
        ts = next((card["ts"] for card in group.values()), None)
        # 上限を超えた候補は次の定期確認に残し、確認待ちの選択肢は維持する。
        for channel, card in additions.items():
            if channel in group or len(group) < MAX_TARGETS:
                group[channel] = card
            elif not automatic:
                return "確認待ちの投稿が上限に達しています。管理者の回答後に再度依頼してください。"
        if not additions.keys() & group.keys():
            return
        token = secrets.token_hex(16)
        message = _message(candidate, group, token)
        if ts:
            posted = client.chat_update(channel=admin, ts=ts, **message)
        else:
            posted = client.chat_postMessage(channel=admin, unfurl_links=False, **message)
        if (not posted.get("ok", True) or not posted.get("ts") or posted.get("channel", admin) != admin
                or ts and posted["ts"] != ts):
            return "管理チャンネルへの通知を確認できませんでした。"
        for card in group.values():
            card.update(ts=posted["ts"], token=token)
        cards.update(group)
        threadstate.update(KEY, cards=cards)
    return f"管理チャンネルで既定モデルを {model} に変更する提案を出しました。承認後、新しいスレッドから適用されます。"


def request(client, channel, model):
    """会話で指定した版を別の版に読み替えない。送信先と対象は Bot が決める。"""
    profile = _profile(client, channel)
    if not profile or not config.ADMIN_CHANNEL_ID or not config.ADMIN_USER_IDS:
        return "管理チャンネルと研究の作業場を確認してください。"
    model = model_catalog.normalize_name(model)
    family = model_catalog.family(model) or model
    if family not in config.MODELS:
        return "モデル名とバージョンを確認してください。"
    candidate = model_catalog.discover().get(family)
    if not candidate or model not in (family, candidate["id"]):
        return "その版を公式情報と CLI で確認できません。既定は変えていません。"
    return _offer(client, {channel: profile}, candidate, automatic=False)


def _selection(body, group):
    """選択がない場合や、別の投稿・選択欄の値が混ざった場合は適用しない。"""
    if len(group) == 1 and "block" not in next(iter(group.values())):
        return set(group)
    selected = set()
    state = body.get("state")
    values = state.get("values") if isinstance(state, dict) else None
    if not isinstance(values, dict) or set(values) != {card["block"] for card in group.values()}:
        return set()
    for block, fields in values.items():
        field = fields.get("model_targets") if isinstance(fields, dict) else None
        if not isinstance(field, dict) or field.get("type") != "checkboxes" or not isinstance(field.get("selected_options"), list):
            return set()
        for option in field["selected_options"]:
            channel = option.get("value") if isinstance(option, dict) else None
            if not isinstance(channel, str) or channel not in group or group[channel]["block"] != block:
                return set()
            selected.add(channel)
    return selected


def _validated(client, model, group, selected):
    """選んだ全チャンネルで条件が一致する場合だけ、まとめて保存する。"""
    changes, expired = {}, set()
    for channel in selected:
        card = group[channel]
        info = card["details"]
        profile = _profile(client, channel)
        if (not profile or profile.effort != info["effort"] or default_for(channel, profile) != info["old"]
                or str(profile.work_dir.resolve()) != info["workspace"]):
            return None
        changes[channel] = dict(id=model, base=profile.model or config.DEFAULT_MODEL)
        if time.time() - card["at"] > DAY:
            expired.add(profile.effort)
    if expired:
        candidate = model_catalog.discover().get(model_catalog.family(model))
        if (not candidate or candidate["id"] != model
                or not all(_available(candidate, effort) for effort in expired)):
            return None
    return changes


def respond(client, body):
    user, admin = body["user"]["id"], body["channel"]["id"]
    if admin != config.ADMIN_CHANNEL_ID or user not in config.ADMIN_USER_IDS:
        return
    action, ts = body["actions"][0], body["message"]["ts"]
    if action["action_id"] not in ("model_apply", "model_dismiss"):
        return
    cards = threadstate.get(KEY).get("cards", {})
    group = {ch: card for ch, card in cards.items() if card["ts"] == ts and card["token"] == action.get("value")
             and card["status"] == "pending" and card["details"]["admin"] == admin}
    if not group:
        return
    model = next(iter(group.values()))["details"]["model"]
    changes = {}
    if action["action_id"] == "model_apply":
        selected = _selection(body, group)
        if not selected:
            client.chat_postEphemeral(channel=admin, user=user, text="適用するチャンネルを選んでください。")
            return
        try:
            changes = _validated(client, model, group, selected)
        except Exception:
            log.exception("model update validation failed")
            changes = None
        if changes is None:
            client.chat_postEphemeral(channel=admin, user=user,
                                      text="選択先の設定かモデルを確認できません。既定は変更していません。")
            return

    # CLI の確認中に別の管理者が回答したり、新版の提案に替わったりすることがある。
    with _lock:
        data = threadstate.get(KEY)
        cards = data["cards"]
        if any(cards.get(ch) != card for ch, card in group.items()):
            return
        for channel in group:
            cards[channel]["status"] = "applied" if channel in changes else "dismissed"
        if changes:
            data["channels"].update(changes)
            data["versions"] = sorted({model, *data.get("versions", [])})
        threadstate.update(KEY, **data)
        if changes:
            restore()
    if changes:
        names = "、".join(f"<#{ch}>" for ch in sorted(changes))
        text = f"{names} の新しいスレッドでは {model} を使います。"
    else:
        text = f"{model} への変更は見送りました。"
    client.chat_update(channel=admin, ts=ts, text=text, blocks=[])


def scan(client):
    """利用中の研究チャンネルの既定と同じ系統だけを調べる。通知は固定版ごとにまとめる。"""
    if not config.ADMIN_CHANNEL_ID or not config.ADMIN_USER_IDS:
        return
    with _lock:
        data = threadstate.get(KEY)
        if not data.get("channels") or time.time() - data.get("scanned", 0) < DAY:
            return
        threadstate.update(KEY, scanned=time.time())
    catalog = model_catalog.discover()
    groups = {}
    for channel in data["channels"]:
        try:
            if profile := _profile(client, channel):
                model = default_for(channel, profile)
                family = model_catalog.family(model) or model
                if family in catalog:
                    groups.setdefault(family, {})[channel] = profile
        except Exception:
            log.exception("model update check failed")
    for family, targets in groups.items():
        try:
            _offer(client, targets, catalog[family], automatic=True)
        except Exception:
            log.exception("model update notification failed")
