"""承認した条件を起動直前に照合し、実験の開始・取消・終了を実験ノートに残す。"""

import json
import logging
import shlex
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config, controls, experiment_command, experiment_records, experiment_runner, gpu
from . import profiles, sessions, slack_delivery, slack_reader, thread_store, threadstate, usage_report
from .slack_blocks import plain, posted_ts

log = logging.getLogger(__name__)
_GPU_WAIT = "GPU は使用中です。空いたら「開始」を押してください。"
_SLACK_WAIT = "Slack との通信に失敗しました。時間をおいてもう一度「開始」を押してください。"


class RetryStart(ValueError):
    """実験は未起動で、同じ承認内容を本人が再確認できる。"""


def output_folder(run):
    return threadstate.THREADS_FILE.parent / "experiments" / run["id"]


def current_profile(client, run, *, starting=False):
    if run["owner"] not in config.ALLOWED_USER_IDS:
        raise ValueError("依頼者の権限を確認できません。")
    profile = profiles.current(client, run["channel"])
    if profile is None:
        raise ValueError("研究チャンネルを確認できません。")
    if not profile.research or controls.scope(profile) != run["scope"]:
        raise ValueError("作業場または権限が変わりました。実験を改めて確認してください。")
    if starting and not profile.experiments:
        raise ValueError("このチャンネルでは新しい実験の開始が無効です。")
    return profile


def _title(value):
    name = " ".join(value.split()).lstrip("▶︎️ ").strip()
    if not name or len(name) > 50 or any(c in name for c in "<>") or slack_reader.contains_private_text(name):
        raise ValueError("実験名はメンションやリンクを含めず、50文字以内で簡潔に書いてください。")
    return name


def prepare_preview(client, key, owner, model, effort, target, args):
    channel = key.split(":", 1)[0]
    run = dict(**args, owner=owner, channel=channel, source_thread=key,
               model=model, effort=effort, scope=target)
    run["title"] = _title(run["title"])
    profile = current_profile(client, run, starting=True)
    notice = ""
    run["uuid"] = None
    if args["gpu_index"] >= 0:
        try:
            run["uuid"] = gpu.idle_gpu(args["gpu_index"]).uuid
        except gpu.Busy as exc:
            # 機器を特定できたときだけ、空き次第本人が開始できる案を残す。
            if not exc.uuid:
                raise
            run["uuid"] = exc.uuid
            notice = _GPU_WAIT
    try:
        argv, run["digest"] = experiment_command.prepare(profile, model, args["command"], args["gpu_index"])
    except ValueError as exc:
        log.warning("experiment preparation rejected (%s)", exc)
        raise ValueError("実行方法を確認できず、開始カードを作れませんでした。実験は始まっていません。"
                         "このスレッドで「実行方法を直して再提案して」と依頼できます。") from None
    run["execution"] = shlex.join(argv)
    return run, notice


def _start_profile(client, run):
    try:
        return current_profile(client, run, starting=True)
    except ValueError:
        raise
    except Exception as exc:
        if slack_delivery.temporary(exc):
            raise RetryStart(_SLACK_WAIT) from exc
        raise ValueError("実験の権限を確認できませんでした。") from exc


def _checked_command(client, proposal):
    """親投稿の前と起動の直前に、同じ提案の期限・権限・GPU・実行内容を確認する。"""
    if time.time() - proposal["at"] > controls.CARD_TTL:
        raise ValueError("確認から1時間を過ぎました。再度依頼してください。")
    profile = _start_profile(client, proposal)
    if proposal["uuid"]:
        try:
            current = gpu.idle_gpu(proposal["gpu_index"]).uuid
        except gpu.Busy as exc:
            if exc.uuid == proposal["uuid"]:
                raise RetryStart(_GPU_WAIT) from exc
            current = exc.uuid
        if current != proposal["uuid"]:
            raise ValueError("対象の GPU が変わりました。再度確認してください。")
    argv, digest = experiment_command.prepare(profile, proposal["model"], proposal["command"], proposal["gpu_index"])
    if digest != proposal["digest"]:
        raise ValueError("実行ファイルが変わりました。変更を確認してください。")
    if shlex.join(argv) != proposal.get("execution"):
        raise ValueError("Python または引数を再確認するため、実験を改めて依頼してください。")
    return argv


