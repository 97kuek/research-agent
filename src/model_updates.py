"""管理者がチャンネルの既定モデルとエフォートを選ぶ。"""

import json
import logging
import secrets
import subprocess
import tempfile
import threading
import time
from itertools import batched

from slack_sdk.errors import SlackApiError

from . import claude, codex, config, model_catalog, profiles, slack_delivery, slack_reader, thread_store, threadstate
from .slack_blocks import actions, labeled, plain, posted_ts, publish_card
from .usage import Usage, model_name

log = logging.getLogger(__name__)
_lock = threading.RLock()
KEY = "_channel_models"
DAY = 24 * 3600
# 1投稿の上限50ブロックから見出しとボタンを除き、1組10件ずつ選択肢を置く。
MAX_TARGETS = (50 - 2) * 10


def restore(versions=None):
    """登録した完全な ID は、以前のスレッドと予定を再開するためにも残す。"""
    if versions is None:
        versions = threadstate.get(KEY).get("versions", [])
    for model in versions:
        if family := model_catalog.family(model):
            config.MODELS[model] = {"provider": config.MODELS[family]["provider"], "id": model, "label": model}


def _defaults(channel, profile, choice):
    # 旧版は設定ファイルで未指定のときも sonnet を保存していた。
    # CLI の追加や初期値の変更で、管理者が承認した版を上書きしない。
    same_base = choice.get("base") == profile.model or (not profile.model and choice.get("base") == "sonnet")
    if same_base and choice.get("id") in config.MODELS:
        effort = choice.get("effort") if choice.get("base_effort") == profile.effort else None
        return choice["id"], effort if effort in config.EFFORTS else profile.effort
    base = config.ADMIN_MODEL if channel == config.ADMIN_CHANNEL_ID else config.DEFAULT_MODEL
    return profile.model or base, profile.effort


def defaults_for(channel, profile, *, register=False):
    """通常は1件だけを読む。招待・会話・変更依頼で初めて使う研究を定期確認に加える。"""
    if profile.external or not (channel == config.ADMIN_CHANNEL_ID or profile.name == "research"):
        return _defaults(channel, profile, {})
    # 別の研究のカード投稿中も、確定済みの設定は参照できる。
    with thread_store.connect(threadstate.THREADS_FILE) as db:
        row = db.execute("SELECT json_extract(data, ?) FROM threads WHERE key=?",
                         (f'$.channels."{channel}"', KEY)).fetchone()
    if row and row[0] is not None:
        choice = json.loads(row[0])
        if choice.get("id") and choice["id"] not in config.MODELS:
            # 初めて使う版の承認時は、DB の確定から CLI 名の登録までを待つ。
            with _lock:
                return _defaults(channel, profile, choice)
    elif register and config.ADMIN_CHANNEL_ID and config.ADMIN_USER_IDS:
        with _lock, threadstate.edit(KEY) as data:
            choice = data.setdefault("channels", {}).setdefault(channel, {})
    else:
        choice = {}
    return _defaults(channel, profile, choice)


def _profile(client, channel):
    profile = profiles.current(client, channel)
    if profile and not profile.external and (channel == config.ADMIN_CHANNEL_ID or profile.research):
        return profile
    return None


def _available(candidate, effort):
    """公開済みの候補だけを空の作業場で一度試す。会話、添付、研究資料は渡さない。"""
    model = candidate["id"]
    engine = codex if candidate["provider"] == "codex" else claude
    cmd = engine.probe_command(model, effort)
    usage = Usage(None, model, effort, task="probe", probe_provider=candidate["provider"])
    available = False
    try:
        with tempfile.TemporaryDirectory() as folder:
            usage.start_attempt()
            check = subprocess.run(cmd, input="Reply with OK.", cwd=folder, env=config.CLI_ENV,
                                   text=True, capture_output=True, timeout=60)
        if candidate["provider"] == "claude":
            reply = json.loads(check.stdout)
            usage.on_event({"type": "result", "usage": reply.get("usage")})
            # 既定が sonnet などの呼び名なら、CLI が返した実際の版と系統を照合する。
            matches = any(actual == model or model_catalog.family(actual) == model
                          for actual in reply.get("modelUsage", {}))
            available = not check.returncode and not reply.get("is_error") and matches and bool(reply.get("result"))
        else:
            events = [json.loads(line) for line in check.stdout.splitlines() if line]
            for event in events:
                usage.on_event(event)
            available = (not check.returncode and any(e.get("type") == "turn.completed" for e in events)
                         and any((codex.final_text(e) or "").strip() for e in events)
                         and not any(e.get("type") in ("turn.failed", "error") for e in events))
    except (OSError, ValueError, AttributeError, TypeError, subprocess.TimeoutExpired) as exc:
        usage.failed(exc)
    finally:
        usage.finish(not available)
    return available


