"""Slack の本人が指定したスキル別のモデルとエフォートを、研究をまたいで使う。"""

import re

from . import config, memory, model_catalog, skills, threadstate


def _key(owner):
    team = memory.workspace_id()
    if (isinstance(team, str) and re.fullmatch(r"T[A-Z0-9]+", team)
            and isinstance(owner, str) and re.fullmatch(r"[UW][A-Z0-9]+", owner)):
        return f"_skill_models:{team}:{owner}"


def _visible(state, context):
    """利用範囲が変わったスキルや登録を外れたモデルは実行に渡さない。"""
    settings = state.get("settings", {})
    if not settings:
        return {}
    return {name: choice for name, _, _ in skills.catalog(context)
            if isinstance(choice := settings.get(name), dict)
            and isinstance(choice.get("model"), str) and choice["model"] in config.MODELS
            and choice.get("effort") in config.EFFORTS}


def get(owner, context):
    key = _key(owner)
    return _visible(threadstate.get(key), context) if key else {}


def library(context):
    """設定できる一覧と、その場で実行できる範囲を分ける。"""
    return {"skill_library": True, "admin": bool(context.get("admin"))}


def configure(context, owner, model, effort):
    """開始時に本人の設定を確定する。同じ条件なら、会話中のモデルでそのまま処理する。"""
    key = _key(owner)
    if not key:
        return
    if context.get("activity") and (context.get("research") or context.get("admin")):
        context["skill_options"] = [name for name, _, _ in skills.catalog(library(context))]
    choices = _visible(threadstate.get(key), context)
    routes = {name: choice for name, choice in choices.items()
              if config.MODELS[choice["model"]]["id"] != config.MODELS[model]["id"] or choice["effort"] != effort}
    if routes:
        context["skill_models"] = routes
        context["local_skills"] = sorted(choices.keys() - routes.keys())


def _model(value):
    name = model_catalog.normalize_name(value)
    if name in config.MODELS:
        return name
    # 呼び名だけが登録されている版も、その完全な ID で指定できる。
    return next((alias for alias, model in config.MODELS.items() if model["id"] == name), None)


def manage(owner, args, context):
    """本人とワークスペースは Bot 側で確定し、設定の変更は1スキルずつ保存する。"""
    key = _key(owner)
    if not key:
        raise ValueError("Slack のワークスペースと依頼者を確認できません。")
    action = args.get("action")
    if action == "list":
        return get(owner, context)
    skill = args.get("skill")
    if not isinstance(skill, str) or skill not in {name for name, _, _ in skills.catalog(context)}:
        raise ValueError("この依頼で使えるスキルを選んでください。")
    with threadstate.edit(key) as state:
        settings = state.setdefault("settings", {})
        if action == "reset":
            settings.pop(skill, None)
        elif action == "set" and ("model" in args or "effort" in args):
            previous = settings.get(skill, {})
            model = args.get("model", previous.get("model"))
            effort = args.get("effort", previous.get("effort", config.DEFAULT_EFFORT))
            selected = _model(model) if isinstance(model, str) else None
            if not selected or not isinstance(effort, str) or effort.lower() not in config.EFFORTS:
                raise ValueError("登録済みのモデル名とエフォートを確認してください。初回はモデル名が必要です。")
            settings[skill] = {"model": selected, "effort": effort.lower()}
        else:
            raise ValueError("スキルのモデルを一覧で確認するか、変更または解除する内容を指定してください。")
    return _visible(state, context)
