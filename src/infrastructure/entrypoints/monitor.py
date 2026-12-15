"""既存の定期確認で運用状態を更新し、障害の発生時と解消時だけ知らせる。"""

import json
import logging
import time

from ...application import polling
from ...application.health import assess
from ..cli import health, runner
from ..settings.config import RUNTIME_DIR
from ..slack import replies
from ..storage import experiments, profiles, traces
from ..storage.files import write_atomic
from ..storage.jobs import Jobs
from . import operations

log = logging.getLogger(__name__)


def _notify(client, path, state: dict, reconnected: bool) -> None:
    issues = state["issues"]
    threads = state["threads"]
    if not issues and not threads and not reconnected:
        return
    channels = operations.destinations(client)
    analysis = {}
    reporter_down = any(key.startswith("Claude Code") for key in issues)
    for channel in channels:
        opened = threads.setdefault(channel, {})
        try:
            for key in sorted(set(opened) ^ set(issues)):
                if key in issues and key not in analysis:
                    fact = issues[key]
                    if reporter_down:
                        analysis[key] = fact
                    else:
                        analysis[key] = runner.write_operations("incident", {"観測": fact}, fact)
                if not operations.can_deliver(client, channel):
                    break
                if key in issues:
                    text = f"**要確認　{key}**\n{analysis[key]}"
                    opened[key] = replies.post(client, channel, None, text)[0]
                else:
                    replies.post(client, channel, opened[key], f"{key} の警告条件が解消しました。")
                    del opened[key]
                write_atomic(path, json.dumps(state))
            if reconnected and operations.can_deliver(client, channel):
                replies.post(client, channel, None, "Slack との接続エラーが続いたため、アシスタントを自動で起動し直しました。再接続を確認しました。")
        except Exception as error:
            log.warning("operations notification failed (%s)", type(error).__name__)
    state["threads"] = {key: value for key, value in threads.items() if value and key in channels}
    write_atomic(path, json.dumps(state))


def check(client, store: Jobs, socket) -> None:
    if not any(entry.get("operations") is True for _, entry in profiles.entries()):
        return
    path = store.path.with_name("operations.json")
    now = int(time.time())
    state: dict = json.loads(path.read_text()) if path.exists() else {"since": now, "threads": {}}
    values, issues = health.sample()
    recent, failures = assess(traces.records(), experiments.load().values(), state["since"])
    values = values | recent
    issues = issues | failures
    jobs = store.unresolved(state["since"])
    if jobs:
        issues["定期実行"] = f"直近の結果が失敗の予定が{jobs.get('failed', 0)}件、結果不明が{jobs.get('unknown', 0)}件です。予定一覧で前回の結果を確認してください。"
    state.update(checked=now, values=values, issues=issues)
    write_atomic(path, json.dumps(state))
    marker = RUNTIME_DIR / "state" / "connection-lost"
    restored = marker.exists() and socket.is_connected()
    _notify(client, path, state, restored)
    if restored:
        marker.unlink(missing_ok=True)


def start(client, store: Jobs, socket) -> None:
    polling.start("operations", 300, lambda: check(client, store, socket))
