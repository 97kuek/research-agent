"""Bot と CLI のフックが共用する指示。フック側では Bot の環境設定を読み込まない。"""

import json
import tomllib
from pathlib import Path

# wheel はパッケージの中に、チェックアウトではリポジトリ直下に .agents がある。
AGENTS_DIR = Path(__file__).resolve().with_name(".agents")
if not AGENTS_DIR.is_dir():
    AGENTS_DIR = AGENTS_DIR.parent.parent / ".agents"
PROFILES_DIR = AGENTS_DIR / "profiles"


def skill_text(path):
    """モデルが読む本文から、スキルを探すためのメタデータを除く。"""
    text = path.read_text(encoding="utf-8")
    return text.split("---\n", 2)[2].strip() if text.startswith("---\n") else text


def _templates():
    return tomllib.loads((PROFILES_DIR / "turns.toml").read_text())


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
    templates = _templates()
    hint = ""
    if context.get("candidates"):
        record["図の候補"] = context["candidates"]
        hint = "\n" + templates["figure_candidates"]
    record["出力の末尾"] = tail
    return templates["experiment_result"].format(
        figure_hint=hint, failure_hint="\n" + templates["experiment_failure"] if code != 0 else "",
        followup=templates["followup"] if context.get("experiments") else templates["no_start"],
        record=json.dumps(record, ensure_ascii=False),
    )


def interactive(context):
    """この対話で使える機能だけを案内する。予定の内容や利用者の入力は展開しない。"""
    hints = _templates()["interactive"]
    state = "メンション時のみ" if context.get("mentions_only") else "有効"
    parts = [hints["watch"].format(state=state), hints["schedule"]]
    if context.get("weekly_report"):
        parts.append(hints["weekly_report"])
    if context["research"]:
        parts.append(hints["research"])
        parts.append(hints["experiment"] if context["experiments"] else render("no_start"))
        if context["paper"]:
            parts.append(hints["paper_figure"])
    if "notion" in context:
        if context.get("notion_search"):
            parts.extend([hints["notion"], render("notion")])
        else:
            parts.append("Notion を使う依頼では manage_notion で本人に初回設定を案内する。")
    if context["improvements"]:
        parts.append(hints["improvement"])
        if context.get("default_model"):
            parts.append(hints["default_model"])
    return "\n".join(parts)
