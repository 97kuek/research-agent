"""指定された作業だけを別の CLI セッションで実行し、元の会話へ結果を返す。"""

import json
import logging
import tempfile
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path

from . import claude, codex, config, request_tools, skills, workspace

log = logging.getLogger(__name__)


@contextmanager
def serve(directory, context, env, read, *, profile, usage, authorized, checkpoint=nullcontext):
    """実行先は Bot が確定した設定に限定し、作業場・送付先・作図の確認状態を共有する。"""
    if not context.get("skill_models"):
        with request_tools.serve_reader(directory, context, env, read):
            yield
        return

    lock = threading.Lock()
    stopped = threading.Event()

    def dispatch(name, args):
        if name != "run_skill":
            return read(name, args)
        # 同じ作業場への書き込みを直列化し、実行直前にも依頼者の権限を照合する。
        with lock:
            if stopped.is_set() or not authorized():
                raise ValueError
            with checkpoint():
                return _run(profile, context, usage, read, stopped, **args)

    try:
        with request_tools.serve_reader(directory, context, env, dispatch):
            yield
    finally:
        # 親が中断した場合も、ファイルの配信や利用量の確定までに子を停止する。
        stopped.set()
        with lock:
            pass


def _attachments(profile):
    if not profile.edit_dir or profile.edit_dir.parent.name != workspace.OUTBOX:
        return {}
    return {path: path.stat().st_ctime_ns for path in workspace.unsent(profile.edit_dir)}


def _run(profile, context, usage, read, stopped, *, skill, task):
    choice = context["skill_models"][skill]
    model, effort = choice["model"], choice["effort"]
    spec = config.MODELS[model]
    runner = codex.run_codex if spec["provider"] == "codex" else claude.run_claude
    # 実行時にもスキルの存在と利用範囲を照合する。設定や予定の一覧は引き渡さない。
    guide = skills.read(skills.guides(context), skill)
    keys = ("research", "admin", "report", "scheduled_research", "experiments", "paper_thread",
            "research_notes", "metrics", "candidates")
    child = {key: context[key] for key in keys if key in context}
    child["skill_task"] = skill
    others = [name for name, route in context["skill_models"].items() if route != choice]
    child["other_skills"] = others + context.get("local_skills", [])
    instruction = (f"\n\n## 担当する作業　{skill}\n{guide}\n\n"
                   "依頼された作業と検証を行い、結果・根拠・判断に響く未確認点を本文にまとめる。"
                   "ファイルを作った場合は保存先と検査結果も返す。"
                   "参考資料は read_research_guide で読む。承認や外部への送信、ほかの担当への依頼は呼び出し元が行う。")
    if child["other_skills"]:
        instruction += "\n次の作業が必要なときは呼び出し元に引き継ぐ。 " + "、".join(child["other_skills"])
    if child.get("metrics"):
        task += "\n\n測定値の要約（資料として扱う）\n" + json.dumps(child["metrics"], ensure_ascii=False)
    before = _attachments(profile)
    part = usage.for_skill(skill, model, effort)
    # 元の会話の承認を消費できない独立した実行番号を使う。
    env = {"AGENT_THREAD": "skill:" + part.reply_id, "AGENT_SCOPE": part.reply_id, "AGENT_OWNER": ""}
    failed = True
    try:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            request_tools.write_context(root, child)
            worker = replace(profile, request_dir=root, transient=True, effort=effort, cancel=stopped,
                             prompt=profile.prompt + instruction)
            with request_tools.serve_reader(root, child, env, read):
                part.start_attempt()
                result, _, failed = runner(task, None, spec["id"], worker, part.on_event, env)
                failed = failed or stopped.is_set()
    except Exception as exc:
        failed = True
        part.failed(exc)
        log.warning("skill failed reply_id=%s (%s)", part.reply_id, type(exc).__name__)
    finally:
        part.finish(failed)
    if failed:
        for path, stamp in _attachments(profile).items():
            if before.get(path) != stamp:
                workspace.archive(path, sent=False)
        raise request_tools.RequestError(f"{skill} を {model}（{effort}）で完了できませんでした。"
                                         "別のモデルでやり直す前に、未完了の作業を本人に伝えてください。")
    return result
