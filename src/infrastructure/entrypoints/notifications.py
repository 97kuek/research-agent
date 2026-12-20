"""実験の監視に台帳、Slack の通知先、報告ターンを渡す。"""

from functools import partial
from pathlib import Path

from ...application import polling
from ...application.experiments import Notifications
from ..settings import prompts
from ..slack import replies
from ..storage import experiments, threadstate

POLL_SEC = 10
notifications = Notifications()


def confirm_report(key: str) -> None:
    notifications.confirm(experiments, key)


def notify_ready(client, on_finish):
    def report(record, name, code):
        if code is None:
            return on_finish(client, record, prompts.experiments["interrupted"].format(name=name, key=record["key"]))
        return on_finish(client, record, prompts.REPORT_PROMPT.format(name=name, code=code, key=record["key"]))

    notifications.notify_ready(experiments, partial(replies.permalink, client), report, partial(_redeliver, client),
                               defer=threadstate.watch_active_turns())


def _redeliver(client, record):
    report = record["report"]
    channel, thread_ts = record["channel"], record["thread_ts"]
    key = record["key"]
    replies.reply(client, channel, thread_ts, report["text"], footer=report["footer"], blocks=report.get("blocks", ()), report_key=key)
    folder = Path(record["folder"])
    if len(folder.parents) >= 4 and folder.parents[1].name == experiments.DIRECTORY and folder.parents[2].name == thread_ts and folder.parents[3].name == "outbox":
        replies.upload_outbox(client, channel, thread_ts, folder.parents[2], report_key=key)


def start(client, on_finish) -> None:
    """assistant の起動時に、保存されている実験の監視を再開する。"""
    polling.start("experiment-notifications", POLL_SEC, partial(notify_ready, client, on_finish))
