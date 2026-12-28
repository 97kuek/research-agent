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
from pathlib import Path

from . import config, controls, experiment_command, experiment_records, experiment_runner, gpu
from . import figure_candidates, figures, profiles, request_tools, sessions, threadstate
from .prompts import render
from .usage import Usage

log = logging.getLogger(__name__)
_lock = threading.RLock()
CARD_TTL = 3600


def _folder(run):
    return threadstate.THREADS_FILE.parent / "experiments" / run["id"]


def _profile(client, run):
    if run["owner"] not in config.ALLOWED_USER_IDS:
        raise ValueError("依頼者の権限を確認できません。")
    profile = profiles.current(client, run["channel"])
    if profile is None:
        raise ValueError("研究チャンネルを確認できません。")
    if profile.name != "research" or not profile.guard or controls.scope(profile) != run["scope"]:
        raise ValueError("作業場または権限が変わりました。実験を改めて確認してください。")
    return profile


def _plain(text):
    return {"type": "section", "text": {"type": "plain_text", "text": text, "emoji": False}}


def _posted(response, channel):
    if not response.get("ts") or not response.get("ok", True) or response.get("channel", channel) != channel:
        raise ValueError("Slack の投稿先を確認できませんでした。")
    return response["ts"]


def _title(value):
    name = " ".join(value.split()).lstrip("▶︎️ ").strip()
    if not name or len(name) > 50 or any(c in name for c in "<>@"):
        raise ValueError("実験名はメンションやリンクを含めず、50文字以内で簡潔に書いてください。")
    return name


