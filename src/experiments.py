"""実験の確認カード、開始と終了の監視、Slack への結果配信をスレッド単位で管理する。"""

import logging
import shlex
import threading
import time
from datetime import datetime
from decimal import Decimal
from statistics import median
from zoneinfo import ZoneInfo

from . import config, controls, experiment_command, experiment_records, experiment_report, experiment_run
from . import experiment_runner, figures, memory, sessions, slack_delivery, slack_reader, threadstate
from .experiment_report import can_publish, context, research_context
from .experiment_run import current_profile as _profile, output_folder as _folder
from .slack_blocks import actions, context_line, plain, posted_ts

__all__ = (
    "preview", "withdraw_preview", "respond", "capture_report_settings", "poll",
    "context", "research_context", "can_publish", "publish_figure",
)

log = logging.getLogger(__name__)
_lock = threading.RLock()
_CHOICES = (("start", "開始"), ("dismiss", "取り消す"))


def capture_report_settings(thread):
    """終了記録ができた後は、監視処理より先にモデル変更が来ても終了時の選択を保つ。"""
    run = thread.get("experiment")
    if (run and run["phase"] in ("starting", "running") and "report_settings" not in run
            and (_folder(run) / "returncode").is_file()):
        run["report_settings"] = {name: thread.get(name) or run[name] for name in ("model", "effort")}


def _close_message(client, channel, ts, text):
    try:
        client.chat_update(channel=channel, ts=ts, text=text, blocks=[plain(text)])
    except Exception as exc:
        log.warning("could not close experiment message (%s)", type(exc).__name__)


def _close_parent(client, run):
    """開始の再確認をやめた場合に、先に作った親投稿だけを閉じる。"""
    if parent := run.get("parent_ts"):
        key = sessions.thread_key(run["channel"], parent)
        if (record := threadstate.get(key).get("experiment")) and record["phase"] != "not_started":
            return
        threadstate.set_watch(key, str(time.time()), enabled=False)
        _close_message(client, run["channel"], parent, f"▶︎{run['title']}（未開始）")


def _preview(run, action, notice):
    """再試行時にも、何をどの機器で確かめる提案かを残す。"""
    label = "次の実験案" if action == "followup" else "実験案"
    device = "CPUのみ" if run["gpu_index"] < 0 else f"共有GPU {run['gpu_index']}"
    # Slack で改行が畳まれても、見出し、実験名、判断基準を別々の行で読めるようにする。
    lines = [run["title"]]
    question = run.get("question")
    if question:
        if not action or slack_reader.contains_private_text(question):
            question = "開始前に、共有できる形で判断基準を確認してください。"
        lines.append(question)
    if notice:
        lines.append(notice)
    blocks = [dict(plain(label), type="header"), *map(plain, lines), context_line(device)]
    return "\n".join([label, *lines, device]), blocks


def withdraw_preview(client, key, owner, *, keep_ts=True):
    """変更を受けた時点で前の開始権を破棄し、差し替え時に閉じる投稿だけ覚えておく。"""
    with _lock:
        cards = controls._cards(key, "experiment")
        old = cards.pop(owner, None)
        if not old:
            return None
        if keep_ts and "result" not in old:
            cards[owner] = {"ts": old["ts"]}
        threadstate.update(key, experiment_cards=cards)
        if "result" in old:
            _close_message(client, key.split(":", 1)[0], old["ts"], old["result"])
            return None
        if "values" in old:
            _close_parent(client, old["values"])
        return old["ts"]


def preview(client, key, owner, model, effort, target, args, *, before_card=None):
    with _lock:
        # 新しい開始ボタンは、以前の投稿を更新せず今回の回答の直後に出す。
        previous_ts = withdraw_preview(client, key, owner, keep_ts=False)
        channel = key.split(":", 1)[0]
        try:
            previous = threadstate.get(key).get("experiment")
            if previous and previous["phase"] in ("starting", "running", "recording", "retry", "reporting", "sending"):
                raise ValueError("このスレッドの実験が進行中です。別の実験は新しいスレッドから依頼してください。")
            run, notice = experiment_run.prepare_preview(client, key, owner, model, effort, target, args)
            run["at"] = time.time()
            action = "followup" if previous else "start"
            text, blocks = _preview(run, action, notice)
            controls.show_card(slack_delivery.without_retries(client), key, owner, "experiment",
                               title=text, body=text, choices=_CHOICES, values=run, action=action,
                               before_card=before_card, body_blocks=blocks)
        except Exception:
            if previous_ts:
                _close_message(client, channel, previous_ts, "前の実験案を取り下げました。")
            raise
        if previous_ts:
            _close_message(client, channel, previous_ts, "差し替え済み\n最新の実験案はスレッドの末尾にあります。")
        return text


