"""初回案内と夜間の棚卸しを、会話の履歴や研究フォルダから切り離して1回だけ実行する。"""

import tempfile
from contextlib import nullcontext
from pathlib import Path

from . import profiles, request_tools


def run(client, run_turn, channel, model, usage, prompt, payload, parse, *, thread=None, read_metrics=None):
    """返答の検査までを1件として記録する。公開できない返答は parse が None を返す。"""
    name = "onboarding" if usage.task == "onboarding" else "nightly-review"
    env = {"AGENT_THREAD": usage.key}
    result = None
    try:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            profile = profiles.Profile(name, prompt, "{}", work_dir=root, effort=usage.effort, transient=True)
            reader = nullcontext()
            if read_metrics is not None:
                context = {"nightly_metrics": True}
                request_tools.write_context(root, context)
                profile.request_dir = root
                reader = request_tools.serve_reader(root, context, env, read_metrics)
            with reader:
                text, _, failed = run_turn(client, channel, thread, payload, None, model, profile, usage, env, 0)
        if failed:
            raise RuntimeError
        result = parse(text)
        return result
    except Exception as exc:
        if not usage.failure:
            usage.failed(exc)
        raise
    finally:
        usage.finish(result is None)
