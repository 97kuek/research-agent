"""対話 1 回分の提案を受け取る MCP。宛先の決定、権限確認と実行は Bot が行う。"""

import json
import logging
import os
import re
import stat
import sys
from pathlib import Path

from . import figures
from .guarded_shell import _result, mcp_response, serve
from .improvements import validate_improvement
from .prompts import AGENTS_DIR

log = logging.getLogger(__name__)
NAMES = ("propose_experiment", "propose_default_model", "propose_improvement", "schedule_task", "list_tasks",
         "manage_task", "plot_metrics", "prepare_paper_figure", "read_figure_guide", "view_figure", "attach_figure",
         "create_report")
FILES = {"experiment.json": ("propose_experiment",), "improvement.json": ("propose_improvement",),
         "model.json": ("propose_default_model",),
         "schedule.json": ("schedule_task", "manage_task"),
         "figure.json": ("plot_metrics", "attach_figure", "prepare_paper_figure")}
MAX_BYTES = 16 * 1024


def _text(limit):
    return {"type": "string", "minLength": 1, "maxLength": limit}


def _tool(name, description, properties, required):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object", "properties": properties, "required": required, "additionalProperties": False,
        },
    }


def report_only(directory: Path):
    """定期実行や承認後の続きには、新しい操作を提案する権限を渡さない。"""
    context = {"report_only": True}
    (directory / "context.json").write_text(json.dumps(context))
    return context


def _tools(context):
    listing = _tool("list_tasks", "この利用者の定期実行の一覧と ID を確認する。", {}, [])
    if context is None:
        return [listing]
    try:
        guide = (AGENTS_DIR / "skills/research-report/SKILL.md").read_text().partition("\n---\n")[2].strip()
    except (OSError, UnicodeError):
        guide = ""
    guide = guide or "研究報告書を作成する。body は Markdown。"
    tools = [_tool("create_report", guide, {
        "title": _text(100), "summary": _text(500), "body": _text(16000),
        "next_step": _text(300), "appendix": _text(12000),
    }, ["title", "summary", "body"])]
    if context.get("report_only"):
        return tools
    if context.get("experiments"):
        tools.append(_tool(
            "read_figure_guide",
            "scientific-figures スキルを読む。実験の準備や図表の依頼では「目的から選ぶ」から必要な資料を選ぶ。",
            {"topic": {"type": "string", "enum": list(figures.GUIDES)}}, ["topic"],
        ))
        tools.append(_tool(
            "propose_experiment",
            "実験の開始を本人に提案。title は短く平易な実験名。先頭の▶︎はBotが付ける。"
            "比較したい条件や判断の基準があれば question に一文で残し、終了分析に引き継ぐ。"
            "command は作業場の python ファイル.py または python -m モジュール と引数。"
            "GPU は物理番号を1つ、CPU は -1。Bot が空きを再確認して開始し、終了後に結果を届ける。",
            {"title": _text(50), "question": _text(180), "command": _text(1000),
             "gpu_index": {"type": "integer", "minimum": -1, "maximum": 999}},
            ["title", "command", "gpu_index"],
        ))
    if context.get("report"):
        if candidates := context.get("candidates"):
            ids = {"id": {"type": "string", "enum": list(candidates)}}
            tools.append(_tool("view_figure", "実験で作った図の内容を確認する。", ids, ["id"]))
            tools.append(_tool("attach_figure", "確認した図を1枚だけ終了報告に添える。", ids, ["id"]))
        if metrics := context.get("metrics"):
            tools.append(_tool(
                "plot_metrics",
                "実測値から論文図を描く。記録順の推移は line、比較や推移は dot、"
                "各系列が1点なら bar、1系列の分布は histogram。同じ単位・件数の指標 ID だけを選ぶ。",
                {"kind": {"type": "string", "enum": ["line", "dot", "bar", "histogram"]},
                 "metrics": {"type": "array", "items": {"type": "string", "enum": list(metrics)},
                             "minItems": 1, "maxItems": 5, "uniqueItems": True}},
                ["kind", "metrics"],
            ))
        return tools
    if context.get("experiments") and context.get("paper") is True:
        tools.append(_tool(
            "prepare_paper_figure",
            "実測値から描いた図を投稿先の掲載幅（mm）と文字サイズ（pt）で PDF に出力する。",
            {"venue": _text(80), "width_mm": {"type": "number", "minimum": 45, "maximum": 250},
             "font_pt": {"type": "number", "minimum": 6, "maximum": 16}},
            ["venue", "width_mm", "font_pt"],
        ))
    if context["improvements"] is True:
        if context.get("experiments"):
            tools.append(_tool(
                "propose_default_model",
                "この研究チャンネルの既定モデルの変更を管理者に提案。版の指定があれば完全な公式 ID、なければ sol などの呼び名。",
                {"model": _text(64)}, ["model"],
            ))
        tools.append(_tool(
            "propose_improvement",
            "管理者への改善案。返信の指示は instruction、Bot の機能・コード・スキルの修正は code。理由と変更内容は各1行。",
            {"reason": _text(160), "instruction": _text(240), "kind": {"type": "string", "enum": ["instruction", "code"]}},
            ["reason", "instruction"],
        ))
    return tools + [
        _tool(
            "schedule_task",
            "定期実行を提案する。変更時は job_id を指定。cron は分・時・日・月・曜日の数値5項目。"
            f"既定は {context['timezone']}。指定時刻に結果が必要なら lead_minutes は10程度、開始なら0。",
            {
                "task": _text(800), "cron": _text(100), "job_id": _text(64),
                "timezone": {**_text(64), "default": context["timezone"]},
                "lead_minutes": {"type": "integer", "minimum": 0, "maximum": 1440, "default": 0},
            },
            ["task", "cron"],
        ),
        listing,
        _tool(
            "manage_task", "一覧の ID を指定して定期実行の一時停止、再開、削除を提案する。",
            {"job_id": _text(64), "action": {"type": "string", "enum": ["pause", "resume", "delete"]}},
            ["job_id", "action"],
        ),
    ]


