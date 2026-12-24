"""ターンを進めるための入力と、実行中に加わる文脈。"""

from dataclasses import dataclass, field, replace

from ..domain.models import Model
from ..domain.profile import Profile
from ..domain.review import Review
from ..domain.sessions import Session
from .trace import Trace
from .usage import RunUsage


@dataclass(kw_only=True)
class Request:
    channel: str
    thread_ts: str
    ts: str
    user: str | None
    prompt: str
    model: str
    target: Model
    profile: Profile
    resumed: bool
    received_at: float
    reaction_ts: str | None
    thread_reply: bool
    trace: Trace
    approval: str | None = None
    lookups: dict = field(default_factory=dict)
    session: Session = field(default_factory=Session)
    renew_session: bool = False
    history: str = ""
    history_since: str | None = None
    notes: dict[str, str] | None = None
    experiment_ts: str | None = None
    report_key: str | None = None
    report_verified: bool = False
    runs: list[RunUsage] = field(default_factory=list)
    review: Review | None = None
    proposals: dict[str, str] = field(default_factory=dict)
    schedule_approval: str | None = None
    reply_attachment: tuple[str, str] | list[dict] | None = None  # 添付ファイルまたは表示ブロック

    @property
    def report(self) -> bool:
        return self.profile.role == "report"

    @property
    def key(self) -> str:
        return f"{self.channel}:{self.thread_ts}"

    def add_prompt(self, text: str) -> None:
        self.prompt += "\n\n" + text

    def add_instructions(self, text: str) -> None:
        self.profile = replace(self.profile, prompt=self.profile.prompt + "\n\n" + text)
