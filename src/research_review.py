"""0時の予定で、研究ごとに新しい根拠と会話を一度だけ見直す。"""

import json
import logging
import secrets
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config, controls, experiment_records, memory, memory_review, model_updates, profiles
from . import isolated, nightly_changes, prompts, research_memory, review_card, slack_reader, threadstate
from .experiment_history import History
from .improvements import plain_instruction
from .research_memory import fingerprint
from .usage import Usage

log = logging.getLogger(__name__)

# 実験資料が大きいときは、問いと成否を一覧にして測定値を必要に応じて読む。
INLINE_METRICS_BYTES = 96 * 1024


def _replies(entry):
    """旧版の [最終返信時刻, 依頼者, {依頼ID: 返信時刻}] も返信ごとの記録として読む。"""
    if not entry or isinstance(entry[0], list):
        return entry
    last, owner = entry[:2]
    requests = entry[2] if len(entry) > 2 else {}
    replies = [[ts, owner, request] for request, ts in requests.items()]
    if last not in requests.values():
        replies.append([last, owner, None])
    return replies


def _recent(state):
    return {key: _replies(entry) for key, entry in state.get("recent", {}).items()}


def track(channel, owner, target, thread=None, ts=None, *, request_ts=None):
    """Slack の本文は保存せず、Bot とやりとりしたスレッドを次の棚卸しで読み直す。"""
    with threadstate.edit("_research_review:" + channel) as state:
        if state.get("scope") != target:
            state.clear()
        state.update(owner=owner, scope=target)
        if thread:
            recent = _recent(state)
            replied = time.time() if ts is None else float(ts)
            if request_ts and not replied - 86400 < float(request_ts) <= replied:
                request_ts = None
            # 0時を過ぎて次の人に何度返信しても、前夜の抜粋用の6件は残す。
            replies = recent.setdefault(thread, [])
            replies.append([replied, owner, request_ts])
            local = datetime.fromtimestamp(replied, ZoneInfo(config.SCHEDULE_TIMEZONE))
            cutoff = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            recent[thread] = ([r for r in replies if r[0] <= cutoff][-6:] +
                              [r for r in replies if r[0] > cutoff][-6:])
            state["recent"] = dict(sorted(recent.items(), key=lambda x: x[1][-1][0], reverse=True)[:12])


def _review_threads(threads, previous, after, due):
    recent, earlier = [], {}
    for thread, entry in threads.items():
        replies = [r for r in entry if after < r[0] <= due]
        if not replies:
            continue
        ts, owner, _ = replies[-1]
        if owner not in config.ALLOWED_USER_IDS:
            continue
        recent.append((ts, thread, owner))
        # 翌日に返信した依頼は、前夜に未確認の本人の投稿だけを補う。
        earlier[thread] = [request for _, user, request in replies
                           if user == owner and request and float(request) <= after and request not in previous][-6:]
    recent.sort(reverse=True)
    return [(thread, user) for _, thread, user in recent], earlier


def _materials(docs, evidence):
    """実測値は番号で選んでもらう。選んだ値と元の行番号は Bot が記録から引く。"""
    facts, experiments = {}, []
    for run in evidence:
        item = dict(run)
        item.pop("output_sha256", None)
        item["測定"] = {}
        for point in item.pop("metrics"):
            # モデルが選んだ後で転記に失敗し、同じ改善案を再送するのを防ぐ。
            if not slack_reader.public_metric(point):
                continue
            key = f"m{len(facts) + 1}"
            item["測定"][key] = point
            facts[key] = (item["thread_key"], point)
        experiments.append(item)
    if slack_reader.contains_credential(json.dumps(experiments, ensure_ascii=False)):
        raise ValueError("実験資料に非公開情報が含まれています。")
    return {"研究の資料": docs, "実験": experiments}, facts