def preview(client, key, owner, model, effort, target, args):
    channel, thread = key.split(":", 1)
    run = dict(**args, id=secrets.token_hex(16), owner=owner, channel=channel, source_thread=key,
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
        heading = "次の実験" if previous else "実験の開始確認"
        heading += "（開始すると新しいスレッドを作ります）"
        question = f"\n{run['question']}" if run.get("question") else ""
        text = (f"{heading}\n{run['title']}{question}\n{device.summary if device else 'CPU'}\n"
                f"{run['execution']}\n作業場　{profile.work_dir.name}　実行ファイル　{run['digest'][:10]}")
        buttons = [{"type": "button", "action_id": "experiment_" + action, "value": run["id"],
                    "text": {"type": "plain_text", "text": label}}
                   for action, label in (("start", "開始"), ("dismiss", "取り消す"))]
        posted = client.chat_postMessage(channel=channel, thread_ts=thread, text=heading,
                                         blocks=[_plain(text), {"type": "actions", "elements": buttons}])
        run["card"] = _posted(posted, channel)
        threadstate.update(key, experiment_card=run)


def respond(client, body):
    owner, channel = body["user"]["id"], body["channel"]["id"]
    message, action = body["message"], body["actions"][0]
    key = sessions.thread_key(channel, message.get("thread_ts", ""))
    with _lock:
        run = threadstate.get(key).get("experiment_card")
        if (not run or owner not in config.ALLOWED_USER_IDS or owner != run["owner"] or run["channel"] != channel
                or run["card"] != message.get("ts") or run["id"] != action.get("value")):
            return
        threadstate.update(key, experiment_card=None)
        text = "実験の開始を取り消しました。"
        if action["action_id"] == "experiment_start":
            try:
                _start(client, run)
                text = "実験を開始しました。新しいスレッドに結果を届けます。"
                if run.get("permalink"):
                    text += "\n" + run["permalink"]
            except ValueError as exc:
                text = f"開始していません。{exc}"
            except Exception:
                log.exception("experiment start unconfirmed")
                text = "開始を確認できませんでした。実行記録を確認してください。"
    text = run["title"] + "\n" + text
    client.chat_update(channel=channel, ts=run["card"], text=text, blocks=[_plain(text)])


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
    parent = client.chat_postMessage(channel=run["channel"], text=title, blocks=[_plain(title)], mrkdwn=False)
    key = sessions.thread_key(run["channel"], _posted(parent, run["channel"]))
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
    run["phase"] = "running"
    threadstate.update(key, experiment=run)
    device = f"GPU {run['gpu_index']}" if run["uuid"] else "CPU"
    text = f"実験を開始しました（{device}）。\n{run['command']}"
    try:
        client.chat_postMessage(channel=run["channel"], thread_ts=parent["ts"], text=text, blocks=[_plain(text)])
    except Exception:
        log.exception("experiment started but could not post conditions")


def _analyze(client, key, run, profile, code, tail, run_turn, groups, candidates):
    """終了記録を資料として渡す。対話のセッションや承認、予定の変更権限は引き継がない。"""
    question = f"\n確かめたいこと　{run['question']}" if run.get("question") else ""
    prompt = render("experiment_result", title=run["title"], question=question, command=run["command"], code=code, log=tail)
    channel, thread = key.split(":", 1)
    ctx = {"experiments": True, "report": True}
    profile = controls.improved(profile, channel)
    prompt += "\n\n推移やピークの確認には read_metrics で実験ノートの測定値と元ログの行番号を参照できる。"
    if code == 0:
        profile = replace(profile, prompt=profile.prompt + "\n\n" + figures.instructions())
    if groups:
        ctx["metrics"] = figures.summary(groups)
        prompt += "\n実験ノートの測定値（資料）\n" + json.dumps(ctx["metrics"], ensure_ascii=False)
    if candidates:
        ctx["candidates"] = {mid: name for mid, (name, _) in candidates.items()}
        ctx["previews"] = {mid: figures.thumbnail(data) for mid, (_, data) in candidates.items()}
        prompt += "\n" + render("figure_candidates", candidates=json.dumps(ctx["candidates"], ensure_ascii=False))
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        (root / "context.json").write_text(json.dumps(ctx))
        settings = json.loads(profile.settings)
        settings["autoMemoryEnabled"] = False
        settings["permissions"]["allow"] = []
        settings["permissions"]["deny"].extend(["Bash", "Edit", "Write", "WebFetch", "WebSearch", "Agent"])
        review = replace(profile, name="experiment-report", guard=False,
                         settings=json.dumps(settings), effort=run["effort"], request_dir=root, git_sync=False)

        def read(name, args):
            if name != "read_metrics" or run["owner"] not in config.ALLOWED_USER_IDS:
                raise ValueError("この実験の測定値を参照できません。")
            return experiment_records.read_metrics(profile.work_dir, key, run, _folder(run), **args)

        env = {"AGENT_THREAD": "experiment:" + run["id"], request_tools.READER_KEY: secrets.token_hex(32)}
        usage = Usage(key, run["model"], run["effort"], None, False, experiment=True)
        try:
            with request_tools.serve_reader(root, ctx, env[request_tools.READER_KEY], read):
                result, _, failed = run_turn(client, channel, thread, prompt, None, run["model"], review, usage, env, 0)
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
        status = "終了状態を確認できません。再実行は保留しました。" if code is None else (
            "実験終了（終了コード 0）" if code == 0 else f"実験失敗（終了コード {code}）")
        text = f"{status}　{max(0, int(run['ended'] - run['started']))}秒"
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
                text += "\n" + result
            except Exception:
                log.exception("experiment analysis failed")
                text += "\n自動分析に失敗しました。"
        if tail is None:
            text += "\n実験ノートまたはログを確認できず、自動分析を保留しました。"
        text += f"\n実行記録　`runtime/experiments/{run['id']}/output.log`"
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
            text += "\n図の添付を確認できませんでした。"
        _profile(client, run)
        post_reply(client, channel, thread, text, footer=footer, reply_id=reply_id)
        run["phase"] = "sent"
        threadstate.update(key, experiment=run)
    except Exception:
        log.exception("experiment report unconfirmed")
        threadstate.update(key, experiment={**run, "phase": "unconfirmed"})
        return
    if followup := proposals.get("propose_experiment"):
        try:
            preview(client, key, run["owner"], run["model"], run["effort"], run["scope"], followup)
        except ValueError as exc:
            post_reply(client, channel, thread, str(exc))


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
                run.update(phase="recording", code=code, ended=time.time())
                if code is not None:
                    run["ended"] = (_folder(run) / "returncode").stat().st_mtime
                threadstate.update(key, experiment=run)
                submit(_finish, client, key, run, code, run_turn, post_reply)
    finally:
        _lock.release()
