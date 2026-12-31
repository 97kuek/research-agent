"""Bot と CLI のフックが共用する指示。フック側では Bot の環境設定を読み込まない。"""

import json
import tomllib
from functools import lru_cache
from pathlib import Path

# wheel はパッケージの中に、チェックアウトではリポジトリ直下に .agents がある。
AGENTS_DIR = Path(__file__).resolve().with_name(".agents")
PACKAGED = AGENTS_DIR.is_dir()
if not PACKAGED:
    AGENTS_DIR = AGENTS_DIR.parent.parent / ".agents"
PROFILES_DIR = AGENTS_DIR / "profiles"


# 内容が同じ間だけ解析結果を使う。テンプレートの修正は次の読み出しで反映する。
_parse_templates = lru_cache(maxsize=1)(tomllib.loads)


def _templates():
    return _parse_templates((PROFILES_DIR / "turns.toml").read_text())


def render(name, **values):
    """依頼者の文や操作内容をそのまま差し込む。"""
    return _templates()[name].format(**values)


def experiment_result(run, code, tail, context, *, research=None):
    """ログやファイル名に改行があっても、資料は指示の後の一つの JSON に収める。"""
    record = {"実験名": run["title"], "コマンド": run["command"], "終了コード": code}
    if research:
        record["研究全体の資料"] = research
    if run.get("question"):
        record["確かめたいこと"] = run["question"]
    if code == 0 and "started" in run and "ended" in run and run["ended"] > run["started"]:
        record["実測所要時間（秒）"] = round(run["ended"] - run["started"], 3)
    if code != 0 and run.get("output_variables"):
        record["起動時に設定した出力先の環境変数"] = run["output_variables"]
    if context.get("metrics"):
        record["測定値の要約"] = context["metrics"]
    if context.get("candidates"):
        record["図の候補"] = context["candidates"]
    record["出力の末尾"] = tail
    templates = _templates()
    return templates["experiment_result"].format(
        failure_hint="\n" + templates["experiment_failure"] if code != 0 else "",
        followup=templates["followup"] if context.get("experiments") else templates["no_start"],
        record=json.dumps(record, ensure_ascii=False),
    )


def interactive(context):
    """この対話で使える機能だけを案内する。予定の内容や利用者の入力は展開しない。"""
    from . import skills

    templates = _templates()
    hints = templates["interactive"]
    state = "メンション時のみ" if context.get("mentions_only") else "有効"
    parts = [hints["watch"].format(state=state), hints["schedule"]]
    parts.extend(hints[key] for key in ("activity", "memory", "weekly_report") if context.get(key))
    if context["research"]:
        parts.append(hints["research"])
        parts.append(hints["experiment"] if context["experiments"] else templates["no_start"])
        if context["paper"]:
            parts.append(hints["paper_figure"])
    if "notion_search" in context:
        if context.get("notion_search"):
            parts.append(hints["notion"])
        else:
            parts.append("Notion の接続状況は manage_notion で確認し、設定を頼まれたら setup=true を使う。")
    if context["improvements"]:
        parts.append(hints["improvement"])
        if context.get("default_model"):
            parts.append(hints["default_model"])
    return "\n".join(parts) + skills.instructions(context)
