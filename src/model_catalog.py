"""公開モデル一覧と Codex の表示対象から、既存の呼び名ごとに版を選ぶ。

このモジュールは CLI を実行しない。各アカウントでの利用可否は呼出元で別途確認する。
"""

import http.client
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger(__name__)
OPENAI = "https://developers.openai.com/api/docs/models"
CLAUDE = "https://platform.claude.com/docs/en/models/overview"
CACHE_TTL = 24 * 60 * 60
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def _version(model_id):
    """既知の系統と数値の版だけを認める。古い Claude ID の末尾は発行日。"""
    if not isinstance(model_id, str):
        return None
    if m := re.fullmatch(r"gpt-([1-9][0-9]?)(?:\.([0-9]{1,2}))?-(astra|sol|luna|terra)", model_id):
        return m[3], (int(m[1]), int(m[2] or 0), 0)
    if m := re.fullmatch(r"claude-(opus|haiku|sonnet)-([1-9][0-9]?)(?:-([0-9]{1,2}))?(?:-([0-9]{8}))?", model_id):
        return m[1], (int(m[2]), int(m[3] or 0), int(m[4] or 0))
    return None


def family(model_id) -> str | None:
    """既知のモデル ID に対応する呼び名。可変エイリアスは対象外。"""
    version = _version(model_id)
    return version[0] if version else None


def normalize_name(name: str) -> str:
    """版付きの表示名だけを固定 ID に直す。版の桁を保ち、別の系統には移さない。"""
    name = name.strip().lower()
    parts = re.split(r"\s+|-", name)
    prefix = next((part for part in parts[:2] if part in ("gpt", "claude")), None)
    if prefix:
        parts.remove(prefix)
    if len(parts) != 2:
        return name
    alias, number = parts if parts[0].isalpha() else parts[::-1]
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", number):
        for model_id in (f"gpt-{number}-{alias}", f"claude-{alias}-{number.replace('.', '-')}"):
            if (not prefix or model_id.startswith(prefix + "-")) and family(model_id):
                return model_id
    return name


def resolve_registered(value, models):
    """呼び名はそのまま、登録済みの版指定は完全な ID で返す。"""
    if not isinstance(value, str):
        return None
    name = normalize_name(value)
    if name in models or models.get(family(name), {}).get("id") == name:
        return name


def model_spec(name, models):
    """保存済みの固定版は、呼び名の参照先が変わっても同じ CLI と ID で使う。"""
    if name in models:
        return models[name]
    return {"provider": models[family(name)]["provider"], "id": name, "label": name}


def is_newer(candidate_id, current_id):
    """同じ系統の更新、または Claude Code の可変エイリアスから固定版への変更か。"""
    candidate = _version(candidate_id)
    if not candidate:
        return False
    alias, number = candidate
    if candidate_id.startswith("claude-") and current_id == alias:
        return True
    current = _version(current_id)
    return current is not None and current[0] == alias and current[1] < number


def _visible(path, now):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 8_000_000:
            return set()
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            return set()
        fetched = datetime.fromisoformat(data["fetched_at"])
        if not fetched.tzinfo or not 0 <= now - fetched.timestamp() <= CACHE_TTL:
            return set()
        return {m["slug"] for m in data["models"]
                if isinstance(m, dict) and m.get("visibility") == "list" and isinstance(m.get("slug"), str)}
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return set()


def _catalog(url):
    # 取得先は固定。キャッシュや利用者の入力を URL に足さず、リダイレクトにも従わない。
    target = urlsplit(url)
    connection = http.client.HTTPSConnection(target.hostname, timeout=10)
    try:
        connection.request("GET", target.path + ".md", headers={"User-Agent": "research-agent"})
        response = connection.getresponse()
        if response.status == 200:
            data = response.read(1_000_001)
            if len(data) <= 1_000_000:
                return data.decode("utf-8").replace("\r\n", "\n")
    except (OSError, http.client.HTTPException, UnicodeError):
        pass
    finally:
        connection.close()
    log.warning("モデル一覧を取得できませんでした。%s", target.hostname)
    return ""


def _section(markdown, title):
    """旧版、別プラットフォーム用の ID、非推奨モデルの節を候補に含めない。"""
    section = re.split(rf"^## {title}[ \t]*$", markdown, maxsplit=1, flags=re.M)
    return re.split(r"^##? ", section[1], maxsplit=1, flags=re.M)[0] if len(section) == 2 else ""


def discover(*, provider=None, cache_path=None, now=None) -> dict[str, dict[str, str]]:
    """手動の提案では指定の提供元だけ、定期確認では両方の公式一覧を調べる。"""
    result = {}

    def consider(model_id, provider, url):
        if alias := family(model_id):
            if alias not in result or is_newer(model_id, result[alias]["id"]):
                result[alias] = {"provider": provider, "id": model_id, "url": url}

    if provider in (None, "codex"):
        if cache_path is None:
            cache_path = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "models_cache.json"
        visible = _visible(Path(cache_path), time.time() if now is None else now)
        if visible:
            featured = _section(_catalog(OPENAI), "Featured models")
            for model_id in re.findall(r"^- \[GPT-[^\]\n]+\]\(/api/docs/models/(gpt-[a-z0-9.-]+?)\.md\)", featured, re.M):
                if model_id in visible:
                    consider(model_id, "codex", f"{OPENAI}/{model_id}")

    if provider in (None, "claude"):
        latest = _section(_catalog(CLAUDE), "Latest models")
        for line in latest.splitlines():
            if line.startswith("| Claude API ID |"):
                for model_id in re.findall(r"`(claude-[a-z0-9-]+)`", line):
                    consider(model_id, "claude", f"{CLAUDE}#latest-models")
    return result