def _finish_estimate(run):
    """同じ条件で成功した直近3回の中央値を優先し、実績がなければ提案時の見積もりを使う。"""
    fields = ("owner", "channel", "scope", "digest", "gpu_index", "uuid")
    commands = {run["command"], shlex.join(experiment_command.recorded_argv(shlex.split(run["command"])))}
    durations = []
    for past in threadstate.experiments(run["channel"]).values():
        if past.get("code") != 0 or past.get("command") not in commands:
            continue
        if any(past.get(field) != run[field] for field in fields):
            continue
        start, end = past.get("started"), past.get("ended")
        if (isinstance(start, (int, float)) and isinstance(end, (int, float))
                and start < end <= run["started"]):
            durations.append((end, end - start))
    seconds = median(d for _, d in sorted(durations)[-3:]) if durations else run.get("estimated_seconds")
    if not seconds:
        return ""
    if seconds < 60:
        return "1分以内"
    zone = ZoneInfo(config.SCHEDULE_TIMEZONE)
    started = datetime.fromtimestamp(run["started"], zone)
    finish = datetime.fromtimestamp(run["started"] + seconds, zone)
    return finish.strftime("%H:%Mごろ" if started.date() == finish.date() else "%m/%d %H:%Mごろ")


def _linked_card(text):
    return text, {"type": "section", "text": {"type": "mrkdwn", "text": text, "verbatim": True}}


def _started_card(run):
    """見積もりが取れなくても、起動済みの実験へのリンクは残す。"""
    try:
        estimate = _finish_estimate(run)
    except Exception:
        log.warning("could not estimate experiment duration", exc_info=True)
        estimate = ""
    timing = f"終了見込み　{estimate}" if estimate else ""
    if link := run.get("permalink"):
        title = run["title"].replace("&", "&amp;")
        text = f"<{link}|▶︎{title}>"
        if timing:
            text += "\n" + timing
        return _linked_card(text)
    text = run["title"] + "\n" + (timing or "開始しました。")
    return text, plain(text)


def respond(client, key, owner, message_ts, action):
    channel = key.split(":", 1)[0]
    if owner not in config.ALLOWED_USER_IDS or action["action_id"] not in ("experiment_start", "experiment_dismiss"):
        return
    with _lock:
        card = controls.matching_card(key, owner, "experiment", message_ts, action.get("value"), consume=False)
        if not card:
            log.info("experiment button ignored: no matching proposal")
            return
        if "result" in card:
            # 取り消し後に表示だけ失敗した場合、古い「開始」が届いても結果だけを再表示する。
            controls.finish_card(client, key, owner, "experiment", card, card["result"])
            return
        run = card["values"]
        if run["owner"] != owner or run["channel"] != channel or run.get("source_thread", key) != key:
            return
        # クリックの遅延や再配信で、通信や GPU の空きが回復した直後に自動起動しない。
        if card.get("busy_at") and Decimal(action.get("action_ts") or 0) <= Decimal(card["busy_at"]):
            return
        if action["action_id"] == "experiment_dismiss":
            try:
                controls.finish_card(client, key, owner, "experiment", card, run["title"] + "\n取り消しました。")
            finally:
                _close_parent(client, run)
            log.info("experiment proposal dismissed")
            return
        if not controls.matching_card(key, owner, "experiment", card["ts"], card["token"]):
            return
        run.setdefault("source_thread", key)
        try:
            run_key, run = experiment_run.start(client, card)
        except experiment_run.RetryStart as exc:
            # 未開始が確実なときだけ同じカードを戻す。提案時刻と承認内容は変えない。
            card["busy_at"] = action.get("action_ts")
            with threadstate.edit(key) as state:
                state["experiment_cards"][owner] = card
            text, blocks = _preview(run, card.get("action"), str(exc))
            client.chat_update(channel=channel, ts=card["ts"], text=text,
                               blocks=[*blocks, actions("experiment", card["token"], _CHOICES)])
            return
        except ValueError as exc:
            notice = f"開始していません。{exc}"
        except Exception:
            log.exception("experiment start unconfirmed")
            notice = "開始を確認できませんでした。実行記録を確認してください。"
        else:
            # 起動済み。以後はこの投稿の表示だけ再試行する。
            _update_card(client, run_key, run, just_started=True)
            return
        _close_parent(client, run)
        text = run["title"] + "\n" + notice
        client.chat_update(channel=channel, ts=card["ts"], text=text, blocks=[plain(text)])


