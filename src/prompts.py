"""Bot と CLI のフックが共用する指示。フック側では Bot の環境設定を読み込まない。"""

import hashlib
import json
import tomllib
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache

from . import AGENTS_DIR

PROFILES_DIR = AGENTS_DIR / "profiles"
_versions = ContextVar("prompt_versions", default=None)


@contextmanager
def track(target=None):
    """依頼ごとに、組み立てに使った固定指示だけを記録する。"""
    token = _versions.set({} if target is None else target)
    try:
        yield
    finally:
        _versions.reset(token)


def versions():
    """同じ依頼の再試行や追記も、最初の実行と同じ記録に残す。"""
    current = _versions.get()
    return current if current is not None else {}


def _record(name, source, target=None):
    if target is None:
        target = _versions.get()
    if target is not None:
        target[name] = hashlib.sha256(source.encode()).hexdigest()[:16]
    return source


def read(path, *, target=None):
    """作業場のパスや独自プロファイル名を記録せず、展開前のファイルを識別する。"""
    name = path.name
    if path.parent.name == "research":
        name = "research/" + name
    elif name == "prompt.md":
        name = "profile/prompt.md"
    return _record(name, path.read_text(), target)


def record_approved(active):
    """Slack の承認済みの指示は、適用順に並べた変更 ID の組で識別する。"""
    if active:
        _record("approved", "\n".join(active))


def nightly_rules(rules):
    return _record("nightly", json.dumps(rules, ensure_ascii=False))


# 内容が同じ間だけ解析結果を使う。テンプレートの修正は次の読み出しで反映する。
_parse_templates = lru_cache(maxsize=1)(tomllib.loads)


def _templates():
    return _parse_templates((PROFILES_DIR / "turns.toml").read_text())


def _template(templates, name):
    source = templates
    for part in name.split("."):
        source = source[part]
    return _record("turns.toml#" + name, source)


def render(name, **values):
    """依頼者の文や操作内容をそのまま差し込む。"""
    return _template(_templates(), name).format(**values)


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
    return _template(templates, "experiment_result").format(
        failure_hint="\n" + _template(templates, "experiment_failure") if code != 0 else "",
        followup=_template(templates, "followup" if context.get("experiments") else "no_start"),
        record=json.dumps(record, ensure_ascii=False),
    )


def interactive(context):
    """この対話で使える機能だけを案内する。予定の内容や利用者の入力は展開しない。"""
    from . import skills

    templates = _templates()

    def hint(name):
        return _template(templates, "interactive." + name)

    state = "メンション時のみ" if context.get("mentions_only") else "有効"
    parts = [hint("watch").format(state=state), hint("schedule")]
    parts.extend(hint(key) for key in ("activity", "memory", "weekly_report") if context.get(key))
    if context["research"]:
        parts.append(hint("research"))
        parts.append(hint("experiment") if context["experiments"] else _template(templates, "no_start"))
    if context.get("notion_search"):
        parts.append(hint("notion"))
    if context["improvements"]:
        parts.append(hint("improvement"))
    return "\n".join(parts) + skills.instructions(context)
