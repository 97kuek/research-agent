"""Bot と CLI のフックが共用する指示。フック側では Bot の環境設定を読み込まない。"""

import tomllib
from pathlib import Path

# wheel はパッケージの中に、チェックアウトではリポジトリ直下に .agents がある。
AGENTS_DIR = Path(__file__).resolve().with_name(".agents")
if not AGENTS_DIR.is_dir():
    AGENTS_DIR = AGENTS_DIR.parent.parent / ".agents"
PROFILES_DIR = AGENTS_DIR / "profiles"


def _templates():
    return tomllib.loads((PROFILES_DIR / "turns.toml").read_text())


def render(name, **values):
    """依頼者の文や操作内容をそのまま差し込む。"""
    return _templates()[name].format(**values)


def interactive(context):
    """この対話で使える機能だけを案内する。予定の内容や利用者の入力は展開しない。"""
    hints = _templates()["interactive"]
    parts = [hints["schedule"]]
    if context["experiments"]:
        parts.append(hints["experiment"])
        if context["paper"]:
            parts.append(hints["paper_figure"])
    if context["improvements"]:
        parts.append(hints["improvement"])
        if context["experiments"]:
            parts.append(hints["default_model"])
    return "\n".join(parts)
