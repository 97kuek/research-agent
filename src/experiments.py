"""Slack の1スレッドに実験を1件だけ結び付け、終了記録ができたときに一度報告する。"""

import json
import logging
import shlex
import tempfile
import threading
import time
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

from . import config, controls, experiment_command, experiment_records, experiment_runner, gpu
from . import figure_candidates, figures, profiles, request_tools, research_memory
from . import memory, sessions, skills, slack_delivery, slack_reader, threadstate
from .prompts import experiment_result, render
from .slack_blocks import actions, labeled, plain, posted_ts
from .usage import Usage

log = logging.getLogger(__name__)
_lock = threading.RLock()
CARD_TTL = 3600
_GPU_WAIT = "GPU は使用中です。空いたら「開始」を押してください。"
_SLACK_WAIT = "Slack との通信に失敗しました。時間をおいてもう一度「開始」を押してください。"
_ANALYSIS_FAILED = "結果の分析が途中で止まりました。このスレッドで「記録からもう一度分析して」と依頼できます。"
_CHOICES = (("start", "開始"), ("dismiss", "取り消す"), ("details", "詳細"))


def _folder(run):
    return threadstate.THREADS_FILE.parent / "experiments" / run["id"]


def capture_report_settings(thread):
    """終了記録ができた後は、監視処理より先にモデル変更が来ても終了時の選択を保つ。"""
    run = thread.get("experiment")
    if (run and run["phase"] in ("starting", "running") and "report_settings" not in run
            and (_folder(run) / "returncode").is_file()):
        run["report_settings"] = {name: thread.get(name) or run[name] for name in ("model", "effort")}


def _profile(client, run, *, starting=False):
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


def _prepare_preview(client, key, owner, model, effort, target, args):
    channel = key.split(":", 1)[0]
    run = dict(**args, owner=owner, channel=channel, source_thread=key,
               model=model, effort=effort, scope=target)
    run["title"] = _title(run["title"])
    profile = _profile(client, run, starting=True)
    notice = ""
    run["uuid"] = None
    if args["gpu_index"] >= 0:
        try:
            device = gpu.idle_gpu(args["gpu_index"])
            run.update(uuid=device.uuid, gpu_preview=device.summary)
        except gpu.Busy as exc:
            # 機器を特定できたときだけ、空き次第本人が開始できる案を残す。
            if not exc.uuid:
                raise
            run.update(uuid=exc.uuid, gpu_preview=str(exc))
            notice = _GPU_WAIT
    try:
        argv, run["digest"] = experiment_command.prepare(profile, model, args["command"], args["gpu_index"])
    except ValueError as exc:
        log.warning("experiment preparation rejected (%s)", exc)
        raise ValueError("実行方法を確認できず、開始カードを作れませんでした。実験は始まっていません。"
                         "このスレッドで「実行方法を直して再提案して」と依頼できます。") from None
    run["execution"] = shlex.join(argv)
    return run, notice


def _preview_text(run, action, notice):
    """再試行時にも、何をどの機器で確かめる提案かを残す。"""
    label = "次の実験案" if action == "followup" else "実験案"
    device = "CPUのみ" if run["gpu_index"] < 0 else f"共有GPU {run['gpu_index']}"
    title = labeled(f"{label}（{device}）", run["title"])
    question = run.get("question")
    # 旧カードで本人にだけ伝えた条件と、連絡先などを含む条件は詳細に留める。
    if question and (not action or slack_reader.contains_private_text(question)):
        question = "判断基準は依頼者が「詳細」で確認できます。"
    return "\n\n".join(filter(None, (title, question, notice)))


def withdraw_preview(client, key, owner):
    """条件の変更を受け取ったら、古い開始権を破棄し、更新先の投稿だけ引き継ぐ。"""
    with _lock:
        cards = controls._cards(key, "experiment")
        old = cards.get(owner)
        if old and old.get("token"):
            cards[owner] = {"ts": old["ts"]}
            threadstate.update(key, experiment_cards=cards)
            _close_parent(client, old["values"])
        return old and old["ts"]


