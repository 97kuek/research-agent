"""0時の予定で、研究ごとに新しい根拠・会話・評価を一度だけ見直す。"""

import json
import logging
import secrets
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from . import config, controls, experiment_records, model_updates, profiles, ratings
from . import registry, research_memory, slack_reader, threadstate
from .improvements import plain_instruction
from .research_memory import fingerprint
from .usage import Usage

log = logging.getLogger(__name__)

# 実験資料が大きいときは、問いと成否を一覧にして測定値を必要に応じて読む。
INLINE_METRICS_BYTES = 96 * 1024


def track(channel, owner, target, thread=None, ts=None):
    """Slack の本文は保存せず、Bot とやりとりしたスレッドを次の棚卸しで読み直す。"""
    with threadstate.edit("_research_review:" + channel) as state:
        if state.get("scope") != target:
            state.clear()
        state.update(owner=owner, scope=target)
        if thread:
            recent = state.setdefault("recent", {})
            recent[thread] = [time.time() if ts is None else float(ts), owner]
            state["recent"] = dict(sorted(recent.items(), key=lambda x: x[1], reverse=True)[:12])


def _materials(docs, evidence):
    """実測値は番号で選んでもらう。選んだ値と元の行番号は Bot が記録から引く。"""
    facts, experiments = {}, []
    for run in evidence:
        item = dict(run)
        item["測定"] = {}
        for point in item.pop("metrics"):
            # モデルが選んだ後で転記に失敗し、同じ改善案を再送するのを防ぐ。
            label = point["name"] + " " + point["unit"]
            if slack_reader.contains_private_text(label) or any(c in label for c in "<>`"):
                continue
            key = f"m{len(facts) + 1}"
            item["測定"][key] = point
            facts[key] = (item["thread_key"], point)
        experiments.append(item)
    if slack_reader.contains_credential(json.dumps(experiments, ensure_ascii=False)):
        raise ValueError("実験資料に非公開情報が含まれています。")
    return {"研究の資料": docs, "実験": experiments}, facts


def _note(facts, selected, result):
    lines = ["**実測値**", ""]
    for key in selected:
        thread, point = facts[key]
        name, unit = point["name"], point["unit"]
        label = {"min": "の最小値", "max": "の最大値", "first": "の初回値", "last": "の最終値"}.get(
            point.get("statistic"), "")
        display = "" if unit == "1" else " " + unit
        lines.append(f"- {name}{label}　{point['value']}{display}（実験ノート {thread}、ログ {point['line_no']} 行目）")
    if result.get("open"):
        lines.extend(["", "**まだ分からないこと**", "", result["open"]])
    return "\n".join(lines)


def _proposal(change, materials, ids):
    """変更前の原文と承認先は、モデルが選んだ候補の ID から引き直す。"""
    if not isinstance(change, dict) or change.keys() - {
        "kind", "action", "target", "instruction", "reason", "basis", "shareable", "subject"
    }:
        raise ValueError("変更案の形式を確認できません。")
    kind, action = change["kind"], change["action"]
    target = change.get("target")
    if (kind not in ("lesson", "instruction", "code") or action not in ("add", "edit", "delete")
            or (action == "add") != (target is None) or (kind == "code" and action != "add")):
        raise ValueError("変更の種類と対象が一致しません。")
    text = change.get("instruction", "")
    if (action == "delete") != (text == ""):
        raise ValueError("変更内容を確認できません。")
    if action != "delete":
        text = plain_instruction(text, 240)
    reason = plain_instruction(change["reason"], 120)
    if kind == "lesson":
        if change.get("basis") == "inferred":
            reason += "（AIの推測）"
        before = materials["教訓"][target] if target else ""
        if not (before or action == "add") or text in materials["教訓"].values():
            raise ValueError("教訓が重複しているか、対象が不明です。")
        local = dict(action=action, before=before, lesson=text, reason=reason,
                     shareable=action == "add" and change.get("shareable") is True)
        if action == "edit" and "subject" in change:
            try:
                local["subject"] = plain_instruction(change["subject"], 12)
            except ValueError:
                # 表示名だけが不適切なら、カードには共通のボタン名を使う。
                pass
        return local, None

    # 研究資料の文を管理先に直接引用しない。対象の指示は管理先で既に承認済み。
    source = json.dumps({k: v for k, v in materials.items() if k != "管理者の指示"}, ensure_ascii=False)
    for field in (reason, text):
        if any(field[i:i + 16] in source for i in range(len(field) - 15)):
            raise ValueError("資料の転記を含む改善案です。")
    basis = {"explicit": "本人の説明", "inferred": "AIの推測"}[change["basis"]]
    return {}, dict(kind=kind, action=action, target_id=ids[target] if target is not None else None,
                    instruction=text, reason=f"{reason}（{basis}）")