def _description(info):
    current = info["old_id"]
    effort = info["effort"]
    before = labeled("変更前", f"{current}（{info.get('old_effort', effort)}）")
    after = labeled("変更後", f"{info['model']}（{effort}）")
    return f"{before}\n\n{after}"


def _notice(message, info):
    return f"{message}\n{model_name(info['model'])}（{info['effort']}）"


def _source(info):
    # 旧カードには表示した完全な ID がない。再表示して確認できるまで適用しない。
    return info["workspace"], info["old"], info.get("old_id"), info.get("old_effort", info["effort"])


def _effect(channels):
    text = ("\nすべてのスレッドで、次の依頼や実験結果の報告から使います。"
            "\n定期実行は、チャンネルの既定を使う項目だけ次回から変わります。")
    if config.ADMIN_CHANNEL_ID in channels:
        text += "\n管理チャンネルの既定を変えると、次の修正案と毎晩の棚卸しにも反映されます。"
    return text


def _message(candidate, group, token):
    """選択肢とボタンを同じ投稿に置き、適用を押したときの選択だけを使う。"""
    model = candidate["id"]
    link = f" <{candidate['url']}|公式モデル情報>" if candidate.get("url") else ""
    blocks = []
    if len(group) == 1:
        card = next(iter(group.values()))
        card.pop("block", None)
        info = card["details"]
        text = (f"<#{info['channel']}> の既定を変更しますか？\n\n{_description(info)}\n\n"
                f"CLI で応答を確認済み。{link}")
        labels = ("既定にする", "見送る")
    else:
        text = (f"*{model}* の設定を適用するチャンネルを選んでください。\n"
                f"CLI で応答を確認済み。未選択のチャンネルは今回見送ります。{link}")
        labels = ("選択先に適用", "すべて見送る")
        # Slack のチェックボックスは1組10件まで。投稿を更新するたびに block_id も替える。
        for index, batch in enumerate(batched(sorted(group), 10)):
            block_id = f"targets_{token}_{index}"
            options = []
            for channel in batch:
                group[channel]["block"] = block_id
                info = group[channel]["details"]
                current = info["old_id"]
                effort = info.get("old_effort", info["effort"])
                label = f"<#{channel}>\n変更前\n{current}（{effort}）"
                if "old_effort" in info:
                    label += "\n" + labeled("変更後のエフォート", info["effort"])
                options.append({"text": {"type": "mrkdwn", "text": label}, "value": channel})
            blocks.append({"type": "actions", "block_id": block_id, "elements": [
                {"type": "checkboxes", "action_id": "model_targets", "options": options},
            ]})
    text += _effect(group)
    buttons = actions("model", token, zip(("apply", "dismiss"), labels))
    return {"text": text, "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}},
                                     *blocks, buttons]}


def _publish(client, admin, candidate, group, ts):
    """表示と投稿先を確かめたカードにだけ、新しいボタンを紐付ける。"""
    token = secrets.token_hex(16)
    group = {ch: card.copy() for ch, card in group.items()}
    for card in group.values():
        info = card["details"]
        if "old_id" not in info:
            card["details"] = dict(info, old_id=config.MODELS[info["old"]]["id"])
    message = _message(candidate, group, token)
    posted = publish_card(client, admin, None, ts, unfurl_links=False, **message)
    for card in group.values():
        card.pop("refresh", None)
        card.update(ts=posted, token=token)
    return group


def _refresh_previous(client, admin, cards, ts):
    """別のモデルに移ったチャンネルを以前の選択肢から外す。"""
    remaining = {ch: card for ch, card in cards.items() if card["status"] == "pending"
                 and card["ts"] == ts and card["details"]["admin"] == admin}
    try:
        if remaining:
            sample = next(iter(remaining.values()))
            candidate = {"id": sample["details"]["model"], "url": sample.get("url")}
            cards.update(_publish(client, admin, candidate, remaining, ts))
        else:
            client.chat_update(channel=admin, ts=ts, text="新しい変更案に差し替えました。", blocks=[])
    except Exception as exc:
        # 残った宛先では旧ボタンでも再表示だけを行い、変更には改めて承認を求める。
        log.warning("model selection refresh failed (%s)", type(exc).__name__)
        for card in remaining.values():
            card["refresh"] = True


