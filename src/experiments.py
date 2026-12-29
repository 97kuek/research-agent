"""Slack の1スレッドに実験を1件だけ結び付け、終了記録ができたときに一度報告する。"""

import hashlib
import json
import logging
import secrets
import shlex
import tempfile
import threading
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

from . import config, controls, experiment_command, experiment_records, experiment_runner, gpu
from . import figure_candidates, figures, profiles, request_tools, sessions, slack_reader, threadstate
from .prompts import experiment_result
from .slack_blocks import plain, posted_ts
from .usage import Usage

log = logging.getLogger(__name__)
_lock = threading.RLock()
CARD_TTL = 3600


def _folder(run):
    return threadstate.THREADS_FILE.parent / "experiments" / run["id"]


def capture_report_settings(thread):
    """終了記録ができた後は、監視処理より先にモデル変更が来ても終了時の選択を保つ。"""
    run = thread.get("experiment")
    if (run and run["phase"] in ("starting", "running") and "report_settings" not in run
            and (_folder(run) / "returncode").is_file()):
        run["report_settings"] = {name: thread.get(name) or run[name] for name in ("model", "effort")}


def _profile(client, run):
    if run["owner"] not in config.ALLOWED_USER_IDS:
        raise ValueError("依頼者の権限を確認できません。")
    profile = profiles.current(client, run["channel"])
    if profile is None:
        raise ValueError("研究チャンネルを確認できません。")
    if profile.name != "research" or not profile.guard or controls.scope(profile) != run["scope"]:
        raise ValueError("作業場または権限が変わりました。実験を改めて確認してください。")
    return profile


def _title(value):
    name = " ".join(value.split()).lstrip("▶︎️ ").strip()
    if not name or len(name) > 50 or any(c in name for c in "<>@"):
        raise ValueError("実験名はメンションやリンクを含めず、50文字以内で簡潔に書いてください。")
    return name


def preview(client, key, owner, model, effort, target, args):
    channel = key.split(":", 1)[0]
    run = dict(**args, owner=owner, channel=channel, source_thread=key,
               model=model, effort=effort, scope=target)
    run["title"] = _title(run["title"])
    profile = _profile(client, run)
    device = gpu.idle_gpu(args["gpu_index"]) if args["gpu_index"] >= 0 else None
    run["uuid"] = device.uuid if device else None
    argv, run["digest"] = experiment_command.prepare(profile, model, args["command"], args["gpu_index"])
    run["execution"] = shlex.join(argv)
    with _lock:
        previous = threadstate.get(key).get("experiment")
        if previous and previous["phase"] in ("starting", "running", "recording", "retry", "reporting", "sending"):
            raise ValueError("このスレッドの実験が進行中です。別の実験は新しいスレッドから依頼してください。")
        run["at"] = time.time()
        if device:
            run["gpu_preview"] = device.summary
        text = run["title"]
        choices = (("start", "開始"), ("dismiss", "取り消す"), ("details", "詳細"))
        controls.show_card(client, key, owner, "experiment", title=text, body=text, choices=choices, values=run)


def offer(client, key, owner, model, effort, target, args):
    """送信結果が不明な場合もカードを再送せず、確認できた問題だけを返す。"""
    try:
        preview(client, key, owner, model, effort, target, args)
    except ValueError as exc:
        return str(exc)
    except Exception as exc:
        log.warning("experiment card unconfirmed (%s)", type(exc).__name__)
        return "開始カードの送信を確認できませんでした。実験は開始していません。"
    return ""


def _show_details(client, run, thread):
    """確認時の条件は依頼者だけに表示し、開始と取り消しのボタンを残す。"""
    try:
        profile = _profile(client, run)
        device = run.get("gpu_preview", "CPU")
        text = "\n".join(filter(None, (
            run["title"], run.get("question"), f"提案時の状況　{device}",
            run["execution"], f"作業場　{profile.work_dir.name}　実行ファイル　{run['digest'][:10]}",
        )))
    except ValueError as exc:
        text = str(exc)
    client.chat_postEphemeral(channel=run["channel"], thread_ts=thread, user=run["owner"],
                              text=text, blocks=[plain(text)])


def _finish_estimate(run):
    """同じ条件で成功した直近3回の中央値を優先し、実績がなければ提案時の見積もりを使う。"""
    fields = ("owner", "channel", "scope", "command", "digest", "gpu_index", "uuid")
    durations = []
    for past in threadstate.experiments().values():
        if past.get("code") != 0 or any(past.get(field) != run[field] for field in fields):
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
        return text, {"type": "section", "text": {"type": "mrkdwn", "text": text, "verbatim": True}}
    text = run["title"] + "\n" + (timing or "開始しました。")
    return text, plain(text)