def _parse(text, materials, ids):
    data = json.loads(text.strip().removeprefix("```json").removesuffix("```").strip())
    if not isinstance(data, dict) or data.keys() - {"evidence", "open", "question", "proposal"}:
        raise ValueError("棚卸しの形式を確認できません。")
    selected = data.pop("evidence", [])
    known = {key for row in materials["実験"] for key in row["測定"]}
    if not isinstance(selected, list) or len(selected) > 3 or not set(selected) <= known:
        raise ValueError("実験の出典が一致しません。")
    local, admin = {}, None
    if "proposal" in data:
        local, admin = _proposal(data.pop("proposal"), materials, ids)
    for line in data.values():
        if (not isinstance(line, str) or len(line) > 120 or not line.isprintable()
                or slack_reader.contains_private_text(line) or any(ch in line for ch in "<>`")):
            raise ValueError("棚卸しの内容を確認できません。")
    return list(dict.fromkeys(selected)), data | local, admin


def _review_input(materials, folder):
    """一時フォルダには照合・公開範囲の確認を済ませた今回の測定値だけを置く。"""
    measurements = {run["thread_key"]: run["測定"] for run in materials["実験"] if run["測定"]}
    encoded = json.dumps({"nightly_metrics": measurements}, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode()) <= INLINE_METRICS_BYTES:
        return materials, None
    (folder / "context.json").write_text(encoded, encoding="utf-8")
    experiments = [{**run, "測定": len(run["測定"])} for run in materials["実験"]]
    return {**materials, "実験": experiments,
            "測定の参照": "測定欄は件数。判断に必要な値を read_metrics で確認し、根拠にする測定 ID を選ぶ。"}, folder


def _analyze(client, run, run_turn, channel, profile, materials, active):
    ids = {f"G{i}": key for i, key in enumerate(active, 1)}
    materials["管理者の指示"] = {label: active[key] for label, key in ids.items()}
    # 管理者向けの改善を含む棚卸しは管理先のモデルで行う。資料と結果は研究ごとに分ける。
    if materials["管理者に提案可能"]:
        admin = run["channel"]
        admin_profile = profiles.current(client, admin)
        if not admin_profile or admin_profile.external:
            raise ValueError("管理チャンネルの設定を確認できません。")
        model, effort = model_updates.defaults_for(admin, admin_profile)
    else:
        model, effort = model_updates.defaults_for(channel, profile)
    key = f"nightly-review:{run['run_id']}"
    usage = Usage(key, model, effort, None, False, review=True)
    error = True
    try:
        with tempfile.TemporaryDirectory() as folder:
            prompt = (config.PROFILES_DIR / "research/nightly.md").read_text()
            inputs, request_dir = _review_input(materials, Path(folder))
            isolated = profiles.Profile("nightly-review", prompt, '{"autoMemoryEnabled":false}',
                                        work_dir=Path(folder), effort=effort, request_dir=request_dir)
            payload = json.dumps(inputs, ensure_ascii=False, separators=(",", ":"))
            text, _, failed = run_turn(client, channel, None, payload, None, model, isolated, usage,
                                       {"AGENT_THREAD": key}, 0)
        if failed:
            raise RuntimeError("棚卸しに失敗しました。")
        result = _parse(text, materials, ids)
        error = False
        return result
    except Exception as exc:
        if not usage.failure:
            usage.failed(exc)
        raise
    finally:
        usage.finish(error)


def _feedback(client, channel, votes):
    samples, used = [], []
    for vote in votes[:6]:
        context = slack_reader.rating_context(client, channel, config.ALLOWED_USER_IDS, vote.thread_ts,
                                              vote.message_ts, vote.user_id)
        if context is None:
            ratings.mark_reviewed([vote])
            continue
        samples.append({"評価": "👍" if vote.value == "up" else "👎", **context})
        used.append(vote)
    return samples, used


def _current(store, run):
    return (store.current(run["run_id"]) and run["owner"] in config.ADMIN_USER_IDS
            and run["channel"] == config.ADMIN_CHANNEL_ID)