def _display_value(value):
    """実験ノートの原値は保ち、小さな差がゼロに見えないよう表示だけを丸める。"""
    if value.is_integer():
        return str(value or 0).removesuffix(".0")
    if abs(value) < 0.1:
        return f"{value:.3g}"
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _note(facts, selected, result):
    lines = ["**実測値**", ""]
    for key in selected:
        thread, point = facts[key]
        name, unit = point["name"], point["unit"]
        label = {"min": "の最小値", "max": "の最大値", "first": "の初回値", "last": "の最終値"}.get(
            point.get("statistic"), "")
        display = "" if unit == "1" else " " + unit
        value = _display_value(point["value"])
        lines.append(f"- {name}{label}　{value}{display}（実験ノート {thread}、ログ {point['line_no']} 行目）")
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
    if (kind not in ("lesson", "shared", "instruction", "code") or action not in ("add", "edit", "delete")
            or (action == "add") != (target is None) or (kind == "code" and action != "add")
            or (target is not None and (not isinstance(target, str) or not target))):
        raise ValueError("変更の種類と対象が一致しません。")
    text = change.get("instruction", "")
    if (action == "delete") != (text == ""):
        raise ValueError("変更内容を確認できません。")
    if action != "delete":
        text = plain_instruction(text, 240)
    reason = plain_instruction(change["reason"], 120)
    if kind == "shared":
        if not materials.get("共有事項を自動更新") or change.get("basis") != "explicit":
            return {}, None
        return {}, dict(kind=kind, action=action, before=ids[target] if target else None,
                        instruction=text, reason=reason)
    if kind == "lesson":
        if change.get("basis") == "inferred":
            reason += "（AIの推測）"
        before = materials["教訓"][target] if target else ""
        if not (before or action == "add") or text in materials["教訓"].values():
            raise ValueError("教訓が重複しているか、対象が不明です。")
        return dict(action=action, before=before, lesson=text, reason=reason), None

    # 公開範囲が広がる提案は、研究の本文と照合する。
    source = json.dumps({k: v for k, v in materials.items() if k not in ("管理者の指示", "管理者の確認待ち", "自動の指針")},
                        ensure_ascii=False)
    for field in (reason, text):
        if any(field[i:i + 16] in source for i in range(len(field) - 15)):
            raise ValueError("資料の転記を含む改善案です。")
    basis = {"explicit": "本人の説明", "inferred": "AIの推測"}[change["basis"]]
    if kind == "instruction":
        if not materials.get("共通の指針を自動更新"):
            return {}, None
        auto = materials["自動の指針"]
        before = auto[target] if target else ""
        if text in auto.values() or any(text == row["instruction"] for row in materials["管理者の指示"].values()):
            return {}, None
        return {}, dict(kind=kind, action=action, before=before, instruction=text, reason=reason)
    return {}, dict(kind=kind, action=action,
                    instruction=text, reason=f"{reason}（{basis}）")


def _parse(text, materials, ids, *, facts=None):
    data = json.loads(text.strip().removeprefix("```json").removesuffix("```").strip())
    if not isinstance(data, dict) or data.keys() - {"evidence", "open", "question", "proposal", "preferences"}:
        raise ValueError("棚卸しの形式を確認できません。")
    # 旧形式の応答でも、個人向けの内容だけを除き、独立した研究上の提案は残す。
    private = data.pop("preferences", {})
    if isinstance(private, dict) and private:
        for key, value in list(data.items()):
            if key != "evidence" and any(isinstance(t, str) and t.strip() and t.strip() in str(value)
                                         for t in private.values()):
                del data[key]
    selected = data.pop("evidence", [])
    known = facts.keys() if facts is not None else {key for row in materials["実験"] for key in row["測定"]}
    if not isinstance(selected, list) or len(selected) > 3 or not set(selected) <= known:
        raise ValueError("実験の出典が一致しません。")
    local, admin = {}, None
    if "proposal" in data:
        try:
            local, admin = _proposal(data.pop("proposal"), materials, ids)
        except (KeyError, TypeError, ValueError):
            if not selected and not data.get("question"):
                raise
            log.warning("変更案を確認できなかったため、照合済みの実測値と相談だけを残します。")
    # 未解決の点が配列で届いても、1件なら同じ文字列の検査に通す。
    if isinstance(data.get("open"), list) and len(data["open"]) == 1:
        data["open"] = data["open"][0]
    # 120字は読みやすさの目安。少し超えただけで照合済みの実測値まで失わないようにする。
    for line in data.values():
        if (not isinstance(line, str) or len(line) > 240 or not line.isprintable()
                or slack_reader.contains_private_text(line) or any(ch in line for ch in "<>`")):
            raise ValueError("棚卸しの内容を確認できません。")
    return list(dict.fromkeys(selected)), data | local, admin


