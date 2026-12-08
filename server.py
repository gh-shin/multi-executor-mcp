#!/usr/bin/env python3
"""Multi-Executor MCP Server for Antigravity (config-driven Claude 2-tier + Codex Sol/Astra)."""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

# Ensure local modules resolve regardless of CWD when spawned by Antigravity
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mcp.server.fastmcp import FastMCP  # noqa: E402

from model_catalog import discover_claude_models, discover_codex_models  # noqa: E402
from quota import fetch_all_quotas, format_quota_summary  # noqa: E402
from routing import (  # noqa: E402
    CONFIG_FILE,
    clear_cooldown as _clear_cooldown,
    cooldown_target_for,
    get_active_cooldown,
    get_slot_chains,
    load_config,
    load_state,
    log_usage,
    parse_reset_epoch,
    resolve_candidates,
    set_cooldown as _set_cooldown,
    summarize_usage,
)
from runners import (  # noqa: E402
    collect_changed_files_stat,
    collect_git_diff,
    execute_candidate,
)

mcp = FastMCP("multi-executor")

ORACLE_PREFIX = (
    "[ORACLE MODE — STRICT READ-ONLY SINGLE-SHOT]\n"
    "Do NOT edit files or run broad repository scans. All relevant context is provided below.\n"
    "Focus purely on deep reasoning: identify root causes, architectural trade-offs, "
    "edge cases, and give a decisive, concise recommendation.\n\n"
)


def _format_ts(epoch: int) -> str:
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


@mcp.tool()
def run_task(
    slot: Literal["implement", "implement_hard", "verify", "oracle"],
    prompt: str,
    workdir: str,
    include_git_diff: bool | None = None,
    diff_base: str | None = None,
    last_implementer: Literal["claude", "codex"] | None = None,
    effort_override: Literal["low", "medium", "high", "xhigh"] | None = None,
    model_override: str | None = None,
    session_id: str | None = None,
    timeout_seconds: int = 600,
) -> str:
    """Execute a task via the 4-tier asymmetric executor router (models loaded from multi-executor.json).

    Slots:
    - implement: Standard coding, refactoring, tests, scripts (claude_standard -> codex_standard)
    - implement_hard: Complex multi-file architecture / core logic (claude_hard -> codex_standard)
    - verify: Batch git-diff review & spec audit with cross-model verification (codex_standard <-> claude_hard)
    - oracle: High-stakes architecture, 2x-failed root-cause diagnosis, release gate (codex_oracle -> codex_standard -> claude_hard, readonly single-shot)
    """
    work_path = Path(workdir).expanduser().resolve()
    if not work_path.exists() or not work_path.is_dir():
        return json.dumps(
            {"status": "error", "error": f"workdir does not exist or is not a directory: {work_path}"},
            ensure_ascii=False,
        )

    cfg = load_config()
    candidates = resolve_candidates(
        slot=slot,
        last_implementer=last_implementer,
        effort_override=effort_override,
        model_override=model_override,
        config=cfg,
    )

    attach_diff = include_git_diff if include_git_diff is not None else (slot == "verify")
    effective_prompt = prompt
    if attach_diff:
        diff_text = collect_git_diff(work_path, diff_base=diff_base)
        if diff_text:
            effective_prompt = (
                f"{prompt}\n\n"
                f"=== GIT DIFF ({diff_base or 'HEAD'}) ===\n"
                f"```diff\n{diff_text}\n```"
            )
    if slot == "oracle":
        effective_prompt = ORACLE_PREFIX + effective_prompt

    attempts: list[dict[str, Any]] = []
    for idx, candidate in enumerate(candidates):
        cd = get_active_cooldown(candidate)
        if cd:
            attempts.append(
                {
                    "provider": candidate.provider,
                    "model": candidate.model,
                    "skipped": True,
                    "reason": f"cooldown active on {cd['target']} until {_format_ts(cd['until'])}",
                }
            )
            continue

        use_session = session_id if idx == 0 else None
        res = execute_candidate(
            candidate=candidate,
            prompt=effective_prompt,
            workdir=work_path,
            session_id=use_session,
            timeout_seconds=timeout_seconds,
        )

        if res.ok:
            changed_stat = "" if candidate.readonly else collect_changed_files_stat(work_path)
            log_usage(
                {
                    "ts": int(time.time()),
                    "slot": slot,
                    "provider": candidate.provider,
                    "model": candidate.model,
                    "effort": candidate.effort,
                    "workdir": str(work_path),
                    "duration_sec": res.duration_sec,
                    "ok": True,
                    "fallback_used": idx > 0,
                }
            )
            payload: dict[str, Any] = {
                "status": "ok",
                "slot": slot,
                "provider_used": candidate.provider,
                "model_used": candidate.model,
                "effort_used": candidate.effort,
                "readonly": candidate.readonly,
                "fallback_used": idx > 0,
                "attempts": attempts,
                "session_id": res.session_id,
                "duration_sec": res.duration_sec,
                "summary": res.summary,
            }
            if changed_stat:
                payload["changed_files_stat"] = changed_stat
            if res.raw_output_path:
                payload["raw_output_path"] = res.raw_output_path
            return json.dumps(payload, indent=2, ensure_ascii=False)

        if res.rate_limited:
            target = cooldown_target_for(candidate, config=cfg)
            reset_epoch = parse_reset_epoch(res.error)
            _set_cooldown(target, reset_epoch, reason=res.error[:160])
            log_usage(
                {
                    "ts": int(time.time()),
                    "slot": slot,
                    "provider": candidate.provider,
                    "model": candidate.model,
                    "effort": candidate.effort,
                    "workdir": str(work_path),
                    "duration_sec": res.duration_sec,
                    "ok": False,
                    "rate_limited": True,
                    "fallback_used": idx > 0,
                }
            )
            attempts.append(
                {
                    "provider": candidate.provider,
                    "model": candidate.model,
                    "rate_limited": True,
                    "cooldown_target": target,
                    "cooldown_until": _format_ts(reset_epoch),
                    "error": res.error[:300],
                }
            )
            continue

        log_usage(
            {
                "ts": int(time.time()),
                "slot": slot,
                "provider": candidate.provider,
                "model": candidate.model,
                "effort": candidate.effort,
                "workdir": str(work_path),
                "duration_sec": res.duration_sec,
                "ok": False,
                "rate_limited": False,
                "fallback_used": idx > 0,
            }
        )
        attempts.append(
            {
                "provider": candidate.provider,
                "model": candidate.model,
                "rate_limited": False,
                "error": res.error[:600],
            }
        )
        return json.dumps(
            {
                "status": "error",
                "slot": slot,
                "provider_failed": candidate.provider,
                "model_failed": candidate.model,
                "error": res.error,
                "attempts": attempts,
            },
            indent=2,
            ensure_ascii=False,
        )

    return json.dumps(
        {
            "status": "fallback_to_agy",
            "slot": slot,
            "message": "All executor candidates are in cooldown or hit usage limits. Main AGY agent should handle this step directly.",
            "attempts": attempts,
        },
        indent=2,
        ensure_ascii=False,
    )