def _send_figure(client, key, run, content, *, paper=None):
    channel, thread = key.split(":", 1)
    if len(content) > config.MAX_ATTACHMENT_BYTES:
        raise ValueError("図が添付サイズの上限を超えました。")
    title = run["title"]
    if paper:
        title += f"（幅 {paper['width_mm']} mm、文字 {paper['font_pt']} pt）"
    response = client.files_upload_v2(channel=channel, thread_ts=thread, file=content,
                                      filename="figure.pdf" if paper else "figure.png", title=title)
    if not response.get("ok") or not response.get("files"):
        raise ValueError("図の添付を確認できませんでした。")


def publish_figure(client, key, owner, target, args):
    """同じ実験の測定値を照合し、指定寸法の PDF を出力する。"""
    run = threadstate.get(key).get("experiment")
    if not can_publish(run, owner, key.split(":", 1)[0], target):
        raise ValueError("このスレッドの図と依頼者を確認できません。")
    profile = _profile(client, run)
    points = experiment_records.figure_data(profile.work_dir, key, run, _folder(run))
    plot = run["figure"]
    paper = {"width_mm": plot.get("width_mm", 85), "font_pt": plot.get("font_pt", 8)} | args
    try:
        pdf, _ = figures.draw(figures.series(points), plot, paper)
        _profile(client, run)
        _send_figure(client, key, run, pdf, paper=paper)
    except Exception as exc:
        log.exception("paper figure delivery unconfirmed")
        raise ValueError("論文用の図を確認できませんでした。測定値と掲載サイズを確認してください。") from exc


def _retry(key, run, exc=None):
    slack_delivery.defer(run, exc)
    run["phase"] = "retry"
    threadstate.update(key, experiment=run)


def _deliver_figure(client, key, run, profile):
    report = run["report"]
    image = report["image"]
    failure = "\n図の添付を確認できませんでした。"
    try:
        png = figures.reviewed_png(_folder(run), image)
        if "name" not in image:
            points = experiment_records.figure_data(profile.work_dir, key, run, _folder(run))
            groups = figures.series(points)
            if figures.source_digest(groups, image["code"]) != image["source"]:
                raise ValueError("作図時の測定値と一致しません。")
    except Exception as exc:
        if isinstance(exc, experiment_records.NotebookBusy) and report.get("figure_retries", 0) < 2:
            # まだ添付を始めていない。確認済みの画像を保ち、次回は照合からやり直す。
            report["figure_retries"] = report.get("figure_retries", 0) + 1
            raise
        log.error("experiment figure preparation failed (%s)", type(exc).__name__)
        del report["image"]
        report["text"] += failure
        threadstate.update(key, experiment=run)
        return
    # 図の確認中の権限変更も検知する。照会の一時障害なら画像を残したまま再試行する。
    _profile(client, run)
    del report["image"]
    text = report["text"]
    report["text"] += failure
    # 添付開始後に中断したら、図を二重に送らず本文から再開する。
    threadstate.update(key, experiment=run)
    try:
        _send_figure(client, key, run, png)
    except Exception as exc:
        if slack_delivery.not_sent(exc):
            report.update(image=image, text=text)
            raise
        log.error("experiment figure delivery unconfirmed (%s)", type(exc).__name__)
    else:
        report["text"] = text
        run["artifact" if "name" in image else "figure"] = image
    threadstate.update(key, experiment=run)


def _result_card(client, run, can_retry):
    channel = run["channel"]
    try:
        report_link = slack_reader.permalink(client, channel, run["result_card"]["ts"])
    except Exception as exc:
        if not run.get("permalink") and can_retry and slack_delivery.temporary(exc):
            raise
        report_link = None
    if link := report_link or run.get("permalink"):
        title = run["title"].replace("&", "&amp;")
        return _linked_card(f"▶︎{title}\n<{link}|結果を見る>")
    text = f"▶︎{run['title']}\n終了報告は実験スレッドにあります。"
    return text, plain(text)


