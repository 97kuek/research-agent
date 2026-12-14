"""1 回のモデル実行で CLI が報告した使用量。入力・出力・キャッシュは互いに重ならない。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Tokens:
    input: int
    output: int
    cache: int


@dataclass
class RunUsage:
    model: str
    effort: str | None
    tokens: Tokens | None = None
    started: bool = False

    def observe(self, event: dict) -> None:
        self.started = True
        if name := event.get("model_name"):
            self.model = name
        if event.get("type") == "usage":
            self.tokens = event["tokens"]
