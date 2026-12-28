"""Bot と CLI のフックが共用する指示。フック側では Bot の環境設定を読み込まない。"""

import tomllib
from pathlib import Path

# wheel はパッケージの中に、チェックアウトではリポジトリ直下に .agents がある。
AGENTS_DIR = Path(__file__).resolve().with_name(".agents")
if not AGENTS_DIR.is_dir():
    AGENTS_DIR = AGENTS_DIR.parent.parent / ".agents"
PROFILES_DIR = AGENTS_DIR / "profiles"


def render(name, **values):
    """必要な場面だけ読み込み、依頼者の文や操作内容をそのまま差し込む。"""
    templates = tomllib.loads((PROFILES_DIR / "turns.toml").read_text())
    return templates[name].format(**values)