def _validate(name, args, context):
    schema = next((tool["inputSchema"] for tool in _tools(context) if tool["name"] == name), None)
    if schema is None or not isinstance(args, dict):
        raise ValueError("ツール名または引数が不正です。")
    props = schema["properties"]
    if not set(schema["required"]) <= args.keys() <= props.keys():
        raise ValueError("指定された引数に過不足があります。")
    args = {**{key: rule["default"] for key, rule in props.items() if "default" in rule}, **args}
    for key, value in args.items():
        rule = props[key]
        if rule["type"] in ("integer", "number"):
            types = (int,) if rule["type"] == "integer" else (int, float)
            if type(value) not in types or not rule["minimum"] <= value <= rule["maximum"]:
                raise ValueError(f"{key} の範囲または型が不正です。")
        elif rule["type"] == "array":
            if (not isinstance(value, list) or not rule["minItems"] <= len(value) <= rule["maxItems"]
                    or any(item not in rule["items"]["enum"] for item in value) or len(set(value)) != len(value)):
                raise ValueError("一覧の指標 ID を重複なく1〜5個指定してください。")
        elif "enum" in rule:
            if value not in rule["enum"]:
                raise ValueError(f"{key} の値が不正です。")
        elif not isinstance(value, str) or not value.strip() or len(value) > rule["maxLength"]:
            raise ValueError(f"{key} には上限内の空でない文字列を指定してください。")
        elif any(not ch.isprintable() and ch != "　" and not (key in ("task", "body", "appendix") and ch == "\n")
                 for ch in value):
            # 確認画面の文字の順序や表示を変える制御文字は受け付けない。
            raise ValueError(f"{key} に表示できない文字が含まれています。")
    if "job_id" in args and not any(job["id"] == args["job_id"] for job in context["jobs"]):
        raise ValueError("一覧にある定期実行の ID を指定してください。")
    if name == "propose_improvement":
        args["reason"], args["instruction"] = validate_improvement(args["reason"], args["instruction"])
    if name == "plot_metrics":
        series = [context["metrics"][mid] for mid in args["metrics"]]
        if len({(s["unit"], s["count"]) for s in series}) != 1:
            raise ValueError("単位と件数が同じ指標を選んでください。")
        count = series[0]["count"]
        kind = args["kind"]
        if kind == "bar" and count != 1:
            raise ValueError("棒グラフには各系列が1点の指標を選んでください。")
        if kind == "line" and count < 2:
            raise ValueError("折れ線には2点以上が必要です。")
        if kind == "histogram" and (len(series) != 1 or count < 2):
            raise ValueError("ヒストグラムには2点以上の指標を1つ選んでください。")
    if name == "prepare_paper_figure" and re.search(r"[<>`\\]|://|^\s*[.~]*/", args["venue"]):
        raise ValueError("投稿先の名前を平文で指定してください。")
    if name == "schedule_task":
        fields = args["cron"].split()
        if len(fields) != 5 or not all(re.fullmatch(r"[0-9*,/-]+", part) for part in fields):
            raise ValueError("cron は分・時・日・月・曜日の数値5項目で指定してください。")
    return {"name": name, "arguments": args}


