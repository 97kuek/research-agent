"""研究チャンネルの会話と実験を扱う Slack Bot。"""

from pathlib import Path

# wheel はパッケージの中に、チェックアウトではリポジトリ直下に .agents がある。
AGENTS_DIR = Path(__file__).resolve().with_name(".agents")
PACKAGED = AGENTS_DIR.is_dir()
if not PACKAGED:
    AGENTS_DIR = AGENTS_DIR.parent.parent / ".agents"
