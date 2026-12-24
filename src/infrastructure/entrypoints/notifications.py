"""実験の監視に実験記録、Slack の通知先、報告ターンを渡す。"""

from functools import partial

from ...application import polling
from ...application.experiments import Notifications
from ..settings import prompts
from ..slack import replies
from ..storage import experiments, threadstate
from . import progress

POLL_SEC = 10
notifications = Notifications()


def confirm_report(key: str) -> None:
    notifications.confirm(experiments, key)


def notify_ready(client, on_finish):
    def report(record, name, code):
        if code is None:
            return on_finish(client, record, prompts.experiments["interrupted"].format(name=name, key=record["key"]))
        return on_finish(client, record, prompts.REPORT_PROMPT.format(name=name, code=code, key=record["key"]))

    notifications.notify_ready(experiments, partial(replies.permalink, client), report, partial(replies.deliver_report, client),
                               defer=threadstate.watch_active_turns(), progress=partial(progress.due, client),
                               on_status=partial(replies.experiment_reaction, client))


def start(client, on_finish) -> None:
    """assistant の起動時に、保存されている実験の監視を再開する。"""
    polling.start("experiment-notifications", POLL_SEC, partial(notify_ready, client, on_finish))