def _review_input(materials):
    """初回は更新分だけを渡し、大きな測定表は件数だけにする。"""
    runs = materials["実験"]
    encoded = json.dumps([r["測定"] for r in runs], ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode()) <= INLINE_METRICS_BYTES:
        return materials
    return {**materials, "実験": [{**r, "測定": len(r["測定"])} for r in runs],
            "測定の参照": "測定欄は件数。read_metrics で値を確認できる。"}


def _reader(client, profile, history, memories, evidence, facts, usage):
    """今回と過去で測定 ID を共有する。追加の資料を読み取れるのはこの実行の間だけ。"""
    sources = {run["thread_key"]: run["output_sha256"] for run in evidence if run["metrics"]}
    ids = {(key, point["line_no"]): label for label, (key, point) in facts.items()}
    lock = threading.Lock()

    def metrics(thread_key, **query):
        if thread_key not in sources:
            page = history.metrics(thread_key, **query)
            usage.sources.add("experiment_history")
            return page
        run = threadstate.get(thread_key).get("experiment")
        if not controls.readable_experiment(run, history.channel, config.ALLOWED_USER_IDS, history.scope):
            raise ValueError("この実験を参照できません。")
        path = threadstate.THREADS_FILE.parent / "experiments" / run["id"]
        return experiment_records.metric_page(profile.work_dir, thread_key, run, path,
                                              verified_digest=sources[thread_key], **query)

    def read(name, args):
        if (memories.owner not in config.ALLOWED_USER_IDS or profiles.current(client, history.channel) != profile
                or controls.scope(profile) != history.scope):
            raise ValueError("研究の閲覧範囲が変わりました。")
        with lock:
            if name == "read_memory":
                result = memories.read(client, nightly=True, **args)
                usage.sources.update(memories.sources)
                return result
            if name == "search_experiments":
                result = history.search(**args)
                usage.sources.add("experiment_history")
                return json.dumps(result, ensure_ascii=False)
            if name != "read_metrics":
                raise ValueError("この棚卸しでは参照できません。")
            page = metrics(**args)
            key = args["thread_key"]
            values = {}
            for point in page.pop("rows"):
                if not slack_reader.public_metric(point):
                    continue
                label = ids.setdefault((key, point["line_no"]), f"m{len(facts) + 1}")
                values[label] = facts.setdefault(label, (key, point))[1]
        return json.dumps({"測定": values, **page}, ensure_ascii=False, allow_nan=False)

    return read


