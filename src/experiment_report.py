"""実験スレッドの資料と測定値から、送信前の終了報告を組み立てる。"""

import json
import logging
import tempfile
from dataclasses import replace
from pathlib import Path

from . import config, controls, experiment_records, experiment_run, experiment_runner, figure_candidates, figures
from . import isolated, memory, request_tools, research_memory, skills, slack_reader, threadstate
from .prompts import experiment_result, render
from .usage import Usage

log = logging.getLogger(__name__)
_ANALYSIS_FAILED = "結果の分析が途中で止まりました。このスレッドで「記録からもう一度分析して」と依頼できます。"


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
            source = "read_research_note（offset で続きの位置を指定）"
        material["省略した箇所の確認先"] = source
    return material


def research_context(work_dir):
    material = _research_material(work_dir)
    if not material:
        return ""
    return "\n\n" + render("research_material", record=json.dumps(material, ensure_ascii=False))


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
        size = figures.dimensions(run["figure"])
        text += (f"\n終了時の図は測定値から作図済み（掲載幅 {size['width_mm']} mm、"
                 f"基本の文字サイズ {size['font_pt']} pt）。")
    elif run.get("figure") and run["owner"] == owner and not run["figure"].get("code"):
        text += "\n以前の図は作図コードがないため、元の測定値から改めて作図する。"
    elif run.get("artifact") and run["owner"] == owner:
        image = run["artifact"]
        filename = image.get("filename") or image["name"] + ".png"
        text += f"\n実験が生成した図（資料）　{filename}　出所は同じ実験の出力ログを参照。"
    return text


def _candidates(run):
    if run["code"] == 0:
        try:
            files = figure_candidates.collect(experiment_run.output_folder(run))
            return {f"f{i}": item for i, item in enumerate(files.items(), 1)}
        except Exception:
            log.exception("could not read experiment figures")
    return {}


def prepare(client, key, run, profile, tail, points):
    """本文・図・次の実験案を一緒に保存できる形で返す。送信の再試行時は呼ばない。"""
    code = run["code"]
    parts = []
    if code is None:
        parts.append("終了状態を確認できません。再実行は保留しました。")
    usage, proposals = None, {}
    if tail is None:
        parts.append("実験ノートまたはログを確認できず、自動分析を保留しました。")
    elif code is not None:
        try:
            groups = figures.series(points)
            points.clear()  # 時間のかかる分析中は、集計前の行を保持しない。
            result, usage, proposals = _analyze(client, key, run, profile, tail, groups)
            parts.append(result or _ANALYSIS_FAILED)
        except Exception:
            log.exception("experiment analysis failed")
            parts.append(_ANALYSIS_FAILED)
    # 分析できたときは、何が起きたかを本人に合わせた言葉でそのまま伝える。
    if code and (tail is None or _ANALYSIS_FAILED in parts):
        parts.insert(0, "実験に失敗しました。")
    report = dict(text="\n".join(parts), followup=proposals.get("propose_experiment"))
    if usage:
        report.update(usage.reply_fields())
    for name in ("image", "memory"):
        if name in proposals:
            report[name] = proposals[name]
    return report


def _report_profile(profile, root, effort):
    """対話の権限を引き継がず、終了報告で必要なスキルと読み取り専用のツールを渡す。"""
    settings = json.loads(profile.settings)
    settings["permissions"]["allow"] = []
    settings["permissions"]["deny"].extend(["Bash", "Edit", "Write", "WebFetch", "WebSearch", "Agent"])
    return replace(profile, name="experiment-report", guard=False, settings=json.dumps(settings),
                   effort=effort, request_dir=root, transient=True)


def _past_experiment(past, run):
    return (controls.readable_experiment(past, run["channel"], config.ALLOWED_USER_IDS, run["scope"])
            and past.get("id") and past["id"] != run["id"]
            and past.get("code") is not None and past.get("ended") is not None)


def _experiment_info(key, run):
    return dict(thread_key=key, title=slack_reader.redact(run["title"]),
                question=slack_reader.redact(run.get("question") or ""), ended_at=run["ended"],
                status="succeeded" if run["code"] == 0 else "failed")


def _search_experiments(run, query="", before=None):
    """候補はスレッドの索引で探す。測定値と実行条件は指定された実験だけを照合する。"""
    term = query.strip().casefold()
    runs = threadstate.experiments(run["channel"])
    if before and not _past_experiment(runs.get(before), run):
        raise ValueError("実験の検索の続きを確認できません。")
    matches = []
    for key, past in runs.items():
        if (not _past_experiment(past, run)
                or before and (past["ended"], key) >= (runs[before]["ended"], before)):
            continue
        item = _experiment_info(key, past)
        if term in item["title"].casefold() or term in item["question"].casefold():
            matches.append(item)
    matches.sort(key=lambda item: (item["ended_at"], item["thread_key"]), reverse=True)
    result = {"matches": matches[:10]}
    if len(matches) > 10:
        result["next_before"] = result["matches"][-1]["thread_key"]
    return json.dumps(result, ensure_ascii=False)