def _join_pending(cards, card_key, channel, pending_message, origins):
    """同じ申請の依頼元だけを追加する。承認内容と管理カードのボタンは維持する。"""
    card = cards[channel]
    card["automatic"] = False
    if origins:
        card.setdefault("origins", {}).update(origins)
    threadstate.update(KEY, **{card_key: cards})
    if pending_message:
        return _notice(pending_message, card["details"])
    return "管理チャンネルでこの変更を提案済みです。"


def _approval_fields(card):
    """CLI の確認中に同じ提案へ依頼元が加わっても、承認内容は変わらない。"""
    return {key: value for key, value in card.items() if key not in ("automatic", "origins")}


def _offer(client, targets, candidate, *, automatic, effort=None, effort_only=False, pending_message=None, origins=None):
    """同じ固定版の確認待ちの投稿には、後から届いた変更希望もまとめる。"""
    # エフォートだけの依頼は、確認待ちの新版と独立して現在のモデルで試す。
    admin = config.ADMIN_CHANNEL_ID
    card_key = "effort_cards" if effort_only else "cards"
    model = candidate["id"]
    prior = threadstate.get(KEY).get(card_key, {})
    verified, additions, existing = {}, {}, {}
    for channel, (profile, old, old_effort) in targets.items():
        requested = effort or old_effort
        current = config.MODELS[old]["id"]
        if (current == model and requested == old_effort) or (automatic and not model_catalog.is_newer(model, current)):
            if not automatic:
                return "このチャンネルは指定のモデルとエフォートを使用中です。"
            continue
        details = dict(channel=channel, admin=admin, old=old, old_id=current, model=model, effort=requested,
                       workspace=str(profile.work_dir.resolve()))
        if requested != old_effort:
            details["old_effort"] = old_effort
        previous = prior.get(channel, {})
        same = previous.get("details") == details
        if same and automatic and previous["status"] != "pending":
            continue
        if (previous.get("status") == "pending" and previous["details"]["admin"] == admin
                and _source(previous["details"]) == _source(details)):
            pending = previous["details"]["model"]
            # 手動の指定と、依頼元を記録していない旧版の候補を定期確認から保護する。
            if automatic and (not previous.get("automatic")
                              or not same and not model_catalog.is_newer(model, pending)):
                continue
            if same:
                ts = previous["ts"]
                if ts not in existing:
                    if not existing and not slack_reader.internal_channel(client, admin):
                        return "管理チャンネルの提案を確認できませんでした。既定は変えていません。"
                    existing[ts] = slack_reader.card_exists(client, admin, ts)
                if existing[ts] is not False:
                    if automatic:
                        continue
                    if existing[ts] is None:
                        return "管理チャンネルの提案を確認できませんでした。既定は変えていません。"
                    with _lock:
                        cards = threadstate.get(KEY).get(card_key, {})
                        card = cards.get(channel, {})
                        if card.get("status") != "pending" or card["details"] != details or card["ts"] != ts:
                            return "新しい提案を管理チャンネルで確認してください。"
                        return _join_pending(cards, card_key, channel, pending_message, origins)
        if requested not in verified:
            verified[requested] = _available(candidate, requested)
        if verified[requested]:
            additions[channel] = dict(details=details, status="pending", at=time.time(),
                                      automatic=automatic, url=candidate.get("url"))
            # 削除された管理カードの再発行時にも、同じ変更を頼んだ各スレッドを引き継ぐ。
            if same and previous["status"] == "pending" and previous.get("origins"):
                additions[channel]["origins"] = previous["origins"].copy()
            if origins:
                additions[channel].setdefault("origins", {}).update(origins)
    if not additions:
        return "この環境で指定のモデルとエフォートを確認できませんでした。既定は変えていません。"
    # 時間のかかる利用確認の間に、研究の設定や共有範囲が変わっていないか確かめる。
    latest = {ch: _profile(client, ch) for ch in additions if ch != admin}
    admin_info = slack_reader.internal_channel(client, admin)
    if not admin_info:
        return "管理チャンネルの参加状況と共有範囲を確認してください。既定は変えていません。"
    if admin in additions:
        latest[admin] = profiles.from_info(admin_info)

    with _lock:
        data = threadstate.get(KEY)
        cards = data.get(card_key, {})
        channels = data.get("channels", {})
        # CLI の確認中に自動通知だけが先着しても、同じ変更元への明示依頼を優先する。
        for ch, card in list(additions.items()):
            profile, old, old_effort = targets[ch]
            if (latest[ch] != profile or _defaults(ch, profile, channels.get(ch, {})) != (old, old_effort)
                    or config.MODELS[old]["id"] != card["details"]["old_id"]
                    or admin != config.ADMIN_CHANNEL_ID):
                if not automatic:
                    return "変更先の設定が変わりました。現在の設定を確認して再度依頼してください。"
                del additions[ch]
                continue
            now = cards.get(ch, {})
            if now == prior.get(ch, {}):
                continue
            if not automatic and now.get("status") == "pending" and now["details"] == card["details"]:
                return _join_pending(cards, card_key, ch, pending_message, origins)
            if (automatic or not now.get("automatic") or now["status"] != "pending"
                    or now["details"]["admin"] != admin or _source(now["details"]) != _source(card["details"])):
                del additions[ch]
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
        previous_posts = {card["ts"] for ch, card in cards.items() if ch in group and card["status"] == "pending"
                          and card["details"]["admin"] == admin and card["ts"] != ts}
        # 変更先にカードがなく、以前のカードに他の宛先が残らなければ同じ投稿を更新する。
        if not ts and len(previous_posts) == 1:
            previous_ts = next(iter(previous_posts))
            if not any(ch not in group and card["ts"] == previous_ts for ch, card in cards.items()):
                ts = previous_posts.pop()
        if existing.get(ts) is False:
            ts = None
        try:
            cards.update(_publish(client, admin, candidate, group, ts))
        except (OSError, SlackApiError, ValueError):
            return "管理チャンネルへの通知を確認できませんでした。"
        for previous_ts in previous_posts:
            _refresh_previous(client, admin, cards, previous_ts)
        threadstate.update(KEY, **{card_key: cards})
    # 依頼元に新しいカードが届いたときは、それを回答にする。既存投稿の更新時は控えを返す。
    if automatic or (admin in targets and ts is None):
        return None
    if pending_message:
        return _notice(pending_message, details)
    return f"管理チャンネルで確認待ちです。{_effect(targets)}\n\n{_description(details)}"