def _channel(client, store, run, run_turn, channel, state, votes):
    if not _current(store, run):
        return "access_changed"
    key = "_research_review:" + channel
    due = run["due_at"]
    # 初回の Slack 照会から失敗しても、次の夜に未確認の会話や実験を読み直せるようにする。
    if state:
        with threadstate.edit(key) as latest:
            if latest and latest.get("scope") != state["scope"]:
                return "access_changed"
            if not latest:
                latest.update(owner=state["owner"], scope=state["scope"])
            after = latest.setdefault("through", due - 86400)
            chat_after = latest.setdefault("chat_through", due - 86400)
    manager = controls.improvements()
    can_share = bool(manager.proposal_source(client, channel))
    if votes and not can_share:
        if not state:
            return "access_changed"
        votes = []  # 管理先に共有できない評価は保留。研究内の整理は続ける。
    profile = profiles.current(client, channel)
    if not profile or profile.external or profile.name != "research" or not profile.guard:
        return "access_changed"
    target = controls.scope(profile)
    if state.get("scope", target) != target:
        return "access_changed"

    # 最後に会話した人が離れていても、利用中の人が終了した実験はその依頼者に引き継ぐ。
    owner = state.get("owner") if state else votes[0].user_id
    # 以前に評価だけ記録されたチャンネルでは、フォルダの照合が済むまで評価だけを扱う。
    samples, votes = _feedback(client, channel, votes)
    docs, evidence, recent, chats = {}, [], [], []
    changed = False
    if state:
        period = dict(after=after, until=due, allowed=config.ALLOWED_USER_IDS, scope=target)
        evidence, through = experiment_records.nightly_evidence(profile.work_dir, channel, **period)
        if evidence:
            last = threadstate.get(evidence[-1]["thread_key"]).get("experiment", {})
            if not controls.readable_experiment(last, channel, config.ALLOWED_USER_IDS, target):
                return "access_changed"
            owner = last["owner"]
        if owner not in config.ALLOWED_USER_IDS:
            return "access_changed"
        docs = research_memory.documents(profile.work_dir)
        changed = state.get("fingerprint") != fingerprint(docs) and any(
            text.strip() and text != (registry.TEMPLATES / name).read_text() for name, text in docs.items())
        recent = [(thread, user) for thread, (ts, user) in state.get("recent", {}).items()
                  if ts <= due and user in config.ALLOWED_USER_IDS and not any(v.thread_ts == thread for v in votes)]
        chats = slack_reader.nightly_conversations(client, channel, config.ALLOWED_USER_IDS, recent,
                                                  after=chat_after, until=due)

    selected, result, admin = [], {}, None
    status = "skipped"
    if changed or evidence or chats or samples:
        if votes and not set(votes).issubset(ratings.pending()):
            return "skipped"
        materials, facts = _materials(docs, evidence)
        materials.update(教訓=research_memory.lessons(docs), 会話=chats, 評価=samples,
                         管理者に提案可能=can_share, 研究に保存可能=bool(state))
        active = manager.active(channel)
        selected, result, admin = _analyze(client, run, run_turn, channel, profile, materials, active)
        if not state and (result.get("action") or result.get("question")):
            return "access_changed"
        if (not _current(store, run) or profiles.current(client, channel) != profile
                or owner not in config.ALLOWED_USER_IDS or manager.active(channel) != active
                or any(user not in config.ALLOWED_USER_IDS for _, user in recent)
                or state and (research_memory.documents(profile.work_dir) != docs
                              or experiment_records.nightly_evidence(profile.work_dir, channel, **period)
                              != (evidence, through))):
            return "access_changed"

        def claim_votes(source=None):
            if (not _current(store, run) or any(v.user_id not in config.ALLOWED_USER_IDS for v in votes)
                    or source is not None and profiles.from_info(source) != profile):
                return "access_changed"
            if votes and not ratings.mark_reviewed(votes, require_all=True):
                return "skipped"

        if admin and can_share:
            status, _ = manager.submit(client, channel=channel, before_submit=claim_votes, **admin)
            if status == "failed" and votes:
                ratings.retry_review(votes)
            if status not in ("sent", "duplicate", "unconfirmed"):
                return status
        elif stopped := claim_votes():
            return stopped
        elif state:
            status = "reviewed"
    if not state:
        return status

    with threadstate.edit(key) as latest:
        if latest.get("scope") != target or latest.get("through") != after:
            return "access_changed"
        if selected:
            note = _note(facts, selected, result)
            docs, latest["progress"] = research_memory.update_progress(
                profile.work_dir, fingerprint(docs), note, latest.get("progress"))
        signature = fingerprint(docs)
        latest.update(through=through, chat_through=due, fingerprint=signature)
        for thread, pair in state.get("recent", {}).items():
            if pair[0] <= due and latest.get("recent", {}).get(thread) == pair:
                latest["recent"].pop(thread)
        if result.get("question") or result.get("action"):
            result.pop("open", None)
            latest["pending"] = dict(owner=owner, scope=target, token=secrets.token_hex(16),
                                     admin=run["channel"], fingerprint=signature, **result)
        elif latest.get("pending", {}).get("fingerprint") != signature:
            latest.pop("pending", None)
    return status


def execute(client, store, run, run_turn):
    groups = defaultdict(list)
    for vote in ratings.pending():
        if vote.user_id in config.ALLOWED_USER_IDS and vote.action_ts <= run["due_at"] * 1_000_000:
            groups[vote.channel].append(vote)
    targets = threadstate.review_targets()
    runs = sorted(threadstate.experiments().values(), key=lambda r: r.get("started") or 0, reverse=True)
    for previous in runs:
        channel, target = previous.get("channel"), previous.get("scope")
        if channel and target and previous.get("owner") in config.ALLOWED_USER_IDS:
            targets.setdefault(channel, dict(scope=target, owner=previous["owner"]))
    results = set()
    for channel in dict.fromkeys([*targets, *groups]):
        try:
            results.add(_channel(client, store, run, run_turn, channel, targets.get(channel, {}), groups[channel]))
        except Exception as exc:
            log.warning("nightly review failed (%s)", type(exc).__name__)
            results.add("failed")
    return next((s for s in ("unconfirmed", "failed", "access_changed", "sent", "reviewed") if s in results), "skipped")