@mcp.tool()
def get_status(
    include_live_quota: bool = True,
    force_refresh: bool = False,
) -> str:
    """Return active model config, per-agent remaining usage quotas, cooldown status, and 5h/24h/7d call statistics.

    Args:
        include_live_quota: When True (default), query live remaining quota for Claude and Codex (cached 60s).
        force_refresh: When True, bypass the 60s quota cache and re-fetch directly from provider endpoints.
    """
    now = time.time()
    cfg = load_config()
    state = load_state(now=now)
    cooldowns_formatted = {}
    for target, info in state["cooldowns"].items():
        remaining = max(0, int(info["until"] - now))
        cooldowns_formatted[target] = {
            "until": _format_ts(info["until"]),
            "remaining_minutes": round(remaining / 60, 1),
            "reason": info.get("reason", ""),
        }

    slots_overview = {
        slot: [f"{c.provider}:{c.model}({c.effort}{',ro' if c.readonly else ''})" for c in chain]
        for slot, chain in get_slot_chains(cfg).items()
    }
    payload: dict[str, Any] = {
        "now": _format_ts(int(now)),
        "config_file": str(CONFIG_FILE),
        "models": cfg["models"],
        "model_config": cfg["configured_models"],
    }
    if include_live_quota:
        quotas = fetch_all_quotas(force_refresh=force_refresh, now=now)
        payload["summary"] = format_quota_summary(quotas)
        payload["quotas"] = quotas
    payload["active_cooldowns"] = cooldowns_formatted
    payload["slots"] = slots_overview
    payload["usage"] = summarize_usage(now=now)
    return json.dumps(payload, indent=2, ensure_ascii=False)


@mcp.tool()
def list_models(include_hidden: bool = False) -> str:
    """List available Claude and Codex models and show how 'auto' roles resolve to the latest models.

    Args:
        include_hidden: When True, include overflow/hidden legacy models in addition to primary listed models.
    """
    cfg = load_config()
    resolved_defaults = {
        role: {
            "configured": cfg["configured_models"].get(role, "auto"),
            "resolved": cfg["models"][role],
        }
        for role in cfg["models"]
    }
    return json.dumps(
        {
            "config_file": str(CONFIG_FILE),
            "resolved_defaults": resolved_defaults,
            "claude": discover_claude_models(include_hidden=include_hidden),
            "codex": discover_codex_models(include_hidden=include_hidden),
        },
        indent=2,
        ensure_ascii=False,
    )


@mcp.tool()
def set_cooldown(
    target: str,
    minutes: int = 30,
    reason: str = "manual",
) -> str:
    """Manually mark a provider ('claude', 'codex'), role alias ('codex_oracle'), or 'provider:model' as in cooldown."""
    until_epoch = int(time.time() + max(1, minutes) * 60)
    entry = _set_cooldown(target, until_epoch, reason=reason)
    return json.dumps(
        {
            "status": "ok",
            "target": entry["target"],
            "until": _format_ts(entry["until"]),
            "reason": entry["reason"],
        },
        indent=2,
        ensure_ascii=False,
    )


@mcp.tool()
def clear_cooldown(target: str = "all") -> str:
    """Clear cooldowns for a provider, role alias ('codex_oracle'), 'provider:model', or 'all'."""
    cleared = _clear_cooldown(None if target == "all" else target)
    return json.dumps({"status": "ok", "cleared": cleared}, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    mcp.run(transport="stdio")