def request(client, channel, model=None, effort=None, *, thread=None, owner=None, pending_message=None,
            approved_message=None):
    """会話で指定した版を別の版に読み替えない。送信先と対象は Bot が決める。"""
    profile = _profile(client, channel)
    if not profile or not config.ADMIN_CHANNEL_ID or not config.ADMIN_USER_IDS:
        return "管理チャンネルと変更先のチャンネルの設定を確認してください。"
    if effort is not None and effort not in config.EFFORTS:
        return "エフォートを確認してください。"
    origins = {thread: {"owner": owner, "message": approved_message}} if thread and owner and approved_message else None
    current, current_effort = defaults_for(channel, profile, register=True)
    targets = {channel: (profile, current, current_effort)}
    if not model:
        if not effort:
            return "変更するモデルかエフォートを指定してください。"
        return _offer(client, targets, config.MODELS[current], automatic=False,
                      effort=effort, effort_only=True, pending_message=pending_message, origins=origins)
    model = model_catalog.normalize_name(model)
    family = model_catalog.family(model) or model
    if family not in config.MODELS:
        return "モデル名とバージョンを確認してください。"
    candidate = model_catalog.discover(provider=config.MODELS[family]["provider"]).get(family)
    # 一覧の取得に失敗しても、登録済みの呼び名なら通常のメンションと同じ版で応答を確認できる。
    if not candidate and model == family:
        candidate = config.MODELS[family]
    if not candidate or model not in (family, candidate["id"]):
        return "その版を公式情報と CLI で確認できません。既定は変えていません。"
    return _offer(client, targets, candidate, automatic=False, effort=effort,
                  pending_message=pending_message, origins=origins)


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


