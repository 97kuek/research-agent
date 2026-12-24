"""依頼者が指定した時刻に、実行中の実験の進捗だけを一度確認する。"""

import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ...application.ports import ModelResult
from ...domain.experiments import Status
from ..cli import runner
from ..settings import prompts
from ..settings.models import catalog
from ..slack import replies
from ..storage import experiments
from ..storage.experiment_state import inspect_experiment, progress_log

log = logging.getLogger(__name__)
GRACE = 15 * 60
JST = ZoneInfo("Asia/Tokyo")


def _profile(client, key, record):
    profile = replies.report_profile(client, key, record["channel"], record["thread_ts"], record["user"], hold=False)
    if not profile.is_research:
        raise PermissionError
    return profile


def change(client, request, action: str) -> ModelResult:
    if not request.profile.is_research or not request.profile.outbox or request.report or not request.user or request.resumed or request.approval:
        return ModelResult("実験を開始した本人から元のスレッドで依頼してください。", failed=True)
    booking = action not in ("status", "cancel")
    if booking and not (re.fullmatch(r"[0-9]{1,4}", action) and 1 <= int(action) <= 1440):
        return ModelResult("何分後に確認しますか？ 1分後から24時間後まで指定できます。", failed=True)
    try:
        # 起動と同時の依頼でも、通常のターン末尾と同じ監視登録を使う。
        folder = request.profile.outbox / experiments.DIRECTORY / request.channel / request.ts
        if booking and (folder / "started.json").exists():
            experiments.watch(channel=request.channel, thread_ts=request.thread_ts, ts=request.ts, user=request.user, folder=folder)
        matches = [(key, r) for key, r in experiments.pending().items() if key.rpartition(":")[0] == request.key
                   and r.get("user") == request.user and inspect_experiment(r)["status"] == Status.RUNNING]
        if not booking:
            matches = [(key, r) for key, r in matches if r.get("progress_check")]
            if not matches:
                return ModelResult("途中報告の予約はありません。")
        if len(matches) != 1:
            return ModelResult("どの実験を確認すればよいか分かりません。実験を始めたスレッドで依頼してください。予約は変更していません。", failed=True)
        key, record = matches[0]
        if _profile(client, key, record).work_dir.resolve() != request.profile.work_dir.resolve():
            raise PermissionError
        now = time.time()
        if action == "status":
            check = record["progress_check"]
            if now >= check["at"] + GRACE:
                return ModelResult("途中報告の予約はありません。")
            if check.get("claimed"):
                return ModelResult("予約した途中報告はすでに始まっています。報告は今回の1回だけです。")
            return ModelResult(f"途中報告は {datetime.fromtimestamp(check['at'], JST):%m/%d %H:%M %Z} に1回です。")
        check = None
        if booking:
            check = {"at": now + int(action) * 60, "model": request.model, "backend": request.target.backend, "id": request.target.id}
        if not experiments.change_progress_check(key, record, check):
            return ModelResult("実験の状態が変わったため予約は変更していません。", failed=True)
        if check is None:
            return ModelResult("途中報告を取り消しました。実験は続けて、終了時に結果をお知らせします。")
        return ModelResult(f"{datetime.fromtimestamp(check['at'], JST):%m/%d %H:%M %Z} にまだ実行中なら、進捗と終了見込みをここに一度だけ報告します。")
    except Exception as error:
        log.warning("progress request failed (%s)", type(error).__name__)
        return ModelResult("作業場と実験の確認ができず、途中報告を設定できませんでした。", failed=True)


def due(client, key, record):
    check = record["progress_check"]
    now = time.time()
    if now < check["at"]:
        return
    if now >= check["at"] + GRACE:
        experiments.change_progress_check(key, record, None)
        return
    if check.get("claimed"):
        return
    claimed = {**check, "claimed": True}
    if experiments.change_progress_check(key, record, claimed):
        # 終了監視をモデルの応答待ちで塞がない。
        threading.Thread(target=_send, args=(client, key, {**record, "progress_check": claimed}), daemon=True, name="experiment-progress").start()


def _send(client, key, record):
    check = record["progress_check"]
    try:
        _profile(client, key, record)
        folder = Path(record["folder"])
        if (experiments.pending().get(key) != record or inspect_experiment(record)["status"] != Status.RUNNING
                or (folder / "stopped.json").exists() or time.time() >= check["at"] + GRACE):
            return
        tail, updated = progress_log(folder)
        now = time.time()
        elapsed = max(0, int((now - record["started"]) / 60))
        text = f"実行開始から{elapsed}分です。ログから終了見込みを確認できませんでした。"
        if tail:
            try:
                target = catalog.resolve(check["model"])
                if (target.backend, target.id) == (check["backend"], check["id"]):
                    data = {"現在": datetime.fromtimestamp(now, JST).isoformat(timespec="minutes"), "経過分": elapsed,
                            "ログ更新からの分数": max(0, int((now - updated) / 60)), "ログ末尾": tail}
                    summary = runner.interpret(target, "実験の進捗と終了見込み", data, prompts.experiments["progress"], role="scheduled")
                    text = re.sub(r"<[@!#][^>]*>", "", summary).strip() or text
            except Exception as error:
                log.warning("progress estimate unavailable (%s)", type(error).__name__)
        _profile(client, key, record)
        if time.time() < check["at"] + GRACE and experiments.change_progress_check(key, record, None):
            replies.reply(client, record["channel"], record["thread_ts"], text)
    except Exception as error:
        log.warning("progress check unconfirmed (%s)", type(error).__name__)
