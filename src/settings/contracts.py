"""assistant と CLI フックで共有するファイル名・環境変数。認証の初期化から独立させる。"""

from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parents[1]
# editable では src/、通常の wheel では従来の research_agent/ から運用ファイルを探す。
ROOT_DIR = PACKAGE_DIR.parent if PACKAGE_DIR.name == "src" else PACKAGE_DIR.parents[1]
AGENTS_DIR = ROOT_DIR / ".agents"
# wheel では .agents/prompts/ の指示をパッケージ内に収録する。
PROMPTS_DIR = PACKAGE_DIR / "prompts"
if not PROMPTS_DIR.is_dir():
    PROMPTS_DIR = AGENTS_DIR / "prompts"
LAB_SEMINAR_TEMPLATE = AGENTS_DIR / "skills" / "seminar-slides" / "lab-seminar.html"
# 実験の監視フォルダを CLI に渡す環境変数、実験を包むラッパー、新しいスレッドの依頼と台帳のファイル名（experiments.py）
EXPERIMENT_DIR_ENV = "AGENT_EXPERIMENT_DIR"
EXPERIMENT_WRAPPER = ROOT_DIR / "bin" / "agent-experiment"
NEW_THREAD_FILE = "new_thread.json"
LEDGER_FILE = "EXPERIMENTS.md"
# 実験の報告のターンで、作業役が報告役への材料を書くファイル（監視フォルダに置くので、outbox の添付には混ざらない）
REPORT_MATERIALS_FILE = "report.md"
PLAN_MIN_STEPS = 3
