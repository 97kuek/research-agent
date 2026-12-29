"""未分析の人の評価を研究ごとに読み、既存の承認カードだけを管理先に送る。"""

import json
import logging
import tempfile
from collections import defaultdict
from itertools import batched
from pathlib import Path

from . import config, controls, model_updates, profiles, ratings, slack_reader
from .improvements import validate_improvement
from .prompts import render
from .usage import Usage

log = logging.getLogger(__name__)


def _proposal(text, samples):
    text = text.strip()
    if text.startswith("```json") and text.endswith("```"):
        text = text[7:-3].strip()
    data = json.loads(text)
    if data == {"kind": "skip"}:
        return None
    if not isinstance(data, dict) or data.get("kind") not in ("instruction", "code"):
        raise ValueError("改善方法が不明です。")
    basis = {"explicit": "本人の説明", "inferred": "モデルの推測"}[data["basis"]]
    reason, instruction = validate_improvement(data["reason"], data["instruction"])
    # 元の会話の長い引用を含む案を送らない。
    source = json.dumps(samples, ensure_ascii=False)
    for field in (reason, instruction):
        if any(field[i:i + 16] in source for i in range(len(field) - 15)):
            raise ValueError("資料の転記を含む改善案です。")
    up = sum(item["評価"] == "👍" for item in samples)
    reason = f"夜間の評価 👍{up} 👎{len(samples) - up}（{basis}）{reason}"
    validate_improvement(reason, instruction)
    return dict(kind=data["kind"], reason=reason, instruction=instruction)


def analyze(client, run, run_turn, channel, profile, samples, *, instructions, parse):
    """評価と研究の棚卸しを別々の空の作業場で行い、出力の検査まで計測する。"""
    model, effort = model_updates.defaults_for(channel, profile)
    key = f"rating-review:{run['run_id']}"
    usage = Usage(key, model, effort, None, False, review=True)
    error = True
    try:
        with tempfile.TemporaryDirectory() as folder:
            isolated = profiles.Profile("rating-review", instructions, '{"autoMemoryEnabled":false}',
                                        work_dir=Path(folder), effort=effort)
            text, _, failed = run_turn(client, channel, None, json.dumps(samples, ensure_ascii=False), None,
                                       model, isolated, usage, {"AGENT_THREAD": key}, 0)
        if failed:
            raise RuntimeError("評価の分析に失敗しました。")
        proposal = parse(text, samples)
        error = False
        return proposal
    except Exception as exc:
        if not usage.failure:
            usage.failed(exc)
        raise
    finally:
        usage.finish(error)


def current(store, run):
    return (store.current(run["run_id"]) and run["owner"] in config.ADMIN_USER_IDS
            and run["channel"] == config.ADMIN_CHANNEL_ID)


def _batch(client, store, run, run_turn, channel, batch):
    if not current(store, run):
        return "access_changed"
    manager = controls.improvements()
    source = manager.proposal_source(client, channel)
    if not source:
        return "access_changed"
    profile = profiles.from_info(source)
    if not profile or profile.name != "research" or not profile.guard:
        return "access_changed"
    samples, votes = [], []
    for vote in batch:
        context = slack_reader.rating_context(client, channel, config.ALLOWED_USER_IDS, vote.thread_ts,
                                              vote.message_ts, vote.user_id)
        if context is None:
            # 削除された投稿の理由は推測しない。通信失敗は例外になり、次回に残る。
            ratings.mark_reviewed([vote])
            continue
        samples.append({"評価": "👍" if vote.value == "up" else "👎", **context})
        votes.append(vote)
    if not votes or not set(votes).issubset(ratings.pending()):
        return "skipped"
    proposal = analyze(client, run, run_turn, channel, profile, samples,
                       instructions=render("rating_review"), parse=_proposal)
    if not proposal:
        ratings.mark_reviewed(votes, require_all=True)
        return "skipped"

    def claim_votes(current_source):
        # 投稿直前の公開範囲の確認が済んでから、分析に使った全票を一括で確定する。
        if (not current(store, run) or profiles.from_info(current_source) != profile
                or any(v.user_id not in config.ALLOWED_USER_IDS for v in votes)):
            return "access_changed"
        if not ratings.mark_reviewed(votes, require_all=True):
            return "skipped"

    status, _ = manager.submit(client, channel=channel, before_submit=claim_votes, **proposal)
    if status == "failed":
        ratings.retry_review(votes)
    return status


def execute(client, store, run, run_turn):
    """0時の時点で残っていた票だけを対象にする。予定の履歴には本文を残さない。"""
    groups = defaultdict(list)
    for vote in ratings.pending():
        if vote.user_id in config.ALLOWED_USER_IDS and vote.action_ts <= run["due_at"] * 1_000_000:
            groups[vote.channel].append(vote)
    results = set()
    for channel, votes in groups.items():
        for batch in batched(votes, 6):
            try:
                results.add(_batch(client, store, run, run_turn, channel, batch))
            except Exception as exc:
                # Slack やモデルのエラー文には会話が含まれ得る。
                log.warning("rating review failed run_id=%s (%s)", run["run_id"], type(exc).__name__)
                results.add("failed")
    return next((s for s in ("unconfirmed", "failed", "access_changed", "sent") if s in results), "skipped")