def _update_card(client, key, run, *, just_started=False):
    """開始から終了まで同じ投稿を更新する。削除された場合は作り直さない。"""
    finished = run["phase"] == "sent"
    field = "result_card" if finished else "start_card"
    pending = run[field]
    channel, thread = key.split(":", 1)
    can_retry = pending.get("retries", 0) < 3
    try:
        if (channel != run["channel"] or not run["source_thread"].startswith(channel + ":")
                or run["card"] in (thread, pending.get("ts"))):
            raise ValueError("開始カードの更新先を確認できません。")
        if not just_started:
            _profile(client, run)
        text, block = _result_card(client, run, can_retry) if finished else _started_card(run)
        updated = client.chat_update(channel=channel, ts=run["card"], text=text, blocks=[block])
        posted_ts(updated, channel, expected=run["card"])
    except Exception as exc:
        if slack_delivery.temporary(exc) and can_retry:
            slack_delivery.defer(pending, exc)
        else:
            log.warning("experiment %s unconfirmed (%s)", field, type(exc).__name__)
            del run[field]
    else:
        del run[field]
    # 更新中に記録された終了時のモデル選択を上書きしない。
    with threadstate.edit(key) as thread_state:
        current = thread_state["experiment"]
        if field in run:
            current[field] = pending
        else:
            current.pop(field, None)


def _deliver(client, key, run, post_reply):
    """保存した報告だけを配信する。結果が不明な投稿は Slack で受領を確認する。"""
    channel, thread = key.split(":", 1)
    report = run["report"]
    client = slack_delivery.without_retries(client)

    def save():
        threadstate.update(key, experiment=run)

    def check_memory():
        nonlocal report
        if report.get("memory"):
            try:
                memory.check(client, run["owner"], channel, run["scope"], report["memory"])
            except (PermissionError, ValueError):
                # 設定変更後は残りの文章や図、次の提案を取り下げる。測定を繰り返さない。
                report = run["report"] = dict(text="メモリーの設定が変わったため、古い分析の送信を止めました。"
                                                   "実験の終了記録は実験ノートで確認できます。")
                save()
    try:
        if channel != run["channel"]:
            raise ValueError("実験の投稿先が変わりました。")
        if "image" in report:
            check_memory()
            if "image" in report:
                _deliver_figure(client, key, run, _profile(client, run))
        while True:
            _profile(client, run)
            check_memory()
            if slack_delivery.send_chunk(client, channel, thread, report, post_reply, save):
                break
    except Exception as exc:
        if isinstance(exc, experiment_records.NotebookBusy) or slack_delivery.temporary(exc):
            _retry(key, run, exc)
            return
        log.error("experiment report unconfirmed (%s)", type(exc).__name__)
        threadstate.update(key, experiment={**run, "phase": "unconfirmed"})
        return
    del run["report"]
    run["phase"] = "sent"
    if run.get("card"):
        run["result_card"] = {"ts": report["first_ts"]}
    if report.get("followup"):
        run["followup"] = report["followup"]
        if report.get("memory"):
            run["followup_memory"] = report["memory"]
    threadstate.update(key, experiment=run)
    _after_report(client, key, run, post_reply)


def _after_report(client, key, run, post_reply):
    if "result_card" in run and "retry_at" not in run["result_card"]:
        _update_card(client, key, run)
    if followup := run.pop("followup", None):
        # カード更新中の中断では提案を復旧する。送信を始めた後は再送しない。
        refs = run.pop("followup_memory", None)
        threadstate.update(key, experiment=run)
        channel, thread = key.split(":", 1)
        if channel != run["channel"]:
            return
        if refs:
            try:
                memory.check(client, run["owner"], channel, run["scope"], refs)
            except Exception as exc:
                log.warning("experiment followup unavailable (%s)", type(exc).__name__)
                return
        choice = run.get("report_settings", run)
        item = {"name": "propose_experiment", "arguments": followup}
        _, notice = controls.offer_card(client, key, run["owner"], choice["model"], choice["effort"],
                                        run["scope"], item, {})
        if notice:
            try:
                if not _profile(client, run).experiments:
                    return
            except Exception as exc:
                log.warning("experiment followup unavailable (%s)", type(exc).__name__)
                return
            post_reply(client, channel, thread, notice)


def _finish(client, key, run, run_turn, post_reply):
    """記録、分析、配信の区切りごとに進捗を保存し、再起動後も完了した作業を繰り返さない。"""
    try:
        try:
            profile = _profile(client, run)
        except Exception as exc:
            if not slack_delivery.temporary(exc):
                raise
            _retry(key, run, exc)
            return
        tail, points = experiment_run.record_result(key, run, profile)
        run["phase"] = "reporting"
        threadstate.update(key, experiment=run)
        report = experiment_report.prepare(client, key, run, profile, tail, points, run_turn)
        run.update(phase="sending", report=report)
        threadstate.update(key, experiment=run)
    except experiment_records.NotebookBusy:
        _retry(key, run)
        return
    except Exception:
        log.exception("experiment report unconfirmed")
        threadstate.update(key, experiment={**run, "phase": "unconfirmed"})
        return
    _deliver(client, key, run, post_reply)


