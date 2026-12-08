"""Real-time per-agent quota / remaining usage fetcher with short-TTL caching."""

from __future__ import annotations

import glob
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

import routing

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
HTTP_TIMEOUT_SECONDS = 8
DEFAULT_CACHE_TTL_SECONDS = 60

CLAUDE_CREDENTIALS_PATH = Path.home() / ".claude" / ".credentials.json"
CODEX_AUTH_PATH = Path.home() / ".codex" / "auth.json"
CODEX_SESSIONS_DIR = Path.home() / ".codex" / "sessions"


def _cache_file() -> Path:
    return routing.STATE_DIR / "executor_quota_cache.json"


def _cache_ttl_seconds() -> int:
    raw = os.environ.get("MULTI_EXECUTOR_QUOTA_CACHE_TTL", str(DEFAULT_CACHE_TTL_SECONDS))
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_CACHE_TTL_SECONDS


def _format_local_ts(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


def _parse_iso_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return dt.timestamp()
    except ValueError:
        return None


def _clamp_percent(value: Any) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return round(min(100.0, max(0.0, float(value))), 1)


def _format_duration_minutes(minutes: float | None) -> str:
    if minutes is None:
        return ""
    total_mins = max(0, int(round(minutes)))
    days, rem = divmod(total_mins, 24 * 60)
    hours, mins = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"


def _load_cache() -> dict[str, Any]:
    path = _cache_file()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _save_cache(cache: dict[str, Any]) -> None:
    try:
        routing.STATE_DIR.mkdir(parents=True, exist_ok=True)
        _cache_file().write_text(
            json.dumps(cache, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError:
        pass


def _http_get_json(url: str, headers: dict[str, str], timeout: int = HTTP_TIMEOUT_SECONDS) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object from {url}")
    return parsed


# ---------------------------------------------------------------------------
# Claude OAuth Usage
# ---------------------------------------------------------------------------


def _load_claude_oauth() -> dict[str, Any] | None:
    """Load claudeAiOauth from macOS Keychain first, then ~/.claude/.credentials.json."""
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = json.loads(proc.stdout.strip())
                if isinstance(parsed, dict) and isinstance(parsed.get("claudeAiOauth"), dict):
                    return parsed["claudeAiOauth"]
        except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
            pass

    if CLAUDE_CREDENTIALS_PATH.exists():
        try:
            parsed = json.loads(CLAUDE_CREDENTIALS_PATH.read_text(encoding="utf-8"))
            if isinstance(parsed, dict) and isinstance(parsed.get("claudeAiOauth"), dict):
                return parsed["claudeAiOauth"]
        except (json.JSONDecodeError, OSError):
            pass
    return None


def _parse_claude_window(raw: Any, now: float) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    used = _clamp_percent(raw.get("utilization_precise"))
    if used is None:
        used = _clamp_percent(raw.get("utilization"))
    if used is None:
        return None
    remaining = round(max(0.0, 100.0 - used), 1)
    entry: dict[str, Any] = {
        "used_percent": used,
        "remaining_percent": remaining,
    }
    reset_epoch = _parse_iso_epoch(raw.get("resets_at"))
    if reset_epoch is not None:
        entry["resets_at"] = _format_local_ts(reset_epoch)
        entry["reset_in_minutes"] = round(max(0.0, (reset_epoch - now) / 60.0), 1)
    if raw.get("locked_reason"):
        entry["locked_reason"] = str(raw["locked_reason"])
    return entry


def parse_claude_usage_response(
    payload: dict[str, Any],
    oauth_meta: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    now = now if now is not None else time.time()
    meta = oauth_meta or {}

    windows: dict[str, Any] = {}
    w5 = _parse_claude_window(payload.get("five_hour"), now)
    if w5:
        windows["5h"] = w5
    w7 = _parse_claude_window(payload.get("seven_day"), now)
    if w7:
        windows["7d"] = w7

    model_limits: dict[str, Any] = {}
    for raw_key, out_key in (
        ("seven_day_sonnet", "sonnet_7d"),
        ("seven_day_opus", "opus_7d"),
    ):
        parsed_w = _parse_claude_window(payload.get(raw_key), now)
        if parsed_w:
            model_limits[out_key] = parsed_w

    extra_raw = payload.get("extra_usage")
    extra_usage: dict[str, Any] | None = None
    extra_allows_overage = False
    if isinstance(extra_raw, dict):
        enabled = bool(extra_raw.get("is_enabled"))
        spend_reached = bool(extra_raw.get("spend_limit_reached"))
        extra_allows_overage = enabled and not spend_reached
        extra_usage = {
            "enabled": enabled,
            "used_credits": extra_raw.get("used_credits", 0.0),
            "monthly_limit": extra_raw.get("monthly_limit", 0),
            "currency": extra_raw.get("currency", "USD"),
            "spend_limit_reached": spend_reached,
        }

    limit_reached = False
    for w in windows.values():
        if w.get("locked_reason") or (w["used_percent"] >= 100.0 and not extra_allows_overage):
            limit_reached = True
            break

    result: dict[str, Any] = {
        "ok": True,
        "source": "live_api",
        "fetched_at": _format_local_ts(now),
        "plan": meta.get("subscriptionType") or "unknown",
        "available": not limit_reached,
        "limit_reached": limit_reached,
        "windows": windows,
    }
    if meta.get("rateLimitTier"):
        result["rate_limit_tier"] = str(meta["rateLimitTier"])
    if model_limits:
        result["model_limits"] = model_limits
    if extra_usage is not None:
        result["extra_usage"] = extra_usage
    return result


def fetch_claude_quota(
    now: float | None = None,
    stale_cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = now if now is not None else time.time()
    oauth = _load_claude_oauth()
    if not oauth or not oauth.get("accessToken"):
        return {
            "ok": False,
            "source": "unavailable",
            "error": "Claude OAuth credentials not found in Keychain or ~/.claude/.credentials.json",
        }

    token = str(oauth["accessToken"])
    expires_at_ms = oauth.get("expiresAt")
    token_expired = (
        isinstance(expires_at_ms, (int, float)) and (expires_at_ms / 1000.0) < now
    )

    headers = {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "claude-code/2.1",
        "Accept": "application/json",
    }
    try:
        payload = _http_get_json(CLAUDE_USAGE_URL, headers=headers)
        return parse_claude_usage_response(payload, oauth_meta=oauth, now=now)
    except urllib.error.HTTPError as exc:
        if exc.code == 429 and stale_cache:
            cached = dict(stale_cache)
            cached["source"] = "stale_cache"
            cached["warning"] = "Claude usage endpoint returned HTTP 429; showing cached snapshot"
            return cached
        if exc.code == 401 and token_expired:
            return {
                "ok": False,
                "source": "unavailable",
                "error": "Claude OAuth token expired; run `claude` to refresh credentials",
            }
        return {
            "ok": False,
            "source": "unavailable",
            "error": f"Claude usage API HTTP {exc.code}",
        }
    except Exception as exc:
        if stale_cache:
            cached = dict(stale_cache)
            cached["source"] = "stale_cache"
            cached["warning"] = f"Claude usage API failed ({exc}); showing cached snapshot"
            return cached
        return {
            "ok": False,
            "source": "unavailable",
            "error": f"Claude usage API error: {exc}",
        }


# ---------------------------------------------------------------------------
# Codex Usage (wham/usage + local session fallback)
# ---------------------------------------------------------------------------


def _load_codex_auth() -> tuple[str | None, str | None]:
    if not CODEX_AUTH_PATH.exists():
        return None, None
    try:
        data = json.loads(CODEX_AUTH_PATH.read_text(encoding="utf-8"))
        tokens = data.get("tokens") if isinstance(data, dict) else None
        if isinstance(tokens, dict):
            tok = tokens.get("access_token")
            acct = tokens.get("account_id")
            return (str(tok) if tok else None, str(acct) if acct else None)
    except (json.JSONDecodeError, OSError):
        pass
    return None, None


def _window_label_from_seconds(seconds: Any, default_label: str) -> str:
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return default_label
    sec = int(seconds)
    if sec == 18000:
        return "5h"
    if sec == 604800:
        return "7d"
    if sec % 86400 == 0:
        return f"{sec // 86400}d"
    if sec % 3600 == 0:
        return f"{sec // 3600}h"
    return f"{round(sec / 60)}m"


def _parse_codex_window(raw: Any, now: float) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    used = _clamp_percent(raw.get("used_percent"))
    if used is None:
        return None
    entry: dict[str, Any] = {
        "used_percent": used,
        "remaining_percent": round(max(0.0, 100.0 - used), 1),
    }
    reset_at = raw.get("reset_at") or raw.get("resets_at")
    if isinstance(reset_at, (int, float)) and reset_at > 0:
        entry["resets_at"] = _format_local_ts(float(reset_at))
        entry["reset_in_minutes"] = round(max(0.0, (float(reset_at) - now) / 60.0), 1)
    elif isinstance(raw.get("reset_after_seconds"), (int, float)):
        secs = max(0.0, float(raw["reset_after_seconds"]))
        entry["resets_at"] = _format_local_ts(now + secs)
        entry["reset_in_minutes"] = round(secs / 60.0, 1)
    return entry


def parse_codex_usage_response(
    payload: dict[str, Any],
    now: float | None = None,
) -> dict[str, Any]:
    """Parse ChatGPT wham/usage payload, stripping all PII (email, user_id, account_id)."""
    now = now if now is not None else time.time()
    rl = payload.get("rate_limit") if isinstance(payload.get("rate_limit"), dict) else {}

    windows: dict[str, Any] = {}
    for field, fallback_label in (("primary_window", "5h"), ("secondary_window", "7d")):
        raw_w = rl.get(field)
        parsed_w = _parse_codex_window(raw_w, now)
        if parsed_w:
            label = _window_label_from_seconds(
                raw_w.get("limit_window_seconds") if isinstance(raw_w, dict) else None,
                fallback_label,
            )
            windows[label] = parsed_w

    model_limits: dict[str, Any] = {}
    model_usage = payload.get("model_usage")
    if isinstance(model_usage, dict):
        for model_name, info in model_usage.items():
            if not isinstance(info, dict):
                continue
            item: dict[str, Any] = {
                "available": bool(info.get("available")),
            }
            avail_epoch = _parse_iso_epoch(info.get("available_at"))
            if avail_epoch is not None:
                item["available_at"] = _format_local_ts(avail_epoch)
                item["available_in_minutes"] = round(max(0.0, (avail_epoch - now) / 60.0), 1)
            if "credits_would_enable" in info:
                item["credits_would_enable"] = bool(info["credits_would_enable"])
            model_limits[str(model_name)] = item

    credits_raw = payload.get("credits")
    credits: dict[str, Any] | None = None
    if isinstance(credits_raw, dict):
        credits = {
            "has_credits": bool(credits_raw.get("has_credits")),
            "unlimited": bool(credits_raw.get("unlimited")),
            "balance": str(credits_raw.get("balance", "0")),
        }

    limit_reached = bool(rl.get("limit_reached"))
    allowed = rl.get("allowed")
    available = bool(allowed) if isinstance(allowed, bool) else not limit_reached

    result: dict[str, Any] = {
        "ok": True,
        "source": "live_api",
        "fetched_at": _format_local_ts(now),
        "plan": str(payload.get("plan_type") or "unknown"),
        "available": available,
        "limit_reached": limit_reached,
        "windows": windows,
    }
    if model_limits:
        result["model_limits"] = model_limits
    if credits is not None:
        result["credits"] = credits
    return result


def _load_codex_session_fallback(now: float) -> dict[str, Any] | None:
    """Fallback: inspect up to 5 most recent Codex session jsonl files for latest rate_limits."""
    if not CODEX_SESSIONS_DIR.exists():
        return None
    pattern = str(CODEX_SESSIONS_DIR / "*" / "*" / "*" / "*.jsonl")
    files = sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True)[:5]
    for fpath in files:
        try:
            lines = Path(fpath).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if "rate_limits" not in line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            rl = (rec.get("payload") or {}).get("rate_limits") or rec.get("rate_limits")
            if not isinstance(rl, dict):
                continue
            if not rl.get("primary") and not rl.get("secondary"):
                continue
            windows: dict[str, Any] = {}
            for field, fallback_label in (("primary", "5h"), ("secondary", "7d")):
                raw_w = rl.get(field)
                parsed_w = _parse_codex_window(raw_w, now)
                if parsed_w:
                    mins = raw_w.get("window_minutes") if isinstance(raw_w, dict) else None
                    label = _window_label_from_seconds(
                        mins * 60 if isinstance(mins, (int, float)) else None,
                        fallback_label,
                    )
                    windows[label] = parsed_w
            limit_reached = any(w["used_percent"] >= 100.0 for w in windows.values())
            snap_epoch = _parse_iso_epoch(rec.get("timestamp")) or os.path.getmtime(fpath)
            return {
                "ok": True,
                "source": "session_cache",
                "fetched_at": _format_local_ts(snap_epoch),
                "plan": str(rl.get("plan_type") or "unknown"),
                "available": not limit_reached,
                "limit_reached": limit_reached,
                "windows": windows,
            }
    return None


def fetch_codex_quota(
    now: float | None = None,
    stale_cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = now if now is not None else time.time()
    token, account_id = _load_codex_auth()
    err_msg = ""

    if token:
        headers = {
            "Authorization": f"Bearer {token}",
            "User-Agent": "codex-cli/0.174",
            "Accept": "application/json",
        }
        if account_id:
            headers["ChatGPT-Account-Id"] = account_id
        try:
            payload = _http_get_json(CODEX_USAGE_URL, headers=headers)
            return parse_codex_usage_response(payload, now=now)
        except urllib.error.HTTPError as exc:
            err_msg = f"HTTP {exc.code}"
        except Exception as exc:
            err_msg = str(exc)
    else:
        err_msg = "Codex auth token not found in ~/.codex/auth.json"

    if stale_cache:
        cached = dict(stale_cache)
        cached["source"] = "stale_cache"
        cached["warning"] = f"Codex usage API failed ({err_msg}); showing cached snapshot"
        return cached

    session_snap = _load_codex_session_fallback(now)
    if session_snap:
        session_snap["warning"] = f"Codex usage API failed ({err_msg}); showing latest session snapshot"
        return session_snap

    return {
        "ok": False,
        "source": "unavailable",
        "error": f"Codex usage API failed: {err_msg}",
    }


# ---------------------------------------------------------------------------
# Parallel Fetch + Cache + Summary
# ---------------------------------------------------------------------------


def fetch_all_quotas(
    force_refresh: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Fetch Claude and Codex remaining usage in parallel with short-TTL caching."""
    now = now if now is not None else time.time()
    ttl = _cache_ttl_seconds()
    cache = _load_cache()

    results: dict[str, Any] = {}
    to_fetch: dict[str, dict[str, Any] | None] = {}

    for provider in ("claude", "codex"):
        entry = cache.get(provider)
        entry_data = entry.get("data") if isinstance(entry, dict) else None
        entry_ts = float(entry.get("ts", 0)) if isinstance(entry, dict) else 0.0
        if (
            not force_refresh
            and isinstance(entry_data, dict)
            and entry_data.get("ok")
            and (now - entry_ts) <= ttl
        ):
            cached_copy = dict(entry_data)
            cached_copy["source"] = "cache"
            results[provider] = cached_copy
        else:
            to_fetch[provider] = entry_data if isinstance(entry_data, dict) and entry_data.get("ok") else None

    if to_fetch:
        fetchers = {
            "claude": fetch_claude_quota,
            "codex": fetch_codex_quota,
        }
        with ThreadPoolExecutor(max_workers=len(to_fetch)) as pool:
            futures = {
                prov: pool.submit(fetchers[prov], now=now, stale_cache=stale)
                for prov, stale in to_fetch.items()
            }
            cache_dirty = False
            for prov, fut in futures.items():
                try:
                    data = fut.result()
                except Exception as exc:
                    data = {"ok": False, "source": "unavailable", "error": str(exc)}
                results[prov] = data
                if data.get("ok") and data.get("source") == "live_api":
                    cache[prov] = {"ts": now, "data": data}
                    cache_dirty = True
            if cache_dirty:
                _save_cache(cache)

    return {"claude": results["claude"], "codex": results["codex"]}


def format_quota_summary(quotas: dict[str, Any]) -> dict[str, str]:
    """Build concise one-line human-readable remaining-usage summaries per agent."""
    summaries: dict[str, str] = {}
    for provider, label in (("claude", "Claude"), ("codex", "Codex")):
        info = quotas.get(provider)
        if not isinstance(info, dict) or not info.get("ok"):
            err = info.get("error", "unavailable") if isinstance(info, dict) else "unavailable"
            summaries[provider] = f"{label}: 조회 불가 ({err})"
            continue

        plan = info.get("plan", "unknown")
        status_tag = " [LIMIT REACHED]" if info.get("limit_reached") or not info.get("available", True) else ""
        parts: list[str] = []
        windows = info.get("windows") or {}
        for w_key, w in windows.items():
            rem = w.get("remaining_percent")
            reset_str = _format_duration_minutes(w.get("reset_in_minutes"))
            if reset_str:
                parts.append(f"{w_key} {rem}% 남음 ({reset_str} 후 리셋)")
            else:
                parts.append(f"{w_key} {rem}% 남음")

        model_limits = info.get("model_limits") or {}
        for m_name, m_info in model_limits.items():
            if isinstance(m_info, dict):
                if "remaining_percent" in m_info:
                    parts.append(f"{m_name} {m_info['remaining_percent']}% 남음")
                elif m_info.get("available") is False:
                    avail_str = _format_duration_minutes(m_info.get("available_in_minutes"))
                    if avail_str:
                        parts.append(f"{m_name}: 불가 ({avail_str} 후 가능)")
                    else:
                        parts.append(f"{m_name}: 불가")

        src_tag = f" [{info['source']}]" if info.get("source") not in (None, "live_api") else ""
        body = " | ".join(parts) if parts else "창 정보 없음"
        summaries[provider] = f"{label} ({plan}){status_tag}{src_tag}: {body}"

    return summaries