def preview(client, key, owner, model, effort, target, args, *, before_card=None):
    with _lock:
        # 実験終了時に届く次の提案にも同じ確認を適用する。
        previous_ts = withdraw_preview(client, key, owner)
        previous = threadstate.get(key).get("experiment")
        if previous and previous["phase"] in ("starting", "running", "recording", "retry", "reporting", "sending"):
            raise ValueError("このスレッドの実験が進行中です。別の実験は新しいスレッドから依頼してください。")
        try:
            run, notice = _prepare_preview(client, key, owner, model, effort, target, args)
        except Exception:
            if previous_ts:
                _close_message(client, key.split(":", 1)[0], previous_ts, "条件が変わったため、前の案を取り下げました。")
            raise
        run["at"] = time.time()
        action = "followup" if previous else "start"
        text = _preview_text(run, action, notice)
        return controls.show_card(client, key, owner, "experiment", title=text, body=text, choices=_CHOICES,
                                  values=run, action=action, before_card=before_card)


def _show_details(client, run, thread):
    """確認時の条件は依頼者だけに表示し、開始と取り消しのボタンを残す。"""
    try:
        profile = _profile(client, run)
        device = run.get("gpu_preview", "CPU")
        text = "\n\n".join(filter(None, (
            run["title"], run.get("question"), labeled("提案時の状況", device),
            labeled("実行コマンド", run["execution"]), labeled("作業場", profile.work_dir.name),
            labeled("実行ファイル", run["digest"][:10]),
        )))
    except ValueError as exc:
        text = str(exc)
    client.chat_postEphemeral(channel=run["channel"], thread_ts=thread, user=run["owner"],
                              text=text, blocks=[plain(text)])


def _finish_estimate(run):
    """同じ条件で成功した直近3回の中央値を優先し、実績がなければ提案時の見積もりを使う。"""
    fields = ("owner", "channel", "scope", "digest", "gpu_index", "uuid")
    commands = {run["command"], shlex.join(experiment_command.recorded_argv(shlex.split(run["command"])))}
    durations = []
    for past in threadstate.experiments().values():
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


def respond(client, body):
    owner, channel = body["user"]["id"], body["channel"]["id"]
    message, action = body["message"], body["actions"][0]
    key = sessions.thread_key(channel, message.get("thread_ts", ""))
    if owner not in config.ALLOWED_USER_IDS:
        return
    details = action["action_id"] == "experiment_details"
    with _lock:
        card = controls.matching_card(key, owner, "experiment", message.get("ts"), action.get("value"), consume=False)
        if not card:
            return
        run = card["values"]
        if run["owner"] != owner or run["channel"] != channel or run.get("source_thread", key) != key:
            return
        if details:
            _show_details(client, run, message["thread_ts"])
            return
        # クリックの遅延や再配信で、通信や GPU の空きが回復した直後に自動起動しない。
        if card.get("busy_at") and Decimal(action.get("action_ts") or 0) <= Decimal(card["busy_at"]):
            return
        if not controls.matching_card(key, owner, "experiment", card["ts"], card["token"]):
            return
        notice = "実験の開始を取り消しました。"
        if action["action_id"] == "experiment_start":
            run.setdefault("source_thread", key)
            try:
                run_key, run = _start(client, card)
            except _RetryStart as exc:
                # 未開始が確実なときだけ同じカードを戻す。提案時刻と承認内容は変えない。
                card["busy_at"] = action.get("action_ts")
                with threadstate.edit(key) as state:
                    state["experiment_cards"][owner] = card
                text = _preview_text(run, card.get("action"), str(exc))
                client.chat_update(channel=channel, ts=card["ts"], text=text,
                                   blocks=[plain(text), actions("experiment", card["token"], _CHOICES)])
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


class _RetryStart(ValueError):
    """実験は未起動で、同じ承認内容を本人が再確認できる。"""


