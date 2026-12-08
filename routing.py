"""4-tier asymmetric routing, externalized model config, cooldown state, and usage logging."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from model_catalog import resolve_role_models

SlotName = Literal["implement", "implement_hard", "verify", "oracle"]
ProviderName = Literal["claude", "codex"]

STATE_DIR = Path(os.environ.get("MULTI_EXECUTOR_STATE_DIR", Path.home() / ".gemini" / "tmp"))
STATE_FILE = STATE_DIR / "executor_state.json"
USAGE_LOG_FILE = STATE_DIR / "executor_usage.jsonl"
LEGACY_CODEX_COOLDOWN_FILE = STATE_DIR / "codex_cooldown_until"
CONFIG_FILE = Path(
    os.environ.get("MULTI_EXECUTOR_CONFIG", Path(__file__).resolve().parent / "models.json")
)

DEFAULT_COOLDOWN_SECONDS = 30 * 60

DEFAULT_CONFIG: dict[str, Any] = {
    "models": {
        "claude_standard": "auto",
        "claude_hard": "auto",
        "codex_standard": "auto",
        "codex_oracle": "auto",
    },
    "efforts": {
        "implement": {"primary": "medium", "fallback": "medium"},
        "implement_hard": {"primary": "high", "fallback": "high"},
        "verify": {"primary": "medium", "fallback": "high"},
        "oracle": {"primary": "high", "fallback_codex": "high", "fallback_claude": "high"},
    },
    "isolated_cooldown_roles": ["codex_oracle"],
}


@dataclass(frozen=True)
class Candidate:
    provider: ProviderName
    model: str
    effort: str
    readonly: bool
    role: str = ""

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.model}"


def load_config() -> dict[str, Any]:
    """Load model/effort config dynamically and resolve 'auto' roles to latest available models."""
    configured_models = dict(DEFAULT_CONFIG["models"])
    merged: dict[str, Any] = {
        "configured_models": configured_models,
        "models": dict(configured_models),
        "efforts": {k: dict(v) for k, v in DEFAULT_CONFIG["efforts"].items()},
        "isolated_cooldown_roles": list(DEFAULT_CONFIG["isolated_cooldown_roles"]),
    }
    if CONFIG_FILE.exists():
        try:
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("models"), dict):
                    configured_models.update({k: str(v) for k, v in raw["models"].items() if v is not None})
                if isinstance(raw.get("efforts"), dict):
                    for slot, eff in raw["efforts"].items():
                        if isinstance(eff, dict) and slot in merged["efforts"]:
                            merged["efforts"][slot].update({k: str(v) for k, v in eff.items() if v})
                if isinstance(raw.get("isolated_cooldown_roles"), list):
                    merged["isolated_cooldown_roles"] = [str(r) for r in raw["isolated_cooldown_roles"]]
        except (json.JSONDecodeError, OSError):
            pass
    merged["configured_models"] = configured_models
    merged["models"] = resolve_role_models(configured_models)
    return merged


def get_slot_chains(config: dict[str, Any] | None = None) -> dict[SlotName, list[Candidate]]:
    cfg = config or load_config()
    m = cfg["models"]
    e = cfg["efforts"]
    return {
        "implement": [
            Candidate("claude", m["claude_standard"], e["implement"]["primary"], readonly=False, role="claude_standard"),
            Candidate("codex", m["codex_standard"], e["implement"]["fallback"], readonly=False, role="codex_standard"),
        ],
        "implement_hard": [
            Candidate("claude", m["claude_hard"], e["implement_hard"]["primary"], readonly=False, role="claude_hard"),
            Candidate("codex", m["codex_standard"], e["implement_hard"]["fallback"], readonly=False, role="codex_standard"),
        ],
        "verify": [
            Candidate("codex", m["codex_standard"], e["verify"]["primary"], readonly=True, role="codex_standard"),
            Candidate("claude", m["claude_hard"], e["verify"]["fallback"], readonly=True, role="claude_hard"),
        ],
        "oracle": [
            Candidate("codex", m["codex_oracle"], e["oracle"]["primary"], readonly=True, role="codex_oracle"),
            Candidate("codex", m["codex_standard"], e["oracle"]["fallback_codex"], readonly=True, role="codex_standard"),
            Candidate("claude", m["claude_hard"], e["oracle"]["fallback_claude"], readonly=True, role="claude_hard"),
        ],
    }


def cooldown_target_for(candidate: Candidate, config: dict[str, Any] | None = None) -> str:
    """Isolated roles (e.g., codex_oracle) track model-specific cooldown; others track provider-level."""
    cfg = config or load_config()
    if candidate.role in cfg.get("isolated_cooldown_roles", []):
        return candidate.key
    return candidate.provider


def resolve_target_alias(target: str, config: dict[str, Any] | None = None) -> str:
    """Allow role aliases like 'codex_oracle' in manual cooldown commands."""
    cfg = config or load_config()
    models = cfg["models"]
    if target in models:
        provider = "claude" if target.startswith("claude") else "codex"
        return f"{provider}:{models[target]}"
    return target


def resolve_candidates(
    slot: SlotName,
    last_implementer: str | None = None,
    effort_override: str | None = None,
    model_override: str | None = None,
    config: dict[str, Any] | None = None,
) -> list[Candidate]:
    """Return ordered fallback chain for a slot, enforcing cross-model verification."""
    cfg = config or load_config()
    chains = get_slot_chains(cfg)
    chain = list(chains[slot])
    if slot == "verify" and last_implementer == "codex":
        m = cfg["models"]
        e = cfg["efforts"]["verify"]
        chain = [
            Candidate("claude", m["claude_hard"], e["fallback"], readonly=True, role="claude_hard"),
            Candidate("codex", m["codex_standard"], e["primary"], readonly=True, role="codex_standard"),
        ]
    if effort_override or model_override:
        first = chain[0]
        chain[0] = Candidate(
            first.provider,
            model_override or first.model,
            effort_override or first.effort,
            first.readonly,
            first.role,
        )
    return chain


def _ensure_state_dir() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)


def load_state(now: float | None = None) -> dict[str, Any]:
    """Load cooldown state, syncing legacy codex_cooldown_until if present."""
    now = now if now is not None else time.time()
    state: dict[str, Any] = {"cooldowns": {}}
    if STATE_FILE.exists():
        try:
            loaded = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("cooldowns"), dict):
                state = loaded
        except (json.JSONDecodeError, OSError):
            pass

    if LEGACY_CODEX_COOLDOWN_FILE.exists():
        try:
            legacy_epoch = int(LEGACY_CODEX_COOLDOWN_FILE.read_text(encoding="utf-8").strip())
            if legacy_epoch > now:
                existing = state["cooldowns"].get("codex", {})
                if existing.get("until", 0) < legacy_epoch:
                    state["cooldowns"]["codex"] = {
                        "until": legacy_epoch,
                        "reason": "legacy codex_cooldown_until",
                        "updated_at": int(now),
                    }
            else:
                LEGACY_CODEX_COOLDOWN_FILE.unlink(missing_ok=True)
        except (ValueError, OSError):
            pass

    active: dict[str, Any] = {}
    for target, info in state["cooldowns"].items():
        if isinstance(info, dict) and info.get("until", 0) > now:
            active[target] = info
    state["cooldowns"] = active
    return state


def save_state(state: dict[str, Any]) -> None:
    _ensure_state_dir()
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def get_active_cooldown(candidate: Candidate, now: float | None = None) -> dict[str, Any] | None:
    """Check model-specific and provider-wide cooldowns."""
    now = now if now is not None else time.time()
    state = load_state(now=now)
    cooldowns = state["cooldowns"]
    for key in (candidate.key, candidate.provider):
        info = cooldowns.get(key)
        if info and info.get("until", 0) > now:
            return {"target": key, **info}
    return None


def set_cooldown(
    target: str,
    until_epoch: int,
    reason: str = "rate_limit",
    now: float | None = None,
) -> dict[str, Any]:
    """Record a cooldown for a provider ('claude', 'codex'), role alias, or 'provider:model'."""
    now = now if now is not None else time.time()
    resolved = resolve_target_alias(target)
    state = load_state(now=now)
    entry = {
        "until": int(until_epoch),
        "reason": reason[:200],
        "updated_at": int(now),
    }
    state["cooldowns"][resolved] = entry
    save_state(state)
    if resolved == "codex":
        _ensure_state_dir()
        LEGACY_CODEX_COOLDOWN_FILE.write_text(str(int(until_epoch)), encoding="utf-8")
    return {"target": resolved, **entry}


def clear_cooldown(target: str | None = None) -> list[str]:
    """Clear a specific cooldown target, role alias, or all cooldowns when target is None/'all'."""
    state = load_state()
    if not target or target == "all":
        cleared = list(state["cooldowns"].keys())
        state["cooldowns"] = {}
        save_state(state)
        LEGACY_CODEX_COOLDOWN_FILE.unlink(missing_ok=True)
        return cleared

    resolved = resolve_target_alias(target)
    cleared = []
    for key in list(state["cooldowns"].keys()):
        if key == resolved or key.startswith(f"{resolved}:"):
            del state["cooldowns"][key]
            cleared.append(key)
    save_state(state)
    if resolved == "codex":
        LEGACY_CODEX_COOLDOWN_FILE.unlink(missing_ok=True)
    return cleared


RATE_LIMIT_PATTERNS = [
    re.compile(r"usage\s+limit", re.IGNORECASE),
    re.compile(r"rate\s+limit", re.IGNORECASE),
    re.compile(r"hit\s+your\s+limit", re.IGNORECASE),
    re.compile(r"limit\s+reached", re.IGNORECASE),
    re.compile(r"quota\s+exceeded", re.IGNORECASE),
    re.compile(r"try\s+again\s+(at|in|after)", re.IGNORECASE),
    re.compile(r"too\s+many\s+requests", re.IGNORECASE),
    re.compile(r"\b429\b"),
    re.compile(r"resets?\s+(at|in)\s+\d", re.IGNORECASE),
]

RELATIVE_TIME_RE = re.compile(
    r"(?:try\s+again|resets?)\s+in\s+(?:(\d+)\s*h(?:ours?|r)?)?\s*(?:(\d+)\s*m(?:in(?:utes?)?)?)?",
    re.IGNORECASE,
)
CLOCK_TIME_RE = re.compile(
    r"(?:try\s+again|resets?)\s+at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
    re.IGNORECASE,
)


def is_rate_limit_error(text: str) -> bool:
    return any(p.search(text) for p in RATE_LIMIT_PATTERNS)


def parse_reset_epoch(text: str, now: float | None = None) -> int:
    """Parse reset timestamp from CLI error text with +60s buffer, defaulting to +30m."""
    now_ts = now if now is not None else time.time()
    now_dt = datetime.fromtimestamp(now_ts)

    m_rel = RELATIVE_TIME_RE.search(text)
    if m_rel and (m_rel.group(1) or m_rel.group(2)):
        hours = int(m_rel.group(1) or 0)
        mins = int(m_rel.group(2) or 0)
        if hours > 0 or mins > 0:
            return int(now_ts + hours * 3600 + mins * 60 + 60)

    m_clock = CLOCK_TIME_RE.search(text)
    if m_clock:
        hour = int(m_clock.group(1))
        minute = int(m_clock.group(2) or 0)
        ampm = (m_clock.group(3) or "").lower()
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            candidate_dt = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate_dt <= now_dt:
                candidate_dt += timedelta(days=1)
            return int(candidate_dt.timestamp() + 60)

    return int(now_ts + DEFAULT_COOLDOWN_SECONDS)


def log_usage(record: dict[str, Any]) -> None:
    _ensure_state_dir()
    with USAGE_LOG_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def summarize_usage(now: float | None = None) -> dict[str, Any]:
    """Summarize calls across 5h, 24h, and 7d windows."""
    now = now if now is not None else time.time()
    windows = {"5h": 5 * 3600, "24h": 24 * 3600, "7d": 7 * 86400}
    summary: dict[str, Any] = {
        w: {"total": 0, "by_provider": {}, "by_model": {}, "by_slot": {}, "fallbacks": 0}
        for w in windows
    }
    if not USAGE_LOG_FILE.exists():
        return summary

    try:
        lines = USAGE_LOG_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return summary

    for line in lines:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = float(rec.get("ts", 0))
        age = now - ts
        for label, span in windows.items():
            if 0 <= age <= span:
                bucket = summary[label]
                bucket["total"] += 1
                prov = rec.get("provider", "unknown")
                model = f"{prov}:{rec.get('model', 'unknown')}"
                slot = rec.get("slot", "unknown")
                bucket["by_provider"][prov] = bucket["by_provider"].get(prov, 0) + 1
                bucket["by_model"][model] = bucket["by_model"].get(model, 0) + 1
                bucket["by_slot"][slot] = bucket["by_slot"].get(slot, 0) + 1
                if rec.get("fallback_used"):
                    bucket["fallbacks"] += 1
    return summary