def _validated(client, model, group, selected, effort_only):
    """選んだ全チャンネルで条件が一致する場合だけ、まとめて保存する。"""
    # 時間のかかる CLI の再確認を先に済ませ、適用先はその後に一度だけ照合する。
    cutoff = time.time() - DAY
    expired = [group[ch]["details"] for ch in selected if group[ch]["at"] < cutoff]
    if expired:
        if effort_only:
            candidate = config.MODELS.get(expired[0]["old"])
        else:
            family = model_catalog.family(model) or model
            known = config.MODELS.get(family)
            candidate = known and (model_catalog.discover(provider=known["provider"]).get(family) or known)
        efforts = {info["effort"] for info in expired}
        if (not candidate or candidate["id"] != model
                or not all(_available(candidate, effort) for effort in efforts)):
            return None
    changes = {}
    for channel in selected:
        info = group[channel]["details"]
        profile = _profile(client, channel)
        if not profile:
            return None
        old, old_effort = defaults_for(channel, profile)
        old_id = config.MODELS[old]["id"]
        if (_source(info) != (str(profile.work_dir.resolve()), old, old_id, old_effort)
                or (effort_only and old_id != model)):
            return None
        changes[channel] = dict(id=old if effort_only else model, base=profile.model,
                                effort=info["effort"], base_effort=profile.effort)
    return changes


def _still_applied(client, channel, info):
    profile = _profile(client, channel)
    if not profile or str(profile.work_dir.resolve()) != info["workspace"]:
        return False
    current, effort = defaults_for(channel, profile)
    return (config.MODELS[current]["id"], effort) == (info["model"], info["effort"])


def _notify_approved(client, channel, info, origins):
    """依頼元だけに、申請時のモデルが用意した一言と確定した設定を返す。"""
    for thread, origin in origins.items():
        try:
            if (origin["owner"] not in config.ALLOWED_USER_IDS or not _still_applied(client, channel, info)
                    or slack_reader.card_exists(client, channel, thread) is not True):
                continue
            text = _notice(origin["message"], info)
            sent = slack_delivery.without_retries(client).chat_postMessage(
                channel=channel, thread_ts=thread, text=text, blocks=[plain(text)], mrkdwn=False,
                unfurl_links=False, unfurl_media=False)
            posted_ts(sent, channel)
        except Exception as exc:
            log.warning("model approval reply unconfirmed (%s)", type(exc).__name__)


def _show_result(client, admin, ts, user, card_key, group, *, retry=False):
    """承認済みの選択から表示だけを作る。押し直したときの選択は使わない。"""
    model = next(iter(group.values()))["details"]["model"]
    applied = {ch: card["details"] for ch, card in group.items() if card["status"] == "applied"}
    if retry:
        # 別の提案に一部でも置き換わったカードは、残りだけで再表示しない。
        if any(card.get("display") != {"owner": user, "size": len(group)} for card in group.values()):
            return
        if not all(_still_applied(client, channel, info) for channel, info in applied.items()):
            return
        if not slack_reader.internal_channel(client, admin):
            return
        cards = threadstate.get(KEY)[card_key]
        if any(cards.get(ch) != card for ch, card in group.items()):
            return
    if applied:
        names = "、".join(f"<#{ch}>（{applied[ch]['effort']}）" for ch in sorted(applied))
        text = f"既定を {model} に変更しました。\n{names}{_effect(applied)}"
    else:
        text = f"{model} の設定変更を見送りました。"
    try:
        updated = client.chat_update(channel=admin, ts=ts, text=text, blocks=[])
        posted_ts(updated, admin, expected=ts)
    except Exception as exc:
        log.warning("model result display failed (%s)", type(exc).__name__)
        status = "設定を反映しました。" if applied else "変更を見送りました。"
        slack_delivery.post_reply(client, admin, ts, status + "操作した管理者が同じボタンで結果の表示だけをやり直せます。")
        return
    # Slack の応答中に届いた別の提案を、前のカードで上書きしない。
    with _lock:
        cards = threadstate.get(KEY)[card_key]
        for ch, card in group.items():
            if cards.get(ch) == card:
                del cards[ch]["display"]
        threadstate.update(KEY, **{card_key: cards})


def _save_decision(data, changes):
    """承認記録と対象スレッドの設定を一緒に確定する。実行済みの記録は変えない。"""
    from .experiments import capture_report_settings

    with thread_store.connect(threadstate.THREADS_FILE, write=True) as db:
        thread_store.put(db, KEY, data)
        for channel, choice in changes.items():
            for key, thread in thread_store.channel_rows(db, channel):
                if not any(field in thread for field in ("model", "effort", "experiment", "experiment_cards")):
                    continue
                # 終了後、監視処理が拾う前に承認が届いた場合は終了時点の設定を保つ。
                capture_report_settings(thread)
                thread.update(model=choice["id"], effort=choice["effort"])
                thread_store.put(db, key, thread)


