"""Dynamic model catalog discovery and latest-model auto-resolution for Claude & Codex."""

from __future__ import annotations

import glob
import json
import os
import re
from pathlib import Path
from typing import Any

CLAUDE_CATALOG_DIR = Path.home() / ".claude" / "cache" / "model-catalog"
CODEX_MODELS_CACHE = Path.home() / ".codex" / "models_cache.json"

FALLBACK_ROLE_MODELS: dict[str, str] = {
    "claude_standard": "sonnet",
    "claude_hard": "opus",
    "codex_standard": "gpt-6.2-sol",
    "codex_oracle": "gpt-6.2-astra",
}

AUTO_TOKENS = {"", "auto", "latest"}

_CLAUDE_VER_RE = re.compile(r"-(\d+)(?:-(\d{1,2}))?(?:-(\d{8}))?$")
_CODEX_VER_RE = re.compile(r"gpt-(\d+)(?:\.(\d+))?", re.IGNORECASE)


def extract_version_tuple(model_id: str) -> tuple[int, int, int]:
    """Extract comparable (major, minor, date_or_patch) version tuple from a model ID."""
    m_codex = _CODEX_VER_RE.search(model_id)
    if m_codex:
        major = int(m_codex.group(1))
        minor = int(m_codex.group(2) or 0)
        return (major, minor, 0)

    m_claude = _CLAUDE_VER_RE.search(model_id)
    if m_claude:
        major = int(m_claude.group(1))
        minor = int(m_claude.group(2) or 0)
        date_tag = int(m_claude.group(3) or 0)
        return (major, minor, date_tag)

    return (0, 0, 0)


def discover_claude_models(include_hidden: bool = False) -> dict[str, Any]:
    """Read Claude Code's local model catalog cache."""
    if not CLAUDE_CATALOG_DIR.exists():
        return {"source": "fallback", "count": 0, "models": []}

    candidates = [
        p
        for p in glob.glob(str(CLAUDE_CATALOG_DIR / "*-cc.json"))
        if not p.endswith(".badges.json")
    ]
    if not candidates:
        candidates = glob.glob(str(CLAUDE_CATALOG_DIR / "*-ccd.json"))
    if not candidates:
        return {"source": "fallback", "count": 0, "models": []}

    latest_file = max(candidates, key=os.path.getmtime)
    try:
        raw = json.loads(Path(latest_file).read_text(encoding="utf-8"))
        raw_models = raw.get("catalog", {}).get("config", {}).get("models", [])
    except (json.JSONDecodeError, OSError, AttributeError):
        return {"source": "fallback", "count": 0, "models": []}

    models: list[dict[str, Any]] = []
    for item in raw_models:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        section = str(item.get("section") or "main")
        if not include_hidden and section != "main":
            continue
        models.append(
            {
                "id": str(item["id"]),
                "name": str(item.get("name") or item["id"]),
                "short_name": str(item.get("short_name") or ""),
                "section": section,
                "description": str(item.get("description") or ""),
            }
        )

    return {
        "source": "claude_catalog",
        "catalog_file": latest_file,
        "count": len(models),
        "models": models,
    }


def discover_codex_models(include_hidden: bool = False) -> dict[str, Any]:
    """Read Codex CLI's local models_cache.json."""
    if not CODEX_MODELS_CACHE.exists():
        return {"source": "fallback", "count": 0, "models": []}

    try:
        raw = json.loads(CODEX_MODELS_CACHE.read_text(encoding="utf-8"))
        raw_models = raw.get("models", []) if isinstance(raw, dict) else []
    except (json.JSONDecodeError, OSError):
        return {"source": "fallback", "count": 0, "models": []}

    models: list[dict[str, Any]] = []
    for item in raw_models:
        if not isinstance(item, dict) or not item.get("slug"):
            continue
        vis = str(item.get("visibility") or "list")
        if not include_hidden and vis != "list":
            continue
        models.append(
            {
                "slug": str(item["slug"]),
                "visibility": vis,
                "priority": int(item.get("priority", 999)),
                "default_reasoning_level": str(item.get("default_reasoning_level") or ""),
            }
        )

    models.sort(key=lambda m: (m["priority"], m["slug"]))
    return {
        "source": "codex_cache",
        "catalog_file": str(CODEX_MODELS_CACHE),
        "count": len(models),
        "models": models,
    }


def _pick_latest_claude(models: list[dict[str, Any]], family: str, fallback: str) -> str:
    fam = family.lower()
    matches = [m for m in models if fam in m["id"].lower()]
    if not matches:
        return fallback
    matches.sort(
        key=lambda m: (
            1 if m.get("section") == "main" else 0,
            extract_version_tuple(m["id"]),
        ),
        reverse=True,
    )
    return matches[0]["id"]


def _pick_latest_codex(models: list[dict[str, Any]], family: str, fallback: str) -> str:
    visible = [m for m in models if m.get("visibility") == "list"]
    pool = visible or models
    if not pool:
        return fallback

    fam = family.lower()
    matches = [m for m in pool if fam in m["slug"].lower()]
    if not matches and fam == "sol":
        matches = [m for m in pool if "astra" not in m["slug"].lower()]
    if not matches:
        return fallback

    matches.sort(
        key=lambda m: (
            extract_version_tuple(m["slug"]),
            -int(m.get("priority", 999)),
        ),
        reverse=True,
    )
    return matches[0]["slug"]


def resolve_latest_models() -> dict[str, str]:
    """Resolve the latest available model ID for each of the 4 executor roles."""
    claude_all = discover_claude_models(include_hidden=True)["models"]
    codex_all = discover_codex_models(include_hidden=True)["models"]
    return {
        "claude_standard": _pick_latest_claude(
            claude_all, "sonnet", FALLBACK_ROLE_MODELS["claude_standard"]
        ),
        "claude_hard": _pick_latest_claude(
            claude_all, "opus", FALLBACK_ROLE_MODELS["claude_hard"]
        ),
        "codex_standard": _pick_latest_codex(
            codex_all, "sol", FALLBACK_ROLE_MODELS["codex_standard"]
        ),
        "codex_oracle": _pick_latest_codex(
            codex_all, "astra", FALLBACK_ROLE_MODELS["codex_oracle"]
        ),
    }


def resolve_role_models(configured_models: dict[str, Any] | None = None) -> dict[str, str]:
    """Use latest discovered models for roles set to 'auto'/'latest'/empty; honor explicit pins."""
    cfg = configured_models or {}
    needs_auto = any(
        str(cfg.get(role, "auto") or "").strip().lower() in AUTO_TOKENS
        for role in FALLBACK_ROLE_MODELS
    )
    latest = resolve_latest_models() if needs_auto else {}

    resolved: dict[str, str] = {}
    for role, fallback in FALLBACK_ROLE_MODELS.items():
        val = str(cfg.get(role, "auto") or "").strip()
        if val.lower() in AUTO_TOKENS:
            resolved[role] = latest.get(role, fallback)
        else:
            resolved[role] = val
    return resolved