def respond(client, body):
    owner, channel = body["user"]["id"], body["channel"]["id"]
    message, action = body["message"], body["actions"][0]
    key = sessions.thread_key(channel, message.get("thread_ts", ""))
    if owner not in config.ALLOWED_USER_IDS:
        return
    details = action["action_id"] == "experiment_details"
    with _lock:
        card = controls.matching_card(key, owner, "experiment", message.get("ts"), action.get("value"),
                                      consume=not details)
        if not card:
            return
        run = card["values"]
        if run["owner"] != owner or run["channel"] != channel:
            return
        if details:
            _show_details(client, run, message["thread_ts"])
            return
        run.update(id=card["token"], card=card["ts"])
        notice = "実験の開始を取り消しました。"
        if action["action_id"] == "experiment_start":
            try:
                _start(client, run)
                notice = None
            except ValueError as exc:
                notice = f"開始していません。{exc}"
            except Exception:
                log.exception("experiment start unconfirmed")
                notice = "開始を確認できませんでした。実行記録を確認してください。"
    if notice is None:
        text, block = _started_card(run)
    else:
        text = run["title"] + "\n" + notice
        block = plain(text)
    client.chat_update(channel=channel, ts=run["card"], text=text, blocks=[block])


def _start(client, run):
    if time.time() - run["at"] > CARD_TTL:
        raise ValueError("確認から1時間を過ぎました。再度依頼してください。")

    def checked_args():
        profile = _profile(client, run)
        argv, digest = experiment_command.prepare(profile, run["model"], run["command"], run["gpu_index"])
        if digest != run["digest"]:
            raise ValueError("実行ファイルが変わりました。変更を確認してください。")
        if shlex.join(argv) != run.get("execution"):
            raise ValueError("Python または引数を再確認するため、実験を改めて依頼してください。")
        if run["uuid"] and gpu.idle_gpu(run["gpu_index"]).uuid != run["uuid"]:
            raise ValueError("対象の GPU が変わりました。再度確認してください。")
        return profile, argv

    if run["uuid"] and any(other["uuid"] == run["uuid"] and other["phase"] in ("starting", "running")
                           for other in threadstate.experiments().values()):
        raise ValueError("この GPU は別の実験が使用中です。")
    checked_args()
    # Slack では依頼者の投稿を編集できない。Bot が実験ごとに親投稿を作成する。
    title = "▶︎" + run["title"]
    parent = client.chat_postMessage(channel=run["channel"], text=title, blocks=[plain(title)], mrkdwn=False)
    key = sessions.thread_key(run["channel"], posted_ts(parent, run["channel"]))
    if threadstate.get(key).get("experiment"):
        raise ValueError("このスレッドにはすでに実験があります。")
    sessions.register(key)
    threadstate.update(key, model=run["model"], effort=run["effort"])
    try:
        run["permalink"] = client.chat_getPermalink(channel=run["channel"], message_ts=parent["ts"])["permalink"]
    except Exception:
        log.warning("could not get permalink for %s", key)
    try:
        profile, argv = checked_args()
    except ValueError as exc:
        client.chat_postMessage(channel=run["channel"], thread_ts=parent["ts"], text=f"開始していません。{exc}")
        raise
    # 以降の記録と会話には、本人が確認した実際の起動コマンドを残す。
    run.update(phase="starting", started=time.time(), command=run.pop("execution"))
    threadstate.update(key, experiment=run)
    try:
        experiment_records.record(profile.work_dir, key, run, _folder(run))
    except Exception:
        log.exception("could not create experiment record")
        threadstate.update(key, experiment={**run, "phase": "unconfirmed"})
        raise ValueError("実験ノートに記録できません。作業場を確認してください。") from None
    experiment_runner.launch(_folder(run), profile.work_dir, argv, run["uuid"], config.CLI_ENV)
    with threadstate.edit(key) as thread:
        thread["experiment"]["phase"] = "running"


