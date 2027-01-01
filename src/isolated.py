"""定期実行や実験報告を新しい会話で開始する。案内と棚卸しは作業場も分ける。"""

import tempfile
from contextlib import nullcontext
from pathlib import Path

from . import claude, codex, config, model_catalog, profiles, request_tools


def run_once(prompt, model, profile, usage, env):
    """会話を引き継がずに1回だけ実行する。失敗時の扱いは依頼元が決める。"""
    spec = model_catalog.model_spec(model, config.MODELS)
    runner = codex.run_codex if spec["provider"] == "codex" else claude.run_claude
    usage.start_attempt()
    return runner(prompt, None, spec["id"], profile, usage.on_event, env)


def run(model, usage, prompt, payload, parse, *, read_metrics=None):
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
                text, _, failed = run_once(payload, model, profile, usage, env)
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