@prompts.track()
def _analyze(client, run, profile, materials, active, evidence, facts, history, memories):
    prompts.record_approved(active)
    if materials.get("自動の指針"):
        prompts.nightly_rules(list(materials["自動の指針"].values()))
    materials["管理者の指示"] = {f"G{i}": row for i, row in enumerate(active.values(), 1)}
    # 管理者向けの改善を含む棚卸しは管理先のモデルで行う。資料と結果は研究ごとに分ける。
    if materials["管理者に提案可能"]:
        admin = run["channel"]
        admin_profile = profiles.current(client, admin)
        if not admin_profile or admin_profile.external:
            raise ValueError("管理チャンネルの設定を確認できません。")
        model, effort = model_updates.defaults_for(admin, admin_profile)
    else:
        model, effort = model_updates.defaults_for(history.channel, profile)
    key = f"nightly-review:{run['run_id']}"
    prompt = prompts.read(config.PROFILES_DIR / "research/nightly.md")
    payload = json.dumps(_review_input(materials), ensure_ascii=False, separators=(",", ":"))
    usage = Usage(key, model, effort, task="review", channel=history.channel)
    if evidence:
        usage.sources.add("experiment_notes")
    read = _reader(client, profile, history, memories, evidence, facts, usage)

    def parse(text):
        if history.used:
            materials["参照した過去の実験"] = history.descriptions()
        if memories.restricted:
            materials["共通の指針を自動更新"] = False
        return _parse(text, materials, memories.editable, facts=facts)

    return isolated.run(usage, prompt, payload, parse, read=read, shared_memory=memories.shared)


def _current(store, run):
    return (store.current(run["run_id"]) and run["owner"] in config.ADMIN_USER_IDS
            and run["channel"] == config.ADMIN_CHANNEL_ID)


