"""ターンが利用する作業場・指示・モデルの設定。"""

import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .models import DEFAULT_EFFORT, Model

# CLI に渡す添付の保存先と MIME タイプ。
Attachment = tuple[Path, str]


@dataclass
class Profile:
    name: str
    prompt: str  # 両方の CLI に渡す共通の指示
    settings: str  # claude --settings に渡す JSON
    work_dir: Path
    guard: bool = False
    model: str | None = None
    effort: str = DEFAULT_EFFORT
    outbox: Path | None = None
    attachments: tuple[Attachment, ...] = ()
    attachment_access: tuple[Path, ...] = ()  # 読み返せる添付。CLI へ新たに渡すのは attachments のみ
    guard_file: Path | None = None
    memory_file: Path | None = None
    research_history: bool = False
    target: Model | None = None
    builtin_tools: tuple[str, ...] | None = None
    toolset: str = "auto"
    research_owner: str | None = None
    auto_review: bool = False
    operations: bool = False

    @property
    def is_research(self) -> bool:
        return self.name == "research" and self.guard_file is not None and self.builtin_tools is None

    def toolset_for(self, *, report: bool) -> str:
        """研究用の作業役は、実験の報告を準備する時だけ外部調査を省く。"""
        if not self.is_research:
            return "current"
        if self.toolset == "auto":
            return "local" if report else "current"
        return self.toolset


def normalize(name):
    # 全角・半角や大文字・小文字の違いで一致しなくならないようにそろえる
    return unicodedata.normalize("NFKC", name).lower()


def select_entry(names, entries):
    """Slack が返した名前のいずれかと一致する設定を選ぶ。"""
    return next((entry for channel, entry in entries if normalize(channel) in names), None)