def _start(client, card):
    run = card["values"]
    command, execution = run["command"], run.get("execution")

    def checked_command(profile):
        argv, digest = experiment_command.prepare(profile, run["model"], command, run["gpu_index"])
        if digest != run["digest"]:
            raise ValueError("実行ファイルが変わりました。変更を確認してください。")
        if shlex.join(argv) != execution:
            raise ValueError("Python または引数を再確認するため、実験を改めて依頼してください。")
        return argv

    def checked_profile():
        try:
            return _profile(client, run, starting=True)
        except ValueError:
            raise
        except Exception as exc:
            if slack_delivery.temporary(exc):
                raise _RetryStart(_SLACK_WAIT) from exc
            raise ValueError("実験の権限を確認できませんでした。") from exc

    def checked_resources():
        if time.time() - run["at"] > CARD_TTL:
            raise ValueError("確認から1時間を過ぎました。再度依頼してください。")
        profile = checked_profile()
        if run["uuid"]:
            try:
                current = gpu.idle_gpu(run["gpu_index"]).uuid
            except gpu.Busy as exc:
                if exc.uuid == run["uuid"]:
                    raise _RetryStart(_GPU_WAIT) from exc
                current = exc.uuid
            if current != run["uuid"]:
                raise ValueError("対象の GPU が変わりました。再度確認してください。")
        return profile

    checked_command(checked_resources())
    # 開始操作は直列に処理する。自分の仮記録を作る前に他の実験の予約だけを調べる。
    if run["uuid"] and any(other["uuid"] == run["uuid"] and other["phase"] in ("starting", "running")
                           for other in threadstate.experiments().values()):
        raise _RetryStart(_GPU_WAIT)
    folder = _folder({"id": card["token"]})
    if folder.exists():
        raise ValueError("実験の保存先に以前の記録があります。")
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
                raise _RetryStart(_SLACK_WAIT) from exc
            raise
        run["parent_ts"] = posted_ts(parent, run["channel"])
    key = sessions.thread_key(run["channel"], run["parent_ts"])
    if threadstate.get(key).get("experiment"):
        raise ValueError("このスレッドにはすでに実験があります。")
    if not reuse:
        threadstate.update(key, model=run["model"], effort=run["effort"])
    try:
        link = client.chat_getPermalink(channel=run["channel"], message_ts=run["parent_ts"])
        if link.get("channel", run["channel"]) != run["channel"]:
            raise ValueError("実験の投稿先を確認できません。")
        run["permalink"] = link["permalink"]
    except Exception as exc:
        if reuse:
            if slack_delivery.temporary(exc):
                raise _RetryStart(_SLACK_WAIT) from exc
            raise ValueError("実験スレッドを確認できません。改めて依頼してください。") from None
        log.warning("could not get permalink for %s", key)
    profile = checked_profile()
    # 再試行用のカードには親投稿と元の依頼を残し、実験ノートには実行コマンドを残す。
    run = run.copy()
    run.pop("parent_ts")
    run.update(id=card["token"], card=card["ts"], phase="starting", started=time.time(),
               command=run.pop("execution"), output_variables=list(experiment_runner.OUTPUT_DIRS))
    threadstate.update(key, experiment={**run, "start_card": {}})
    try:
        experiment_records.record(profile.work_dir, key, run, folder)
    except Exception:
        log.exception("could not create experiment record")
        threadstate.update(key, experiment={**run, "phase": "not_started"})
        raise ValueError("実験ノートに記録できません。作業場を確認してください。") from None
    try:
        # ノートの保存待ちに共有範囲、GPU の空き、実行ファイルが変わる場合がある。
        argv = checked_command(checked_resources())
        experiment_runner.launch(folder, profile.work_dir, argv, run["uuid"], config.CLI_ENV)
    except (ValueError, FileExistsError) as exc:
        # 取消の書き込み中に停止しても、起動や終了分析には戻さない。
        run.update(phase="not_started", cancel_pending={})
        threadstate.update(key, experiment=run)
        # 同じカードで再試行できるのは、起動前の仮記録を取り消せたときだけ。
        retry = isinstance(exc, _RetryStart)
        if not _cancel_start(client, key, run, profile=profile, retry=retry):
            raise ValueError("実験ノートの取り消しを確認できません。") from None
        if isinstance(exc, FileExistsError):
            raise ValueError("実験の保存先に以前の記録があります。") from None
        raise
    with threadstate.edit(key) as thread:
        run = thread["experiment"]
        run["phase"] = "running"
    _register_started(key)
    return key, run


def _register_started(key):
    """返信設定の保存に失敗しても、起動した実験の記録と報告を続ける。"""
    try:
        sessions.register(key)
    except (OSError, ValueError):
        log.warning("could not register experiment thread %s", key)


def _cancel_start(client, key, run, *, profile=None, retry=False):
    """未起動の仮記録だけを閉じる。復旧時にはカードも開始権も復元しない。"""
    try:
        if profile is None:
            if key.split(":", 1)[0] != run["channel"] or _folder(run).exists():
                raise ValueError("未起動の実験を確認できません。")
            profile = _profile(client, run)
        experiment_records.cancel_start(profile.work_dir, key, run, _folder(run), retry=retry)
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


