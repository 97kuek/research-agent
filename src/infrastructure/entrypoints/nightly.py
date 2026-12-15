"""指定した日付の棚卸しを作業場ごとに行う。"""

import logging
import time
from collections import Counter
from pathlib import Path

from ...application.review import reflect
from ...domain.models import DEFAULT_MODEL
from ...domain.profile import Profile, normalize
from ...domain.schedule import Delivery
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
    key = next(reversed(entries))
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
    target = models[profile.model or DEFAULT_MODEL]

    def ask(data):
        with runner.measure(target, "reviewer") as usage:
            answer = runner.review(data, target, usage.observe)
            usage.failed = not answer
            return answer

    # モデルを呼んだ直後に停止しても、同じ日の分は重ねて実行しない。
    notes.save_night({**state, "day": day, "running": True})
    result, tokens = reflect(notes, thread, ask, nightly_entries=entries)
    state.pop("running", None)
    state.update(day=day, digest=digest)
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


def run_once(client, day: str) -> Delivery:
    """一部の作業場で失敗しても残りを進め、配信結果を返す。"""
    sent = failed = uncertain = False
    entries = list(profiles.entries())
    works = Counter(Path(entry["work_dir"]).expanduser().resolve() for _, entry in entries if entry.get("work_dir"))
    records = experiments.load()
    for name, entry in entries:
        if entry["profile"] != "research" or not entry.get("work_dir") or entry.get("nightly_review", True) is not True:
            continue
        try:
            profile = profiles.load("research", entry)
            if works[profile.work_dir.resolve()] == 1:
                sent = _review(client, name, profile, records, day) or sent
        except (TimeoutError, ConnectionError):
            uncertain = True
        except Exception as error:
            failed = True
            log.warning("nightly review failed for %s (%s)", name, type(error).__name__)
    if uncertain:
        return Delivery.UNKNOWN
    if failed:
        if sent:
            return Delivery.PARTIAL
        raise RuntimeError("棚卸しに失敗した作業場があります")
    return Delivery.DELIVERED if sent else Delivery.SILENT