def _parent_thread(client, run):
    # 親投稿の直後に GPU が埋まった場合、次のクリックでも同じ実験スレッドを使う。
    reuse = "parent_ts" in run
    if not reuse:
        title = "▶︎" + run["title"]
        # 二重投稿を避ける。Slack が受理していないと分かる場合だけ同じカードで確認し直す。
        try:
            parent = slack_delivery.without_retries(client).chat_postMessage(
                channel=run["channel"], text=title, blocks=[plain(title)], mrkdwn=False)
        except Exception as exc:
            if slack_delivery.not_sent(exc):
                raise RetryStart(_SLACK_WAIT) from exc
            raise
        run["parent_ts"] = posted_ts(parent, run["channel"])
    key = sessions.thread_key(run["channel"], run["parent_ts"])
    # カードの作成後に承認されたモデル変更も反映する。実験コマンドや GPU は承認時のまま。
    with thread_store.connect(threadstate.THREADS_FILE, write=True) as db:
        thread = thread_store.read(db, key)
        if thread.get("experiment"):
            raise ValueError("このスレッドにはすでに実験があります。")
        if not reuse:
            source = thread_store.read(db, run["source_thread"])
            thread.update(model=source.get("model") or run["model"], effort=source.get("effort") or run["effort"])
            thread_store.put(db, key, thread)
    try:
        run["permalink"] = slack_reader.permalink(client, run["channel"], run["parent_ts"])
    except Exception as exc:
        if reuse:
            if slack_delivery.temporary(exc):
                raise RetryStart(_SLACK_WAIT) from exc
            raise ValueError("実験スレッドを確認できません。改めて依頼してください。") from None
        log.warning("could not get permalink for %s", key)
    return key


def start(client, card):
    """提案ごとに一つの親投稿と出力先を使い、起動後は再実行しない。"""
    proposal = card["values"]
    _checked_command(client, proposal)
    # 開始操作は直列に処理する。自分の仮記録を作る前に他の実験の予約だけを調べる。
    if proposal["uuid"] and any(
        other["uuid"] == proposal["uuid"] and other["phase"] in ("starting", "running")
        for other in threadstate.experiments().values()
    ):
        raise RetryStart(_GPU_WAIT)
    folder = output_folder({"id": card["token"]})
    if folder.exists():
        raise ValueError("実験の保存先に以前の記録があります。")
    key = _parent_thread(client, proposal)
    profile = _start_profile(client, proposal)
    # 再試行用のカードには親投稿と元の依頼を残し、実験ノートには実行コマンドを残す。
    run = proposal.copy()
    run.pop("parent_ts")
    run.update(id=card["token"], card=card["ts"], phase="starting", started=time.time(),
               command=run.pop("execution"), output_variables=list(experiment_runner.OUTPUT_DIRS))
    threadstate.update(key, experiment={**run, "start_card": {"announce": True}})
    try:
        experiment_records.record(profile.work_dir, key, run, folder)
    except Exception:
        log.exception("could not create experiment record")
        threadstate.update(key, experiment={**run, "phase": "not_started"})
        raise ValueError("実験ノートに記録できません。作業場を確認してください。") from None
    try:
        # ノートの保存待ちに共有範囲、GPU の空き、実行ファイルが変わる場合がある。
        argv = _checked_command(client, proposal)
        experiment_runner.launch(folder, profile.work_dir, argv, run["uuid"], config.CLI_ENV)
    except (ValueError, FileExistsError) as exc:
        # 取消の書き込み中に停止しても、起動や終了分析には戻さない。
        run.update(phase="not_started", cancel_pending={})
        threadstate.update(key, experiment=run)
        # 同じカードで再試行できるのは、起動前の仮記録を取り消せたときだけ。
        retry = isinstance(exc, RetryStart)
        if not cancel_start(client, key, run, profile=profile, retry=retry):
            raise ValueError("実験ノートの取り消しを確認できません。") from None
        if isinstance(exc, FileExistsError):
            raise ValueError("実験の保存先に以前の記録があります。") from None
        raise
    with threadstate.edit(key) as thread:
        run = thread["experiment"]
        run["phase"] = "running"
    register_started(key)
    return key, run


