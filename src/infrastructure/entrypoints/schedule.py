"""常駐プロセスから組み込みと Slack 登録分を同じ定期実行に渡す。"""

import logging
import threading
import time
import tomllib
from datetime import date, datetime, timedelta
from functools import partial

from ...application import polling
from ...application.schedule import Job, run_due
from ...domain.schedule import BUILTINS, Delivery, Schedule
from ..settings.config import CONFIG_DIR, RUNTIME_DIR
from ..storage import profiles, research
from ..storage.jobs import Jobs
from . import channel_jobs, feedback, nightly, operations

log = logging.getLogger(__name__)
store = Jobs(RUNTIME_DIR / "state" / "jobs.sqlite3")
JOBS_FILE = CONFIG_DIR / "jobs.toml"
active: dict[str, Schedule] = {}
defaults: dict[str, Schedule] = {}
paused: dict[str, Schedule] = {}


def refresh() -> None:
    """ファイルで有効な組み込みだけ、Slack で承認された変更を反映する。"""
    global active, paused
    enabled, stopped = {}, {}
    overrides = store.overrides()
    for name, default in defaults.items():
        timing, disabled = overrides.get(name, (None, False))
        (stopped if disabled else enabled)[name] = timing or default
    active, paused = enabled, stopped


def builtins(client) -> list[Job]:
    def review(scope: str, slot: datetime) -> Delivery:
        return nightly.run_once(client, slot.date().isoformat(), scope)

    actions = {"usage_dashboard": partial(operations.publish, client, store),
               "release_check": partial(feedback.check, client, store)}
    config = tomllib.loads(JOBS_FILE.read_text()) if JOBS_FILE.exists() else {"nightly_review": {"at": "00:00"}}
    jobs = []
    for name, item in config.items():
        if name not in BUILTINS or not isinstance(item, dict) or set(item) - {"enabled", "at", "weekday"} or type(item.get("enabled", True)) is not bool:
            raise ValueError(f"定期実行の設定を確認してください ({name})")
        if item.get("enabled", True):
            timing = Schedule(item["at"], item.get("weekday"))
            if name == "nightly_review":
                jobs.extend(Job(key, timing, partial(review, key)) for key in nightly.targets())
            elif name != "usage_dashboard" or any(entry.get("operations") is True for _, entry in profiles.entries()):
                jobs.append(Job(name, timing, actions[name]))
    return jobs


def initialize(client, now: datetime) -> list[Job]:
    store.initialize()
    return configure(client, now, startup=True)


def configure(client, now: datetime, *, startup=False) -> list[Job]:
    global active, defaults, paused
    try:
        jobs = builtins(client)
    except (OSError, ValueError, KeyError) as error:
        active, defaults, paused = {}, {}, {}
        log.error("could not load built-in schedules (%s)", type(error).__name__)
        return []
    if startup:
        store.migrate_reviews([job.id for job in jobs if job.id.startswith("nightly_review:")])
    latest = store.latest()
    for job in jobs:
        if job.id in latest:
            continue
        # 旧版がすでに確認した日は重ねて実行しない。新設時は直前の予定を遡らない。
        is_review = job.id.startswith("nightly_review:")
        if startup and is_review and "nightly_review" not in latest and (day := research.last_night().strip()):
            baseline = job.schedule.latest(datetime.combine(date.fromisoformat(day), datetime.max.time()))
        else:
            slot = job.schedule.latest(now)
            first_hour = startup and is_review and slot.date() == now.date() and now.hour == 0
            baseline = slot - timedelta(minutes=1) if first_hour or now - slot < timedelta(minutes=1) else slot
        store.seed(job.id, baseline)
    defaults = {job.id: job.schedule for job in jobs}
    refresh()
    log.info("schedule ready builtins=%s timezone=%s", list(active), time.strftime("%Z"))
    return jobs


def tick(client, jobs: list[Job], now: datetime, submit) -> None:
    scheduled = [Job(item.id, item.schedule, partial(channel_jobs.execute, client, store, item, builtins=active), item.created)
                 for item in store.registered() if not item.paused]
    current = active
    enabled = [Job(job.id, current.get(job.id, job.schedule), job.execute, job.created) for job in jobs if job.id not in paused]
    run_due([*enabled, *scheduled], now, store, submit)


def start(client) -> None:
    # 実験の監視と会話を塞がず、別のジョブも長い棚卸しを待たずに実行できる。
    slots = threading.BoundedSemaphore(4)

    def submit(action):
        if not slots.acquire(blocking=False):
            return

        def worker():
            try:
                action()
            finally:
                slots.release()

        threading.Thread(target=worker, name="scheduled-job", daemon=True).start()

    def revision():
        path = profiles.CHANNELS_FILE
        return path.stat().st_mtime_ns if path.exists() else None

    changed = revision()

    def check():
        nonlocal initial, changed
        now = datetime.now()
        current = revision()
        if initial is None:
            initial = initialize(client, now)
        elif current != changed:
            # 再設定時には実行履歴を初期化しない。
            initial = configure(client, now)
        changed = current
        tick(client, initial, now, submit)

    # 再起動直後の Slack 再配送より先に予定のデータベースを開く。失敗時も通常の会話は受け付ける。
    try:
        initial = initialize(client, datetime.now())
    except Exception as error:
        log.error("could not initialize schedule (%s)", type(error).__name__)
        initial = None
    polling.start("schedule", 30, check)