def _retry_started_card(client, key, run_id):
    # 待機中に実験が終わった場合は、終了報告へのリンクを優先する。
    with _lock:
        run = threadstate.get(key).get("experiment")
        if (run and run["id"] == run_id and "start_card" in run
                and experiment_runner.inspect_run(_folder(run))[0] == "running"):
            _update_card(client, key, run)


def _poll_one(client, key, run, run_turn, post_reply, submit, recover):
    if run["phase"] == "not_started" and "cancel_pending" in run:
        pending = run["cancel_pending"]
        due = pending.get("retry_at")
        if (recover and due is None) or (due is not None and time.time() >= due):
            pending.pop("retry_at", None)
            threadstate.update(key, experiment=run)
            submit(experiment_run.cancel_start, client, key, run)
        return
    if run["phase"] == "sent":
        # 更新中の重複を避ける。再起動後は同じカードだけを再度更新できる。
        pending = run.get("result_card", {})
        due = pending.get("retry_at")
        if due is not None and time.time() >= due:
            del pending["retry_at"]
            threadstate.update(key, experiment=run)
        elif not (recover and (run.get("followup") or pending and due is None)):
            return
        submit(_after_report, slack_delivery.without_retries(client), key, run, post_reply)
        return
    retry = run["phase"] == "retry" and time.time() >= run["retry_at"]
    if run.get("report") and (retry or (recover and run["phase"] == "sending")):
        run["phase"] = "sending"
        threadstate.update(key, experiment=run)
        submit(_deliver, client, key, run, post_reply)
        return
    if recover and run["phase"] in ("recording", "reporting", "sending"):
        # 添付を含む送信開始後は再送しない。送信前の分析に限り1回だけ再開する。
        if run["phase"] == "sending" or run.get("resumed_from") or run.get("code") is None:
            threadstate.update(key, experiment={**run, "phase": "unconfirmed"})
            return
        run["resumed_from"] = run["phase"]
    if (recover and run["phase"] in ("recording", "reporting")) or retry:
        run["phase"] = "recording"
        threadstate.update(key, experiment=run)
        submit(_finish, client, key, run, run_turn, post_reply)
        return
    if run["phase"] not in ("starting", "running"):
        return
    state, code = experiment_runner.inspect_run(_folder(run))
    if (recover and state == "running" and key.split(":", 1)[0] == run["channel"]
            and not sessions.is_registered(key)):
        _profile(client, run)
        experiment_run.register_started(key)
    if state == "running":
        if "start_card" in run:
            due = run["start_card"].get("retry_at")
            if (recover and due is None) or (due is not None and time.time() >= due):
                with threadstate.edit(key) as thread:
                    thread["experiment"]["start_card"].pop("retry_at", None)
                submit(_retry_started_card, slack_delivery.without_retries(client), key, run["id"])
    else:
        ended = (_folder(run) / "returncode").stat().st_mtime if code is not None else time.time()
        with threadstate.edit(key) as thread:
            capture_report_settings(thread)
            run = thread["experiment"]
            run.pop("start_card", None)
            run.update(phase="recording", code=code, ended=ended)
        submit(_finish, client, key, run, run_turn, post_reply)


def _expire_card(client, run, ts):
    _close_parent(client, run)
    _close_message(client, run["channel"], ts, f"{run['title']}\n期限切れ")


def poll(client, run_turn, post_reply, submit, *, recover=False):
    """監視中のモデル呼び出しはゼロ。再起動時は実行記録を確認し、成否不明な配信を繰り返さない。"""
    if not _lock.acquire(blocking=recover):
        return
    try:
        now = time.time()
        for key, state in threadstate.experiment_threads().items():
            try:
                if run := state.get("experiment"):
                    _poll_one(client, key, run, run_turn, post_reply, submit, recover)
                for owner, card in state.get("experiment_cards", {}).items():
                    if "result" in card:
                        continue
                    pending = card.get("values", {})
                    if (pending and now - pending["at"] > controls.CARD_TTL
                            and pending["channel"] == key.split(":", 1)[0] and pending["owner"] == owner
                            and controls.matching_card(key, owner, "experiment", card["ts"], card["token"])):
                        submit(_expire_card, client, pending, card["ts"])
            except Exception:
                # 1件の記録不備で復旧全体を繰り返すと、登録済みの報告も二重に処理される。
                log.exception("experiment poll failed for %s", key)
    finally:
        _lock.release()