def respond(client, body):
    user, admin = body["user"]["id"], body["channel"]["id"]
    if admin != config.ADMIN_CHANNEL_ID or user not in config.ADMIN_USER_IDS:
        return
    action, ts = body["actions"][0], body["message"]["ts"]
    if action["action_id"] not in ("model_apply", "model_dismiss"):
        return
    # 同じ投稿の選択肢を更新中なら、新しいボタンの保存まで待ってから照合する。
    with _lock:
        before = threadstate.get(KEY)
    for card_key in ("cards", "effort_cards"):
        group = {ch: card for ch, card in before.get(card_key, {}).items()
                 if card["ts"] == ts and card["token"] == action.get("value")
                 and card["details"]["admin"] == admin}
        if group:
            break
    else:
        return
    if any(card["status"] != "pending" for card in group.values()):
        return _show_result(client, admin, ts, user, card_key, group, retry=True)
    if any(card.get("refresh") for card in group.values()):
        if not slack_reader.internal_channel(client, admin):
            return
        with _lock:
            cards = threadstate.get(KEY).get(card_key, {})
            if all(cards.get(ch) == card for ch, card in group.items()):
                _refresh_previous(client, admin, cards, ts)
                threadstate.update(KEY, **{card_key: cards})
        return
    effort_only = card_key == "effort_cards"
    model = next(iter(group.values()))["details"]["model"]
    changes = {}
    if action["action_id"] == "model_apply":
        selected = _selection(body, group)
        if not selected:
            if slack_reader.internal_channel(client, admin):
                slack_delivery.post_reply(client, admin, ts, "適用するチャンネルを選んでください。")
            return
        try:
            changes = _validated(client, model, group, selected, effort_only)
        except Exception:
            log.exception("model update validation failed")
            changes = None
        if changes is None:
            if slack_reader.internal_channel(client, admin):
                slack_delivery.post_reply(client, admin, ts,
                                          "選択先の設定かモデルを確認できません。既定は変更していません。変更を改めて依頼してください。")
            return

    if not slack_reader.internal_channel(client, admin):
        return
    # CLI の確認中に別の管理者が回答したり、新版の提案に替わったりすることがある。
    with _lock:
        data = threadstate.get(KEY)
        cards = data.get(card_key, {})
        if (any(_approval_fields(cards.get(ch, {})) != _approval_fields(card) for ch, card in group.items())
                or any(data.get("channels", {}).get(ch) != before.get("channels", {}).get(ch) for ch in changes)):
            return
        group = {ch: cards[ch] for ch in group}
        # 承認と同時に依頼元を取り出す。表示のやり直しで同じ通知を送らない。
        origins = {}
        for channel, card in group.items():
            origins[channel] = card.pop("origins", {})
            card.update(status="applied" if channel in changes else "dismissed",
                        display={"owner": user, "size": len(group)})
        if changes:
            data.setdefault("channels", {}).update(changes)
            if not effort_only:
                data["versions"] = sorted({model, *data.get("versions", [])})
        _save_decision(data, changes)
        if changes and not effort_only:
            restore([model])
    try:
        _show_result(client, admin, ts, user, card_key, group)
    finally:
        for channel in changes:
            _notify_approved(client, channel, group[channel]["details"], origins[channel])


def scan(client):
    """管理・研究チャンネルの既定と同じ系統だけを調べる。通知は固定版ごとにまとめる。"""
    if not config.ADMIN_CHANNEL_ID or not config.ADMIN_USER_IDS:
        return
    with _lock:
        data = threadstate.get(KEY)
        if time.time() - data.get("scanned", 0) < DAY:
            return
        threadstate.update(KEY, scanned=time.time())
    catalog = model_catalog.discover()
    groups = {}
    # 旧版で設定済みの管理先も、最初のメンションを待たずに確認する。
    channels = data.get("channels", {})
    for channel in dict.fromkeys([config.ADMIN_CHANNEL_ID, *channels]):
        try:
            if profile := _profile(client, channel):
                model, effort = _defaults(channel, profile, channels.get(channel, {}))
                family = model_catalog.family(model) or model
                if family in catalog:
                    groups.setdefault(family, {})[channel] = profile, model, effort
        except Exception:
            log.exception("model update check failed")
    for family, targets in groups.items():
        try:
            _offer(client, targets, catalog[family], automatic=True)
        except Exception:
            log.exception("model update notification failed")
