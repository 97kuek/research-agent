"""実験の監視に台帳、Slack の通知先、報告ターンを渡す。"""

import logging
import threading
import time
from functools import partial

from ..application.experiments import Notifications
from ..settings import prompts
from ..slack import replies
from ..storage import experiments

log = logging.getLogger(__name__)
POLL_SEC = 10
notifications = Notifications()


def notify_ready(client, on_finish):
    def report(record, name, code):
        on_finish(client, record, prompts.REPORT_PROMPT.format(name=name, code=code))

    notifications.notify_ready(experiments, partial(replies.permalink, client), report, partial(_post_plan_complete, client))


def _post_plan_complete(client, record):
    client.chat_postMessage(channel=record["channel"], thread_ts=record["thread_ts"],
                            text=f"<@{record['user']}> 段取りの手順がすべて終わりました。", mrkdwn=True)


def start(client, on_finish) -> None:
    """assistant の起動時に、保存されている実験の監視を再開する。"""
    def loop():
        while True:
            try:
                notify_ready(client, on_finish)
            except (OSError, ValueError):
                log.exception("could not read or save the experiment state")
            time.sleep(POLL_SEC)

    threading.Thread(target=loop, name="experiment-notifications", daemon=True).start()
