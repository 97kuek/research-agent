"""指定した日付の棚卸しを作業場ごとに行う。"""

import logging
import time
from collections import Counter
from pathlib import Path

from ...application.review import reflect
from ...domain.profile import Profile, normalize
from ...domain.schedule import Delivery, review_id
from ..cli import runner
from ..settings.models import catalog
from ..slack import replies, review
from ..storage import experiments, profiles, research

log = logging.getLogger(__name__)


def _deliver(client, notes: research.Notes, state: dict) -> bool:
    sent = False
    if pending := state.get("pending"):
        if time.time() - pending["at"] < research.EXPIRY:
            # 投稿後の応答消失は再送せず、運用者が照合できるように残す。
            state["unconfirmed"] = state.pop("pending")
            notes.save_night(state)
            replies.reply(client, notes.channel, pending["thread"], pending["text"], blocks=pending["blocks"])
            del state["unconfirmed"]
            sent = True
        else:
            del state["pending"]
        notes.save_night(state)
    return sent


def _review(client, name: str, profile: Profile, records: dict, day: str) -> bool:
    if not profile.is_research or not profile.research_owner:
        return False
    entries = research.nightly_entries(profile.work_dir.resolve())
    if not entries:
        return False
    # 直接 CLI には Slack の返信先がない。最新の監視実験を引き続き使う。
    key = next((item for item in reversed(entries) if ":local:" not in item), None)
    if not key:
        return False
    if not records.get(key, {}).get("notified"):
        return False
    channel, thread, _ = key.split(":")
    notes = research.Notes(profile, channel, profile.research_owner)
    with notes.night_lock():
        return _review_once(client, name, profile, notes, thread, day, entries)


def _review_once(client, name: str, profile: Profile, notes: research.Notes, thread: str, day: str, entries: dict[str, str]) -> bool:
    state = notes.read_night()
    digest = notes.digest(entries)
    due = state.get("day", "") < day and state.get("digest") != digest
    if not due and not state.get("pending"):
        return False

    # 台帳内の宛先だけを信用せず、現在の Slack の名前と設定を照合する。
    info = client.conversations_info(channel=notes.channel)["channel"]
    if info.get("is_archived") or normalize(name) not in {normalize(info[k]) for k in ("name", "name_normalized") if info.get(k)}:
        return False
    sent = _deliver(client, notes, state)
    if not due:
        return sent
    models = catalog.current()
    target = models[profile.model or catalog.default(models)]

    # 実行権は失敗時も保持する。検査や保存が失敗したら前回の digest を維持する。
    state.pop("running", None)
    state["day"] = day
    notes.save_night({**state, "running": True})
    try:
        with runner.measure(target, "reviewer") as usage:
            result, tokens = reflect(notes, thread, lambda data: runner.review(data, target, usage.observe), nightly_entries=entries)
    except (TimeoutError, ConnectionError):
        raise  # 結果不明のときは開始記録を残す。
    except Exception:
        notes.save_night(state)
        raise
    state["digest"] = notes.digest(entries) if result and result.resolved else digest
    if result and (tokens or result.advice):
        with runner.measure(target, "reporter") as report_usage:
            text = runner.write_review(result, target, report_usage.observe)
        blocks = review.choices(result, tokens)
        log.info("nightly report model=%s failed=%s tokens=%s", report_usage.model, report_usage.failed, report_usage.tokens)
        state["pending"] = {"text": text, "blocks": blocks, "thread": thread, "at": time.time()}
    notes.save_night(state)
    sent = _deliver(client, notes, state) or sent
    log.info("nightly review completed model=%s updated=%s proposals=%d", target.label, bool(result), len(tokens))
    return sent


def targets():
    """重複する作業場を除き、設定と実行の両方で同じ対象を照合する。"""
    entries = [(name, entry, Path(entry["work_dir"]).expanduser().resolve())
               for name, entry in profiles.entries() if entry.get("work_dir")]
    counts = Counter(path for _, _, path in entries)
    return {review_id(str(path)): (name, entry) for name, entry, path in entries
            if counts[path] == 1 and entry["profile"] == "research" and entry.get("nightly_review", True) is True}


def run_once(client, day: str, scope: str) -> Delivery:
    target = targets().get(scope)
    if not target:
        return Delivery.NO_TARGET
    name, entry = target
    try:
        profile = profiles.load("research", entry)
        sent = _review(client, name, profile, experiments.load(), day)
        return Delivery.DELIVERED if sent else Delivery.SILENT
    except (TimeoutError, ConnectionError):
        return Delivery.UNKNOWN