def _research_material(work_dir, *, notes=None):
    """終了報告は CLI のファイル操作を使えないので、長い資料の原文を手元に残す。"""
    try:
        documents = research_memory.written_documents(research_memory.documents(work_dir))
    except (OSError, ValueError):
        return {"注意": "研究資料を確認できません（AGENTS.md は128 KiBまで）。判断を左右する条件が不明なら本人に確認する。"}
    material = {name: research_memory.excerpt(text) for name, text in documents.items()}
    if material != documents:
        if notes is None:
            source = "同じ研究フォルダの元ファイル"
        else:
            notes.update({name: text for name, text in documents.items() if material[name] != text})
            source = "read_research_note（name と offset）"
        material["省略した箇所の確認先"] = source
    return material


def research_context(work_dir):
    material = _research_material(work_dir)
    if not material:
        return ""
    return "\n\n" + render("research_material", record=json.dumps(material, ensure_ascii=False))


def _analyze(client, key, run, profile, code, tail, run_turn, groups, candidates):
    """終了記録を資料として渡す。対話のセッションや承認、予定の変更権限は引き継がない。"""
    channel, thread = key.split(":", 1)
    choice = run.get("report_settings", run)
    ctx = {"experiments": profile.experiments, "report": True}
    # 参照権限は実験の設定と照合する。報告用の一時設定は CLI にだけ渡す。
    base_profile = profile
    memories = memory.prepare(client, run["owner"], channel, run["scope"])
    if memories.shared:
        ctx["shared_memory"] = True
        profile = memories.profile(profile)
    if profile.research:
        ctx["paper_thread"] = thread
    profile = controls.improved(profile, channel)
    if groups:
        ctx["metrics"] = figures.summary(groups)
    if candidates:
        ctx["candidates"] = {mid: name for mid, (name, _) in candidates.items()}
    profile = replace(profile, prompt=profile.prompt + skills.instructions(ctx))
    plots = figures.Review(groups, candidates)
    notes = {}
    research = None if profile.external else _research_material(profile.work_dir, notes=notes)
    if notes:
        ctx["research_notes"] = list(notes)
    prompt = experiment_result(run, code, tail, ctx, research=research)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        request_tools.write_context(root, ctx)
        settings = json.loads(profile.settings)
        settings["autoMemoryEnabled"] = False
        settings["permissions"]["allow"] = []
        settings["permissions"]["deny"].extend(["Bash", "Edit", "Write", "WebFetch", "WebSearch", "Agent"])
        review = replace(profile, name="experiment-report", guard=False,
                         settings=json.dumps(settings), effort=choice["effort"], request_dir=root)

        def read(name, args):
            if not controls.readable_experiment(run, channel, config.ALLOWED_USER_IDS, controls.scope(base_profile)):
                raise ValueError("この実験を参照できません。")
            if name == "read_shared_memory":
                return memories.read(client, **args)
            if name in request_tools.FIGURE_TOOLS:
                return plots.call(name, args)
            if name == "read_research_note":
                return research_memory.read_note(notes, **args)
            if name == "read_paper_history":
                _profile(client, run)
                return slack_reader.paper_history(client, channel, thread, **args)
            if name == "read_thread":
                return slack_reader.read_thread(client, channel, config.ALLOWED_USER_IDS, thread,
                                                after=args.get("after"), requester=run["owner"])
            if name == "read_metrics":
                return experiment_records.read_metrics(profile.work_dir, key, run, _folder(run), **args)
            raise ValueError("この実験の会話か測定値を指定してください。")

        env = {"AGENT_THREAD": "experiment:" + run["id"]}
        usage = Usage(key, choice["model"], review.effort, None, False, experiment=True)
        try:
            with request_tools.serve_reader(root, ctx, env, read):
                result, _, failed = run_turn(client, channel, thread, prompt, None, choice["model"], review, usage, env, 0)
        except Exception as exc:
            usage.failed(exc)
            log.error("experiment analysis failed reply_id=%s (%s)", usage.reply_id, type(exc).__name__)
            failed = True
        if failed:
            result = _ANALYSIS_FAILED
        footer = usage.finish(failed)
        try:
            requests = [] if failed else request_tools.read_requests(root, ctx)
        except (OSError, ValueError):
            log.warning("invalid experiment proposal reply_id=%s", usage.reply_id)
            requests = []
            result += "\n図や次の実験の提案を確認できませんでした。"
        proposals = {item["name"]: item["arguments"] for item in requests}
        if memories.refs:
            proposals["memory"] = memories.refs
        if not failed and plots.selected:
            try:
                proposals["image"] = plots.save(_folder(run))
            except (OSError, ValueError):
                log.exception("could not save reviewed figure")
                result += "\n図を保存できませんでした。"
        return result, footer, usage.reply_id, proposals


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


