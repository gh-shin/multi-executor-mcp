# AGENTS.md — multi-executor-mcp

## Repository Overview

`multi-executor-mcp` is a local stdio MCP server (Python + `mcp.server.fastmcp`, zero extra third-party runtime dependencies) that orchestrates Claude CLI and Codex CLI across 4 asymmetric slots (`implement`, `implement_hard`, `verify`, `oracle`).

## Architecture

- `server.py`: FastMCP entrypoint exposing `run_task`, `get_status`, `list_models`, `set_cooldown`, and `clear_cooldown`.
- `routing.py`: Dynamic config loading (`models.json`), slot fallback chains, cross-model verification logic, cooldown state (`~/.gemini/tmp/executor_state.json`), rate-limit parsing, and usage logging (`~/.gemini/tmp/executor_usage.jsonl`).
- `model_catalog.py`: Discovers available models from local Claude Code (`~/.claude/cache/model-catalog/`) and Codex CLI (`~/.codex/models_cache.json`) caches, and resolves `"auto"` / `"latest"` roles to the newest version per family while honoring explicit user pins.
- `quota.py`: Fetches real-time remaining quota for Claude (`api/oauth/usage`) and Codex (`backend-api/wham/usage`) in parallel, caches results in `~/.gemini/tmp/executor_quota_cache.json` (60s TTL), and falls back safely to stale cache or local Codex session logs.
- `runners.py`: Subprocess wrappers for `claude` and `codex` CLIs, git diff/stat collection, and output trimming.
- `models.json`: Runtime configuration read on every call (defaults to `"auto"` for all 4 roles).
- `test_multi_executor.py`: Unit test suite (`unittest`, isolated via `MULTI_EXECUTOR_STATE_DIR` temp directory; never makes live network calls).

## Development Rules

1. **No extra dependencies**: Keep `routing.py`, `model_catalog.py`, `quota.py`, and `runners.py` on Python stdlib only (`mcp` is only imported in `server.py`).
2. **Never leak secrets or PII**: Never log, return, or write OAuth tokens, refresh tokens, `email`, `user_id`, or `account_id` into MCP responses, logs, or cache files.
3. **Preserve backwards compatibility**: Keep existing `get_status()` keys and zero-argument tool defaults intact when adding new fields or optional arguments.
4. **Latest-by-default, pin-respecting**: Roles set to `"auto"` or `"latest"` must resolve to the newest available model; any explicit model string in `models.json` or `model_override` must be respected verbatim.
5. **Test before committing**:
   ```bash
   python3 -m unittest discover -s . -p 'test_*.py' -v
   ```
