"""ターンを進めるための入力と、実行中に加わる文脈。"""

from dataclasses import dataclass, field, replace

from ..domain.models import Model
from ..domain.profile import Profile
from ..domain.review import Review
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
    reporter: Model
    profile: Profile
    resumed: bool
    received_at: float
    reaction_ts: str | None
    search_history: bool
    cancel_plan_completion: bool
    thread_reply: bool
    report: bool
    trace: Trace
    approval: str | None = None
    renew_session: bool = False
    history: str = ""
    notes: dict[str, str] | None = None
    experiment_ts: str | None = None
    report_key: str | None = None
    runs: list[RunUsage] = field(default_factory=list)
    review: Review | None = None
    proposals: dict[str, str] = field(default_factory=dict)
    reply_file: tuple[str, str] | None = None  # サーバーで生成した添付のファイル名と本文

    @property
    def key(self) -> str:
        return f"{self.channel}:{self.thread_ts}"

    def add_prompt(self, text: str) -> None:
        self.prompt += "\n\n" + text

    def add_instructions(self, text: str) -> None:
        self.profile = replace(self.profile, prompt=self.profile.prompt + "\n\n" + text)