def _past_metrics(work_dir, run, thread_key, **args):
    if not thread_key.startswith(run["channel"] + ":"):
        raise ValueError("同じ研究の実験を指定してください。")
    past = threadstate.get(thread_key).get("experiment")
    if not _past_experiment(past, run):
        raise ValueError("この実験の結果を確認できません。")
    folder = experiment_run.output_folder(past)
    if (folder.name != past["id"] or folder.name == ".."
            or experiment_runner.inspect_run(folder) != ("finished", past["code"])):
        raise ValueError("実験の終了記録を確認できません。")
    page = experiment_records.metric_page(work_dir, thread_key, past, folder, **args)
    rows = page["rows"]
    page["rows"] = [row for row in rows if slack_reader.public_metric(row)]
    if len(page["rows"]) < len(rows):
        page["incomplete"] = "共有できない指標名や単位を含む測定行を省きました。"
    page.update(_experiment_info(thread_key, past), command=slack_reader.redact(past["command"]),
                same_script=past["digest"] == run["digest"], gpu_index=past["gpu_index"],
                permalink=past.get("permalink"))
    return json.dumps(page, ensure_ascii=False, allow_nan=False)


def _analyze(client, key, run, profile, tail, groups):
    """終了時のモデルで記録を分析し、本文、利用量、次の提案や確認済みの図を返す。"""
    channel, thread = key.split(":", 1)
    choice = run.get("report_settings", run)
    output = experiment_run.output_folder(run)
    ctx = {"experiments": profile.experiments, "report": True, "research": profile.research}
    # 参照権限は実験の設定と照合する。報告用の一時設定は CLI にだけ渡す。
    base_profile = profile
    memories = memory.prepare(client, run["owner"], channel, run["scope"], include_style=True)
    if memories.shared:
        ctx["shared_memory"] = True
    profile = controls.improved(profile, channel)
    if groups:
        ctx["metrics"] = figures.summary(groups)
    candidates = _candidates(run)
    if candidates:
        ctx["candidates"] = {mid: name for mid, (name, _) in candidates.items()}
    plots = figures.Review(groups, candidates)
    notes = {}
    research = None if profile.external else _research_material(profile.work_dir, notes=notes)
    if notes:
        ctx["research_notes"] = True
    prompt = experiment_result(run, run["code"], tail, ctx, research=research)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        request_tools.write_context(root, ctx)
        review = _report_profile(profile, root, choice["effort"])

        def read(name, args):
            if not controls.readable_experiment(run, channel, config.ALLOWED_USER_IDS, controls.scope(base_profile)):
                raise ValueError("この実験を参照できません。")
            if name == "read_memory":
                return memories.read(client, **args)
            if name == "read_experiment_timings":
                experiment_run.current_profile(client, run, starting=True)
                return experiment_run.recent_timings(channel, run["owner"], run["scope"])
            if name in request_tools.FIGURE_TOOLS:
                return plots.call(name, args)
            if name == "read_research_note":
                return research_memory.read_note(notes, **args)
            if name == "read_metrics" and args.get("thread_key", key) == key:
                query = {k: v for k, v in args.items() if k != "thread_key"}
                return experiment_records.read_metrics(profile.work_dir, key, run, output, groups=groups, **query)
            experiment_run.current_profile(client, run)
            if name == "search_experiments":
                return _search_experiments(run, **args)
            if name == "read_metrics":
                return _past_metrics(profile.work_dir, run, **args)
            if name == "read_paper_history":
                return slack_reader.paper_history(client, channel, thread, **args)
            access = dict(scope=run["scope"], requester=run["owner"])
            if name == "search_slack":
                return slack_reader.search_slack(client, channel, config.ALLOWED_USER_IDS, **access, **args)
            if name == "read_thread":
                return slack_reader.read_thread(client, channel, config.ALLOWED_USER_IDS, args.get("thread", thread),
                                                after=args.get("after"), **access)
            raise ValueError("この実験の会話か測定値を指定してください。")

        env = {"AGENT_THREAD": "experiment:" + run["id"]}
        usage = Usage(key, choice["model"], review.effort, task="experiment")
        try:
            with request_tools.serve_reader(root, ctx, env, read, guide_reads=usage.guide_reads):
                main = memories.profile(replace(review, prompt=review.prompt + skills.instructions(ctx)))
                result, _, failed = isolated.run_once(prompt, main, usage, env)
        except Exception as exc:
            usage.failed(exc)
            log.error("experiment analysis failed reply_id=%s (%s)", usage.reply_id, type(exc).__name__)
            failed = True
        if failed:
            result = _ANALYSIS_FAILED
        usage.finish(failed)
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
                proposals["image"] = plots.save(output)
            except (OSError, ValueError):
                log.exception("could not save reviewed figure")
                result += "\n図を保存できませんでした。"
        return result, usage, proposals