def _channel(client, store, run, channel, state):
    if not _current(store, run):
        return "access_changed"
    key = "_research_review:" + channel
    due = run["due_at"]
    # 初回の Slack 照会から失敗しても、次の夜に未確認の会話や実験を読み直せるようにする。
    with threadstate.edit(key) as latest:
        if latest and latest.get("scope") != state["scope"]:
            return "access_changed"
        if not latest:
            latest.update(owner=state["owner"], scope=state["scope"])
        after = latest.setdefault("through", due - 86400)
        chat_after = latest.setdefault("chat_through", due - 86400)
    profile = profiles.current(client, channel)
    if not profile or not profile.research:
        return "access_changed"
    target = controls.scope(profile)
    if state["scope"] != target:
        return "access_changed"

    # 最後に会話した人が離れていても、利用中の人が終了した実験はその依頼者に引き継ぐ。
    threads = _recent(state)
    recent, earlier = _review_threads(threads, set(state.get("reviewed_requests", [])), chat_after, due)
    owner = recent[0][1] if recent else state["owner"]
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
    written = research_memory.written_documents(docs)
    changed = bool(written) and state.get("fingerprint") != fingerprint(docs)
    reviewed = set()
    chats = slack_reader.nightly_conversations(client, channel, config.ALLOWED_USER_IDS, recent,
                                              after=chat_after, until=due, earlier=earlier, reviewed=reviewed)

    selected, result, admin = [], {}, None
    status = "skipped"
    if changed or evidence or chats:
        manager = controls.improvements()
        source = manager.proposal_source(client, channel)
        can_share = bool(source)
        common = nightly_changes.rules()
        # 以前の担当者が管理者でも、研究資料や Bot の返信だけでは共有範囲を広げない。
        trusted = (owner in config.ADMIN_USER_IDS and all(user == owner for _, user in recent)
                   and any(r["発言者"] == "依頼者" for chat in chats for r in chat["会話"]))
        materials, facts = _materials(written, evidence)
        materials.update(教訓=research_memory.auto_lessons(docs), 会話=chats, 管理者に提案可能=can_share,
                         共有事項を自動更新=memory.enabled() and trusted,
                         共通の指針を自動更新=trusted and can_share and not source["is_private"],
                         自動の指針={f"A{i}": text for i, text in enumerate(common, 1)})
        active = manager.active(channel)
        if can_share and (pending := manager.pending_for(channel, client=client)):
            materials["管理者の確認待ち"] = pending
        history = History(profile.work_dir, channel, target, until=after)
        memories = memory.prepare(client, owner, channel, target)
        selected, result, admin = _analyze(
            client, run, profile, materials, active, evidence, facts, history, memories)

        def check_access(source=None):
            try:
                memory.check(client, owner, channel, target, memories.refs)
            except (ValueError, PermissionError):
                return "access_changed"
            if (not _current(store, run) or owner not in config.ALLOWED_USER_IDS
                    or any(user not in config.ALLOWED_USER_IDS for _, user in recent)
                    or any(memory.excluded(channel, ts) for ts in reviewed)
                    or source is not None and profiles.from_info(source) != profile):
                return "access_changed"

        citations = [facts[label] for label in selected]
        if (check_access() or not history.valid() or profiles.current(client, channel) != profile
                or manager.active(channel) != active
                or research_memory.documents(profile.work_dir) != docs
                or experiment_records.nightly_evidence(profile.work_dir, channel, citations=citations,
                                                       **period) != (evidence, through)):
            return "access_changed"

        status = "reviewed"
        if admin and admin["kind"] == "shared":
            if owner not in config.ADMIN_USER_IDS:
                return "access_changed"
            # 相談の根拠に使った共有文を同じ回に差し替えると、表示前の版照合で相談が消える。
            if not (result.get("question") and admin["before"]):
                try:
                    nightly_changes.apply_shared(client, owner, channel, target, due, admin)
                except ValueError:
                    log.warning("共有先か対象の版を確認できないため、共有事項の更新を見送りました。")
        elif admin and can_share and not memories.restricted:
            if admin["kind"] == "code":
                status, _ = manager.submit(client, channel=channel, before_submit=check_access, **admin)
                if status not in ("sent", "duplicate", "unconfirmed"):
                    return status
            else:
                source = manager.proposal_source(client, channel)
                if (not source or source["is_private"] or owner not in config.ADMIN_USER_IDS
                        or check_access(source) or not nightly_changes.apply_rule(owner, due, admin, common)):
                    return "access_changed"

    with threadstate.edit(key) as latest:
        if latest.get("scope") != target or latest.get("through") != after:
            return "access_changed"
        if selected:
            note = _note(facts, selected, result)
            docs, latest["progress"] = research_memory.update_progress(
                profile.work_dir, fingerprint(docs), note, latest.get("progress"))
        if "lesson" in result:
            try:
                docs = nightly_changes.apply_lesson(latest, profile.work_dir, docs, owner, due, result)
            except ValueError:
                if research_memory.documents(profile.work_dir) != docs:
                    raise
                log.warning("自動更新できない教訓を見送りました。")
        signature = fingerprint(docs)
        latest.update(through=through, chat_through=due, fingerprint=signature, reviewed_requests=sorted(reviewed))
        for thread, entry in threads.items():
            if latest.get("recent", {}).get(thread) != state["recent"][thread]:
                continue
            remaining = [r for r in entry if r[0] > due]
            if remaining:
                latest["recent"][thread] = remaining
            else:
                latest["recent"].pop(thread)
        previous = latest.get("pending")
        if result.get("question"):
            latest["pending"] = dict(owner=owner, scope=target, token=secrets.token_hex(16),
                                     admin=run["channel"], fingerprint=signature, question=result["question"])
            if memories.refs:
                latest["pending"]["memory"] = memories.refs
        elif previous and previous.get("fingerprint") != signature:
            del latest["pending"]
    if previous and previous != latest.get("pending"):
        review_card.retire(client, channel, previous)
    return status


def execute(client, store, run):
    targets = threadstate.review_targets(include_experiments_for=config.ALLOWED_USER_IDS)
    results = set()
    for channel, state in targets.items():
        try:
            results.add(_channel(client, store, run, channel, state))
        except Exception as exc:
            log.warning("nightly review failed (%s)", type(exc).__name__)
            results.add("failed")
    results.update(memory_review.execute(client, run, lambda: _current(store, run)))
    return next((s for s in ("unconfirmed", "failed", "access_changed", "sent", "reviewed") if s in results), "skipped")