def _read_request(path, names, context):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("提案のファイルが不正です。")
        limit = 128 * 1024 if names == ("create_report",) else MAX_BYTES
        data = f.read(limit + 1)
        if len(data) > limit:
            raise ValueError("提案が大きすぎます。")
        item = json.loads(data)
    if not isinstance(item, dict) or set(item) != {"name", "arguments"} or item["name"] not in names:
        raise ValueError("提案の種類が不正です。")
    return _validate(item["name"], item["arguments"], context)


def read_report(directory: Path, context: dict):
    """報告書の失敗で、短い返信や他の提案を失わない。"""
    try:
        return _read_request(directory / "report.json", ("create_report",), context)["arguments"]
    except FileNotFoundError:
        return None
    except (ValueError, OSError, RecursionError):
        log.warning("報告書の指定を読み取れませんでした。")
        return None


def read_requests(directory: Path, context: dict) -> list[dict]:
    """bot が保持する設定と予定一覧で、ファイルの種類、権限、引数を再検査する。"""
    requests = []
    for filename, names in FILES.items():
        try:
            requests.append(_read_request(directory / filename, names, context))
        except FileNotFoundError:
            continue
        except (ValueError, OSError, RecursionError) as exc:
            if filename == "figure.json":
                log.warning("作図の指定が不正なため、図だけ省略しました。")
                continue
            if isinstance(exc, ValueError):
                raise
            raise ValueError("提案を読み取れませんでした。") from exc
    return requests


def _call(directory, context, name, args):
    item = _validate(name, args, context)
    if name == "read_figure_guide":
        return _result(figures.instructions(args["topic"]))
    if name == "view_figure":
        data = context["previews"][args["id"]]
        return {"content": [{"type": "image", "mimeType": "image/png", "data": data}], "isError": False}
    if name == "list_tasks":
        if context is None:
            return _result("定期実行の設定を確認できませんでした。", True)
        return _result(json.dumps(context["jobs"], ensure_ascii=False))
    filename = "report.json" if name == "create_report" else next(f for f, names in FILES.items() if name in names)
    try:
        fd = os.open(directory / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(item, f, ensure_ascii=False)
    except FileExistsError:
        return _result("同じ種類の提案は1回の依頼につき1件までです。先の提案を残しました。", True)
    except OSError:
        return _result("提案を保存できませんでした。", True)
    if name == "create_report":
        return _result("原稿を受け取りました。Bot が要点と添付を届けます。報告書の本文を再掲する必要はありません。")
    if name == "propose_improvement":
        return _result("改善案を用意しました。bot が確認を進め、管理者が採否を決めます。まだ反映されていません。")
    if name == "propose_default_model":
        return _result("既定モデルの候補を受け付けました。利用可否を確認し、管理者が採否を決めます。")
    if name == "propose_experiment":
        return _result("実験案を受け付けました。まだ開始していません。起動と終了検知は Bot が担当します。")
    if name in ("plot_metrics", "attach_figure"):
        return _result("終了報告に添える図の指定を受け付けました。")
    if name == "prepare_paper_figure":
        return _result("論文用の図の指定を受け付けました。")
    return _result("定期実行の案を用意しました。bot が確認を求めます。まだ変更されていません。")


def main():
    os.environ.clear()
    if len(sys.argv) != 2 or not (directory := Path(sys.argv[1])).is_absolute():
        sys.exit("提案の保存先に絶対パスを指定してください。")
    try:
        context = json.loads((directory / "context.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        context = None
    tools = _tools(context)

    def call(name, args):
        return _call(directory, context, name, args)

    serve(lambda request: mcp_response(request, "requests", tools, call))


if __name__ == "__main__":
    main()