def _analyze(client, key, run, profile, code, tail, run_turn, groups, candidates):
    """終了記録を資料として渡す。対話のセッションや承認、予定の変更権限は引き継がない。"""
    channel, thread = key.split(":", 1)
    choice = run.get("report_settings", run)
    ctx = {"experiments": True, "report": True}
    profile = controls.improved(profile, channel)
    if code == 0 and (groups or candidates):
        profile = replace(profile, prompt=profile.prompt + "\n\n" + figures.instructions())
    if groups:
        ctx["metrics"] = figures.summary(groups)
    if candidates:
        ctx["candidates"] = {mid: name for mid, (name, _) in candidates.items()}
        ctx["previews"] = {mid: figures.thumbnail(data) for mid, (_, data) in candidates.items()}
    prompt = experiment_result(run, code, tail, ctx)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        (root / "context.json").write_text(json.dumps(ctx))
        settings = json.loads(profile.settings)
        settings["autoMemoryEnabled"] = False
        settings["permissions"]["allow"] = []
        settings["permissions"]["deny"].extend(["Bash", "Edit", "Write", "WebFetch", "WebSearch", "Agent"])
        review = replace(profile, name="experiment-report", guard=False,
                         settings=json.dumps(settings), effort=choice["effort"], request_dir=root, git_sync=False)

        def read(name, args):
            if not controls.readable_experiment(run, channel, config.ALLOWED_USER_IDS, controls.scope(profile)):
                raise ValueError("この実験を参照できません。")
            if name == "read_thread":
                return slack_reader.read_thread(client, channel, config.ALLOWED_USER_IDS, thread,
                                                after=args.get("after"), requester=run["owner"])
            if name == "read_metrics":
                return experiment_records.read_metrics(profile.work_dir, key, run, _folder(run), **args)
            raise ValueError("この実験の会話か測定値を指定してください。")

        env = {"AGENT_THREAD": "experiment:" + run["id"], request_tools.READER_KEY: secrets.token_hex(32)}
        usage = Usage(key, choice["model"], review.effort, None, False, experiment=True)
        try:
            with request_tools.serve_reader(root, ctx, env[request_tools.READER_KEY], read):
                result, _, failed = run_turn(client, channel, thread, prompt, None, choice["model"], review, usage, env, 0)
        except Exception as exc:
            usage.failed(exc)
            log.error("experiment analysis failed reply_id=%s (%s)", usage.reply_id, type(exc).__name__)
            result, failed = "自動分析に失敗しました。", True
        footer = usage.finish(failed)
        try:
            requests = [] if failed else request_tools.read_requests(root, ctx)
        except (OSError, ValueError):
            log.warning("invalid experiment proposal reply_id=%s", usage.reply_id)
            requests = []
            result += "\n図や次の実験の提案を確認できませんでした。"
        return result, footer, usage.reply_id, {item["name"]: item["arguments"] for item in requests}


def _send_figure(client, key, run, content, *, paper=False):
    channel, thread = key.split(":", 1)
    if len(content) > config.MAX_ATTACHMENT_BYTES:
        raise ValueError("図が添付サイズの上限を超えました。")
    _profile(client, run)
    response = client.files_upload_v2(channel=channel, thread_ts=thread, file=content,
                                      filename="figure.pdf" if paper else "figure.png", title=run["title"])
    if not response.get("ok") or not response.get("files"):
        raise ValueError("図の添付を確認できませんでした。")


def can_publish(run, owner, channel, target):
    return bool(run and run.get("figure") and run["phase"] == "sent" and run.get("code") == 0
                and run["owner"] == owner and run["channel"] == channel and run["scope"] == target)


def context(key, run, owner, allowed, target, *, paper=False):
    """同じ実験の続きで参照できる実行記録と図を案内する。"""
    if not controls.readable_experiment(run, key.split(":", 1)[0], allowed, target):
        return ""
    status = f"終了コード {run['code']}" if run.get("code") is not None else "終了は未確認"
    text = (f"\n\n【実験ノート {key}】{run['title']}　{status}\n{run['command']}"
            "\n実行時刻、ログの場所、測定値は作業場の EXPERIMENTS.sqlite3 で確認できる。")
    if paper:
        plot = run["figure"]
        text += f"\n終了時の図（資料）　{plot['kind']}　指標名と単位 {json.dumps(plot['labels'], ensure_ascii=False)}"
    elif run.get("artifact") and run["owner"] == owner:
        text += f"\n実験が生成した図（資料）　{run['artifact']['name']}.png　出所は同じ実験の出力ログを参照。"
    return text


def publish_figure(client, key, owner, target, args):
    """同じ実験の測定値を照合し、指定寸法の PDF を出力する。"""
    run = threadstate.get(key).get("experiment")
    if not can_publish(run, owner, key.split(":", 1)[0], target):
        raise ValueError("このスレッドの図と依頼者を確認できません。")
    profile = _profile(client, run)
    points = experiment_records.figure_data(profile.work_dir, key, run, _folder(run))
    try:
        pdf, _ = figures.draw(figures.series(points), run["figure"], args)
        _send_figure(client, key, run, pdf, paper=True)
    except Exception as exc:
        log.exception("paper figure delivery unconfirmed")
        raise ValueError("論文用の図を確認できませんでした。測定値と掲載サイズを確認してください。") from exc
    return f"{args['venue']} 用の PDF を添付しました（幅 {args['width_mm']} mm、文字 {args['font_pt']} pt）。"


