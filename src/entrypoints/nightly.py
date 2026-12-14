"""常駐中の日付変更で研究ごとに棚卸しする。実験通知は別のスレッドで続ける。"""

import logging
import threading
import time
from collections import Counter
from pathlib import Path

from ..application.review import reflect
from ..application.usage import RunUsage
from ..cli import runner
from ..domain.models import DEFAULT_MODEL
from ..domain.profile import Profile, normalize
from ..settings.models import catalog
from ..slack import replies, review
from ..storage import experiments, profiles, research

log = logging.getLogger(__name__)


def _deliver(client, notes: research.Notes, state: dict) -> None:
    if pending := state.get("pending"):
        if time.time() - pending["at"] < research.EXPIRY:
            replies.reply(client, notes.channel, pending["thread"], pending["text"], blocks=pending["blocks"])
        del state["pending"]
        notes.save_night(state)


def _review(client, name: str, profile: Profile, records: dict, day: str) -> None:
    if not profile.is_research or not profile.research_owner:
        return
    key = research.last_experiment(profile.work_dir.resolve())
    if not key or not records.get(key, {}).get("notified"):
        return
    channel, thread, _ = key.split(":")
    notes = research.Notes(profile, channel, profile.research_owner)
    state = notes.read_night()
    digest = notes.digest()
    due = state.get("day") != day and state.get("digest") != digest
    if not due and not state.get("pending"):
        return

    # 台帳内の宛先だけを信用せず、現在の Slack の名前と設定を照合する。
    info = client.conversations_info(channel=channel)["channel"]
    if info.get("is_archived") or normalize(name) not in {normalize(info[k]) for k in ("name", "name_normalized") if info.get(k)}:
        return
    _deliver(client, notes, state)
    if not due:
        return
    target = catalog.current()[profile.model or DEFAULT_MODEL]
    usage = RunUsage(target.label, None, role="reviewer")
    result, tokens = reflect(notes, thread, lambda data: runner.review(data, target, usage.observe), nightly=True)
    state = {"day": day, "digest": digest}
    if result and tokens:
        text, blocks = review.describe(result, tokens)
        state["pending"] = {"text": text, "blocks": blocks, "thread": thread, "at": time.time()}
    notes.save_night(state)
    _deliver(client, notes, state)
    log.info("nightly review completed model=%s updated=%s proposals=%d tokens=%s", usage.model, bool(result), len(tokens), usage.tokens)


def run_once(client, day: str) -> None:
    entries = list(profiles.entries())
    works = Counter(Path(entry["work_dir"]).expanduser().resolve() for _, entry in entries if entry.get("work_dir"))
    records = experiments.load()
    for name, entry in entries:
        if entry["profile"] != "research" or not entry.get("work_dir") or entry.get("nightly_review", True) is not True:
            continue
        try:
            profile = profiles.load("research", entry)
            if works[profile.work_dir.resolve()] == 1:
                _review(client, name, profile, records, day)
        except Exception as error:
            log.warning("nightly review failed for %s (%s)", name, type(error).__name__)


def tick(client, now: time.struct_time) -> None:
    day = time.strftime("%Y-%m-%d", now)
    last = research.last_night()
    if last >= day:
        return
    # 初回は次の0時から。停止中に日をまたいだ場合は最新の1回だけ補う。
    if last or now.tm_hour == 0:
        run_once(client, day)
    research.finish_night(day)


def start(client) -> None:
    def loop():
        while True:
            try:
                tick(client, time.localtime())
            except Exception as error:
                log.warning("nightly schedule failed (%s)", type(error).__name__)
            time.sleep(30)

    threading.Thread(target=loop, name="nightly-review", daemon=True).start()
