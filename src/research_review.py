"""毎晩、同じ研究で変わった資料と照合済みの実験から現在地を見直す。"""

import json
import logging
import secrets

from . import config, controls, experiment_records, profiles, rating_review, registry, research_memory, slack_reader, threadstate
from .improvements import validate_improvement
from .research_memory import fingerprint

log = logging.getLogger(__name__)


def track(channel, owner, target):
    key = "_research_review:" + channel
    state = threadstate.get(key)
    if state.get("scope") == target and state.get("owner") == owner:
        return
    with threadstate.edit(key) as state:
        if state.get("scope") != target:
            state.clear()
        state.update(owner=owner, scope=target)


def _materials(docs, evidence):
    """実測値は番号で選んでもらう。選んだ値と元の行番号は Bot が記録から引く。"""
    facts, experiments = {}, []
    for run in evidence:
        item = dict(run)
        points = item.pop("metrics", [])
        for metric in item.get("metric_summary", []):
            for bound in ("min", "max"):
                points.append(dict(name=metric["name"], unit=metric["unit"], value=metric[bound],
                                   line_no=metric[f"first_{bound}_line"], statistic=bound))
        item["測定"] = {}
        for point in points:
            key = f"m{len(facts) + 1}"
            item["測定"][key] = point
            facts[key] = (item["thread_key"], point)
        experiments.append(item)
    if slack_reader.contains_credential(json.dumps(experiments, ensure_ascii=False)):
        raise ValueError("実験資料に非公開情報が含まれています。")
    return {"研究の資料": docs, "実験": experiments}, facts


def _parse(text, materials):
    text = text.strip().removeprefix("```json").removesuffix("```").strip()
    data = json.loads(text)
    if not isinstance(data, dict) or data.keys() - {"evidence", "open", "question", "lesson", "reason"}:
        raise ValueError("棚卸しの形式を確認できません。")
    ids = data.pop("evidence", [])
    known = {key for row in materials["実験"] for key in row["測定"]}
    if not isinstance(ids, list) or len(ids) > 3 or not set(ids) <= known:
        raise ValueError("実験の出典が一致しません。")
    for line in data.values():
        if (not isinstance(line, str) or len(line) > 120 or not line.isprintable()
                or slack_reader.contains_private_text(line) or any(ch in line for ch in "<>`")):
            raise ValueError("棚卸しの内容を確認できません。")
    if data.get("lesson") or data.get("reason"):
        data["reason"], data["lesson"] = validate_improvement(data.get("reason"), data.get("lesson"))
    return data, list(dict.fromkeys(ids))


def _note(facts, selected, result):
    lines = []
    for key in selected:
        thread, point = facts[key]
        name, unit = point["name"], point["unit"]
        if slack_reader.contains_private_text(name + " " + unit) or any(c in name + unit for c in "<>`"):
            raise ValueError("転記できない測定名です。")
        label = {"min": "の最小値", "max": "の最大値"}.get(point.get("statistic"), "")
        display = "" if unit == "1" else " " + unit
        lines.append(f"- {name}{label}　{point['value']}{display}（実験ノート {thread}、ログ {point['line_no']} 行目）")
    if result.get("open"):
        lines.append("- 未解決　" + result["open"])
    return "\n".join(lines)


def _channel(client, store, run, run_turn, channel, state):
    target = state["scope"]
    owner = state["owner"]
    key = "_research_review:" + channel

    def current():
        if not rating_review.current(store, run) or owner not in config.ALLOWED_USER_IDS:
            return None
        profile = profiles.current(client, channel)
        if (profile and not profile.external and profile.name == "research" and profile.guard
                and controls.scope(profile) == target):
            return profile

    profile = current()
    if not profile:
        return "access_changed"
    docs = research_memory.documents(profile.work_dir)
    before = fingerprint(docs)
    # 初回に分析が失敗しても、次の0時に同じ未確認の実験から再開する。
    with threadstate.edit(key) as latest:
        if latest and latest.get("scope") != target:
            return "access_changed"
        if not latest:
            latest.update(owner=owner, scope=target)
        after = latest.setdefault("through", run["due_at"] - 86400)
    period = dict(after=after, until=run["due_at"], allowed=config.ALLOWED_USER_IDS, scope=target)
    evidence, through = experiment_records.nightly_evidence(profile.work_dir, channel, **period)
    # 空の雛形の作成や自分が整理した欄だけではモデルを呼ばない。
    changed = before != state.get("fingerprint") and any(
        text.strip() and text != (registry.TEMPLATES / name).read_text() for name, text in docs.items())
    result, selected = {}, []
    if changed or evidence:
        materials, facts = _materials(docs, evidence)
        result, selected = rating_review.analyze(
            client, run, run_turn, channel, profile, materials,
            instructions=(config.PROFILES_DIR / "research/nightly.md").read_text(), parse=_parse)
        if (not current() or research_memory.documents(profile.work_dir) != docs
                or experiment_records.nightly_evidence(profile.work_dir, channel, **period) != (evidence, through)):
            return "access_changed"
    if evidence:
        last = threadstate.get(evidence[-1]["thread_key"]).get("experiment", {})
        if not controls.readable_experiment(last, channel, config.ALLOWED_USER_IDS, target):
            return "access_changed"
        owner = last["owner"]
    with threadstate.edit(key) as latest:
        if latest.get("scope") != target or latest.get("through") != after:
            return "access_changed"
        progress = state.get("progress")
        if selected:
            note = _note(facts, selected, result)
            docs, progress = research_memory.update_progress(profile.work_dir, before, note, progress)
        signature = fingerprint(docs)
        latest.update(through=through, fingerprint=signature, progress=progress)
        if result.get("question") or result.get("lesson"):
            latest["pending"] = dict(owner=owner, scope=target, token=secrets.token_hex(16),
                                     admin=run["channel"], fingerprint=signature,
                                     question=result.get("question", ""), lesson=result.get("lesson", ""),
                                     reason=result.get("reason", ""))
        elif latest.get("pending", {}).get("fingerprint") != signature:
            latest.pop("pending", None)
    return "reviewed" if changed or evidence else "skipped"


def execute(client, store, run, run_turn):
    results = set()
    targets = threadstate.review_targets()
    # 導入前から稼働している研究は、直近の実験の本人と作業場を改めて照合する。
    runs = sorted(threadstate.experiments().values(), key=lambda r: r.get("started") or 0, reverse=True)
    for previous in runs:
        channel, target = previous.get("channel"), previous.get("scope")
        if channel and target and previous.get("owner") in config.ALLOWED_USER_IDS:
            targets.setdefault(channel, dict(scope=target, owner=previous["owner"]))
    for channel, state in targets.items():
        try:
            results.add(_channel(client, store, run, run_turn, channel, state))
        except Exception as exc:
            log.warning("research review failed (%s)", type(exc).__name__)
            results.add("failed")
    return next((s for s in ("failed", "access_changed", "reviewed") if s in results), "skipped")