def can_publish(run, owner, channel, target):
    plot = run and run.get("figure")
    return bool(plot and plot.get("code") and plot.get("source") and run["phase"] == "sent" and run.get("code") == 0
                and run["owner"] == owner and run["channel"] == channel and run["scope"] == target)


def context(key, run, owner, allowed, target, *, paper=False):
    """同じ実験の続きで参照できる実行記録と図を案内する。"""
    if not controls.readable_experiment(run, key.split(":", 1)[0], allowed, target):
        return ""
    if run.get("phase") == "not_started":
        return f"\n\n{run['title']} は開始前に中止した。"
    status = f"終了コード {run['code']}" if run.get("code") is not None else "終了は未確認"
    text = (f"\n\n【実験ノート {key}】{run['title']}　{status}\n{run['command']}"
            "\n実行時刻、ログの場所、測定値は作業場の EXPERIMENTS.sqlite3 で確認できる。")
    if paper:
        plot = run["figure"]
        text += (f"\n終了時の図は測定値から作図済み（掲載幅 {plot.get('width_mm', 85)} mm、"
                 f"基本の文字サイズ {plot.get('font_pt', 8)} pt）。")
    elif run.get("figure") and run["owner"] == owner and not run["figure"].get("code"):
        text += "\n以前の図は作図コードがないため、元の測定値から改めて作図する。"
    elif run.get("artifact") and run["owner"] == owner:
        image = run["artifact"]
        filename = image.get("filename") or image["name"] + ".png"
        text += f"\n実験が生成した図（資料）　{filename}　出所は同じ実験の出力ログを参照。"
    return text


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
        response = client.chat_getPermalink(channel=channel, message_ts=run["result_card"]["ts"])
        report_link = response.get("permalink") if response.get("channel", channel) == channel else None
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
                # 共有解除後は残りの文章や図、次の提案を取り下げる。測定を繰り返さない。
                report = run["report"] = dict(text="共有事項が変わったため、古い分析の送信を止めました。"
                                                   "実験の終了記録は実験ノートで確認できます。", footer=None)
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


def _finish(client, key, run, code, run_turn, post_reply):
    channel = key.split(":", 1)[0]
    try:
        try:
            profile = _profile(client, run)
        except Exception as exc:
            if not slack_delivery.temporary(exc):
                raise
            _retry(key, run, exc)
            return
        resumed = run.get("resumed_from")
        if (channel != run["channel"]
                or code is not None and experiment_runner.inspect_run(_folder(run)) != ("finished", code)):
            raise ValueError("実験の終了記録を照合できません。")
        if code is not None:
            # 起動からスレッド登録までの間に停止した実験も、終了報告への返信を受け取る。
            _register_started(key)
        points, tail = [], None
        if resumed != "reporting":
            try:
                tail = experiment_records.record(profile.work_dir, key, run, _folder(run), code=code,
                                                 finished=True, points=points)
            except experiment_records.NotebookBusy:
                raise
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
                parts.append(result or _ANALYSIS_FAILED)
            except Exception:
                log.exception("experiment analysis failed")
                parts.append(_ANALYSIS_FAILED)
        if tail is None:
            parts.append("実験ノートまたはログを確認できず、自動分析を保留しました。")
        report = dict(text="\n".join(parts), footer=footer, reply_id=reply_id, followup=proposals.get("propose_experiment"))
        if "image" in proposals:
            report["image"] = proposals["image"]
        if "memory" in proposals:
            report["memory"] = proposals["memory"]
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
            submit(_cancel_start, client, key, run)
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
        submit(_finish, client, key, run, run["code"], run_turn, post_reply)
        return
    if run["phase"] not in ("starting", "running"):
        return
    state, code = experiment_runner.inspect_run(_folder(run))
    if (recover and state == "running" and key.split(":", 1)[0] == run["channel"]
            and not sessions.is_registered(key)):
        _profile(client, run)
        _register_started(key)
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
        submit(_finish, client, key, run, code, run_turn, post_reply)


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
                    pending = card.get("values", {})
                    if (pending and now - pending["at"] > CARD_TTL
                            and pending["channel"] == key.split(":", 1)[0] and pending["owner"] == owner
                            and controls.matching_card(key, owner, "experiment", card["ts"], card["token"])):
                        submit(_expire_card, client, pending, card["ts"])
            except Exception:
                # 1件の記録不備で復旧全体を繰り返すと、登録済みの報告も二重に処理される。
                log.exception("experiment poll failed for %s", key)
    finally:
        _lock.release()