def recent_timings(channel, owner, target):
    """同じ研究で本人が実行した実績を、提案を作るモデルが必要なときだけ読む。"""
    now = time.time()
    recent = []
    for key, past in threadstate.experiments(channel).items():
        if (past.get("code") != 0 or past.get("owner") != owner or past.get("channel") != channel
                or past.get("scope") != target):
            continue
        start, end = past.get("started"), past.get("ended")
        if isinstance(start, (int, float)) and isinstance(end, (int, float)) and 0 < start < end <= now:
            recent.append((key.split(":", 1)[1], past))
    recent = sorted(recent, key=lambda entry: entry[1]["ended"], reverse=True)[:6]
    sent = {ts for ts, past in recent if past.get("phase") == "sent"}
    reports = usage_report.experiment_reports(threadstate.THREADS_FILE.parent, channel, sent)
    rows = []
    for ts, past in recent:
        row = dict(title=past["title"], gpu_index=past["gpu_index"], figure=bool(past.get("figure") or past.get("artifact")),
                   measurement_seconds=round(past["ended"] - past["started"], 3))
        if report := reports.get(ts):
            posted, model, effort = report
            if past["ended"] <= posted <= now:
                row.update(report_seconds=round(posted - past["started"], 3), model=model, effort=effort)
        rows.append(row)
    return json.dumps(rows, ensure_ascii=False)


def report_estimate(run):
    """提案時にモデルが書いた案内に、実際の開始時刻から求めた報告時刻を入れる。"""
    message = run.get("start_message")
    if not message:
        # 旧カードの estimated_seconds は測定だけの時間。
        return None
    if "report_seconds" not in run:
        return message
    started = run["started"]
    expected = started + run["report_seconds"]
    remaining = expected - time.time()
    if remaining <= 0:
        return None
    if remaining < 60:
        return message.replace("{eta}", "1分以内")
    zone = ZoneInfo(config.SCHEDULE_TIMEZONE)
    finish = datetime.fromtimestamp(expected + 30, zone)  # 表示は最寄りの分に丸める。
    same_day = datetime.fromtimestamp(started, zone).date() == finish.date()
    return message.replace("{eta}", finish.strftime("%H:%Mごろ" if same_day else "%m/%d %H:%Mごろ"))


def register_started(key):
    """返信設定の保存に失敗しても、起動した実験の記録と報告を続ける。"""
    try:
        sessions.register(key)
    except (OSError, ValueError, sqlite3.Error):
        log.warning("could not register experiment thread %s", key)


def cancel_start(client, key, run, *, profile=None, retry=False):
    """未起動の仮記録だけを閉じる。復旧時にはカードも開始権も復元しない。"""
    try:
        if profile is None:
            if key.split(":", 1)[0] != run["channel"] or output_folder(run).exists():
                raise ValueError("未起動の実験を確認できません。")
            profile = current_profile(client, run)
        experiment_records.cancel_start(profile.work_dir, key, run, output_folder(run), retry=retry)
    except Exception as exc:
        if isinstance(exc, experiment_records.NotebookBusy) or slack_delivery.temporary(exc):
            slack_delivery.defer(run["cancel_pending"], exc)
        else:
            log.warning("could not cancel provisional experiment (%s)", type(exc).__name__)
            del run["cancel_pending"]
        threadstate.update(key, experiment=run)
        return False
    with threadstate.edit(key) as thread:
        if retry:
            del thread["experiment"]
        else:
            del thread["experiment"]["cancel_pending"]
    return True


def record_result(key, run, profile):
    """確認済みの終了記録を保存する。分析の再開時は記録と照合できたログだけを使う。"""
    folder = output_folder(run)
    code = run["code"]
    if (key.split(":", 1)[0] != run["channel"]
            or code is not None and experiment_runner.inspect_run(folder) != ("finished", code)):
        raise ValueError("実験の終了記録を照合できません。")
    if code is not None:
        # 起動からスレッド登録までの間に停止した実験も、終了報告への返信を受け取る。
        register_started(key)
    resumed = run.get("resumed_from")
    points, tail = [], None
    if resumed != "reporting":
        try:
            tail = experiment_records.record(profile.work_dir, key, run, folder, code=code, finished=True, points=points)
        except experiment_records.NotebookBusy:
            raise
        except Exception:
            log.exception("could not update experiment record")
    if resumed and tail is None:
        # DB 確定直後に中断した場合も、確定済みの記録を上書きせず元ログから復元する。
        return experiment_records.verified_output(profile.work_dir, key, run, folder, report=True)
    return tail, points