def _finish(client, key, run, code, run_turn, post_reply):
    channel, thread = key.split(":", 1)
    try:
        # 配信を始める前の照合だけを再試行する。実験ノートは同じ実験 ID で再開できる。
        try:
            profile = _profile(client, run)
        except ValueError:
            raise
        except Exception:
            retries = run.get("retries", 0)
            if retries >= 3:
                raise
            run.update(phase="retry", retries=retries + 1, retry_at=time.time() + 30 * 4**retries)
            threadstate.update(key, experiment=run)
            return
        resumed = run.get("resumed_from")
        if resumed and (channel != run["channel"] or experiment_runner.inspect_run(_folder(run)) != ("finished", code)):
            raise ValueError("実験の終了記録を照合できません。")
        points, tail = [], None
        if resumed != "reporting":
            try:
                tail = experiment_records.record(profile.work_dir, key, run, _folder(run), code=code,
                                                 finished=True, points=points)
            except Exception:
                log.exception("could not update experiment record")
        if resumed and tail is None:
            # DB 確定直後に中断した場合も、確定済みの記録を上書きせず元ログから復元する。
            tail, points = experiment_records.verified_output(profile.work_dir, key, run, _folder(run), report=True)
        run["phase"] = "reporting"
        threadstate.update(key, experiment=run)
        parts = []
        if code is None:
            parts.append("終了状態を確認できません。再実行は保留しました。")
        elif code != 0:
            parts.append("実験に失敗しました。")
        footer, reply_id, proposals = None, None, {}
        if code is not None and tail is not None:
            candidates = {}
            if code == 0:
                try:
                    files = figure_candidates.collect(_folder(run))
                    candidates = {f"f{i}": item for i, item in enumerate(files.items(), 1)}
                except Exception:
                    log.exception("could not read experiment figures")
            try:
                groups = figures.series(points)
                del points
                result, footer, reply_id, proposals = _analyze(client, key, run, profile, code, tail, run_turn,
                                                               groups, candidates)
                parts.append(result or "分析結果を取得できませんでした。")
            except Exception:
                log.exception("experiment analysis failed")
                parts.append("自動分析に失敗しました。")
        if tail is None:
            parts.append("実験ノートまたはログを確認できず、自動分析を保留しました。")
        run["phase"] = "sending"
        threadstate.update(key, experiment=run)
        try:
            if chosen := proposals.get("attach_figure"):
                name, png = candidates[chosen["id"]]
                _send_figure(client, key, run, png)
                run["artifact"] = {"name": name, "digest": hashlib.sha256(png).hexdigest()}
            elif plot := proposals.get("plot_metrics"):
                png, digest = figures.draw(groups, plot)
                _send_figure(client, key, run, png)
                labels = [[groups[mid]["name"], groups[mid]["unit"]] for mid in plot["metrics"]]
                run["figure"] = {**plot, "digest": digest, "labels": labels}
        except Exception:
            log.exception("experiment figure delivery unconfirmed")
            parts.append("図の添付を確認できませんでした。")
        _profile(client, run)
        post_reply(client, channel, thread, "\n".join(parts), footer=footer, reply_id=reply_id)
        run["phase"] = "sent"
        threadstate.update(key, experiment=run)
    except Exception:
        log.exception("experiment report unconfirmed")
        threadstate.update(key, experiment={**run, "phase": "unconfirmed"})
        return
    if followup := proposals.get("propose_experiment"):
        choice = run.get("report_settings", run)
        if notice := offer(client, key, run["owner"], choice["model"], choice["effort"], run["scope"], followup):
            post_reply(client, channel, thread, notice)


def poll(client, run_turn, post_reply, submit, *, recover=False):
    """監視中のモデル呼び出しはゼロ。再起動時は実行記録を確認し、成否不明な配信を繰り返さない。"""
    if not _lock.acquire(blocking=recover):
        return
    try:
        for key, run in threadstate.experiments().items():
            if recover and run["phase"] in ("recording", "reporting", "sending"):
                # 添付を含む送信開始後は再送しない。送信前の分析に限り1回だけ再開する。
                if run["phase"] == "sending" or run.get("resumed_from") or run.get("code") is None:
                    threadstate.update(key, experiment={**run, "phase": "unconfirmed"})
                    continue
                run["resumed_from"] = run["phase"]
            if ((recover and run["phase"] in ("recording", "reporting"))
                    or (run["phase"] == "retry" and time.time() >= run["retry_at"])):
                run["phase"] = "recording"
                threadstate.update(key, experiment=run)
                submit(_finish, client, key, run, run["code"], run_turn, post_reply)
                continue
            if run["phase"] not in ("starting", "running"):
                continue
            state, code = experiment_runner.inspect_run(_folder(run))
            if state != "running":
                ended = (_folder(run) / "returncode").stat().st_mtime if code is not None else time.time()
                with threadstate.edit(key) as thread:
                    capture_report_settings(thread)
                    run = thread["experiment"]
                    run.update(phase="recording", code=code, ended=ended)
                submit(_finish, client, key, run, code, run_turn, post_reply)
    finally:
        _lock.release()
