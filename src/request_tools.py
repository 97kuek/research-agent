"""対話 1 回分の提案を受け取る MCP。宛先の決定、権限確認と実行は Bot が行う。"""

import json
import os
import re
import stat
import sys
from pathlib import Path

from .guarded_shell import _result, mcp_response, serve
from .improvements import validate_improvement

NAMES = ("propose_experiment", "propose_default_model", "propose_improvement", "schedule_task", "list_tasks", "manage_task")
FILES = {"experiment.json": ("propose_experiment",), "improvement.json": ("propose_improvement",),
         "model.json": ("propose_default_model",),
         "schedule.json": ("schedule_task", "manage_task")}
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


def _tools(context):
    listing = _tool("list_tasks", "この利用者の定期実行の一覧と ID を確認する。", {}, [])
    if context is None:
        return [listing]
    tools = []
    if context.get("experiments"):
        tools.append(_tool(
            "propose_experiment",
            "実験の開始を本人に提案。title は何を試すかが伝わる短く平易な実験名。先頭の▶︎はBotが付ける。"
            "command は作業場の python ファイル.py または python -m モジュール と引数。"
            "GPU は物理番号を1つ、CPU は -1。Bot が空きを再確認して開始し、終了後に結果を届ける。",
            {"title": _text(50), "command": _text(1000), "gpu_index": {"type": "integer", "minimum": -1, "maximum": 999}},
            ["title", "command", "gpu_index"],
        ))
    if context.get("report"):
        return tools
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
        if rule["type"] == "integer":
            if type(value) is not int or not rule["minimum"] <= value <= rule["maximum"]:
                raise ValueError(f"{key} の範囲または型が不正です。")
        elif "enum" in rule:
            if value not in rule["enum"]:
                raise ValueError(f"{key} の値が不正です。")
        elif not isinstance(value, str) or not value.strip() or len(value) > rule["maxLength"]:
            raise ValueError(f"{key} には上限内の空でない文字列を指定してください。")
        elif any(not ch.isprintable() and ch != "　" and not (key == "task" and ch == "\n") for ch in value):
            # 確認画面の文字の順序や表示を変える制御文字は受け付けない。
            raise ValueError(f"{key} に表示できない文字が含まれています。")
    if "job_id" in args and not any(job["id"] == args["job_id"] for job in context["jobs"]):
        raise ValueError("一覧にある定期実行の ID を指定してください。")
    if name == "propose_improvement":
        args["reason"], args["instruction"] = validate_improvement(args["reason"], args["instruction"])
    if name == "schedule_task":
        fields = args["cron"].split()
        if len(fields) != 5 or not all(re.fullmatch(r"[0-9*,/-]+", part) for part in fields):
            raise ValueError("cron は分・時・日・月・曜日の数値5項目で指定してください。")
    return {"name": name, "arguments": args}


def read_requests(directory: Path, context: dict) -> list[dict]:
    """bot が保持する設定と予定一覧で、ファイルの種類、権限、引数を再検査する。"""
    requests = []
    for filename, names in FILES.items():
        try:
            fd = os.open(directory / filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as f:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("提案のファイルが不正です。")
                data = f.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise ValueError("提案が大きすぎます。")
                item = json.loads(data)
        except FileNotFoundError:
            continue
        except (OSError, RecursionError) as exc:
            raise ValueError("提案を読み取れませんでした。") from exc
        if not isinstance(item, dict) or set(item) != {"name", "arguments"} or item["name"] not in names:
            raise ValueError("提案の種類が不正です。")
        requests.append(_validate(item["name"], item["arguments"], context))
    return requests


def _call(directory, context, name, args):
    item = _validate(name, args, context)
    if name == "list_tasks":
        if context is None:
            return _result("定期実行の設定を確認できませんでした。", True)
        return _result(json.dumps(context["jobs"], ensure_ascii=False))
    filename = next(filename for filename, names in FILES.items() if name in names)
    try:
        fd = os.open(directory / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(item, f, ensure_ascii=False)
    except FileExistsError:
        return _result("同じ種類の提案は1回の依頼につき1件までです。先の提案を残しました。", True)
    except OSError:
        return _result("提案を保存できませんでした。", True)
    if name == "propose_improvement":
        return _result("改善案を用意しました。bot が確認を進め、管理者が採否を決めます。まだ反映されていません。")
    if name == "propose_default_model":
        return _result("既定モデルの候補を受け付けました。利用可否を確認し、管理者が採否を決めます。")
    if name == "propose_experiment":
        return _result("実験案を受け付けました。まだ開始していません。起動と終了検知は Bot が担当します。")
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
