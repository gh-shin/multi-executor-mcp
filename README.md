# multi-executor-mcp

Model Context Protocol (MCP) server that routes coding, verification, and high-stakes architectural reasoning across **Claude CLI** and **Codex CLI** with 4-tier asymmetric slots, automatic latest-model discovery, live remaining-quota visibility, cooldown tracking, and quota-aware fallback.

## Features

- **4-Tier Asymmetric Slot Routing (`run_task`)**
  - `implement`: Standard implementation, refactoring, and tests (`claude_standard` → `codex_standard` → caller fallback)
  - `implement_hard`: Complex multi-file architecture and core logic (`claude_hard` → `codex_standard` → caller fallback)
  - `verify`: Batch `git diff` review & spec audit with automatic cross-model verification (`codex_standard` ↔ `claude_hard`, read-only)
  - `oracle`: Single-shot read-only deep reasoning for high-stakes design or root-cause diagnosis (`codex_oracle` → `codex_standard` → `claude_hard`)
- **Automatic Latest-Model Selection (`list_models` + `models.json`)**
  - By default (`"auto"` in `models.json`), each role automatically resolves to the latest available model discovered from local Claude Code (`~/.claude/cache/model-catalog/`) and Codex CLI (`~/.codex/models_cache.json`) caches (e.g., `claude-sonnet-5-5`, `claude-opus-5-5`, `gpt-6.2-sol`, `gpt-6.2-astra`).
  - Pin any role in `models.json` or pass `model_override` to `run_task` to override the automatic selection.
  - Changes to `models.json` are read dynamically without restarting the MCP server.
- **Live Remaining-Usage Status (`get_status`)**
  - Queries Claude OAuth usage (`https://api.anthropic.com/api/oauth/usage`) and Codex usage (`https://chatgpt.com/backend-api/wham/usage`) in parallel with a 60-second TTL cache (`MULTI_EXECUTOR_QUOTA_CACHE_TTL`).
  - Reports 5h/7d remaining percentages, reset countdowns, model-specific availability (e.g., `gpt-6-astra`), active cooldowns, and local 5h/24h/7d call statistics.
  - Strips all tokens and PII (`email`, `user_id`, `account_id`) from outputs and cache files; falls back gracefully to stale cache or local Codex session logs on transient errors.
- **Isolated Cooldowns (`set_cooldown` / `clear_cooldown`)**
  - Automatically detects rate-limit responses, parses reset timestamps, and falls back to the next candidate.
  - Roles listed in `isolated_cooldown_roles` (default: `["codex_oracle"]`) track model-specific cooldowns so oracle exhaustion does not block standard Codex slots.

## Requirements

- Python 3.10+ with `mcp` (`FastMCP`) installed
- Local `claude` CLI and/or `codex` CLI authenticated on the host machine

## Installation & Symlink Setup

```bash
git clone https://github.com/gh-shin/multi-executor-mcp.git ~/works/gh-agents/mcp/multi-executor-mcp
ln -sfn ~/works/gh-agents/mcp/multi-executor-mcp ~/.gemini/antigravity/scratch/multi-executor-mcp
```

Example MCP configuration (`~/.gemini/config/mcp_config.json`):

```json
{
  "mcpServers": {
    "multi-executor": {
      "command": "python3",
      "args": [
        "/Users/<you>/.gemini/antigravity/scratch/multi-executor-mcp/server.py"
      ],
      "env": {
        "CLAUDE_BIN": "/opt/homebrew/bin/claude",
        "CODEX_BIN": "/opt/homebrew/bin/codex",
        "MULTI_EXECUTOR_CONFIG": "/Users/<you>/.gemini/antigravity/scratch/multi-executor-mcp/models.json"
      }
    }
  }
}
```

## MCP Tools

| Tool | Description |
| :--- | :--- |
| `run_task` | Execute a prompt on a slot (`implement`, `implement_hard`, `verify`, `oracle`) with optional `model_override`, `effort_override`, `diff_base`, `last_implementer`, and `session_id`. |
| `get_status` | Return active resolved models, live per-agent remaining usage (`summary` & `quotas`), active cooldowns, slot chains, and 5h/24h/7d call counts. Accepts `include_live_quota` (default `true`) and `force_refresh` (default `false`). |
| `list_models` | List discovered Claude and Codex models and show how each role's `"auto"` or pinned config resolves. Accepts `include_hidden` (default `false`). |
| `set_cooldown` | Manually place a provider (`claude`, `codex`), role alias (`codex_oracle`), or `provider:model` into cooldown. |
| `clear_cooldown` | Clear cooldowns for a target or `"all"`. |

## Testing

```bash
python3 -m unittest discover -s . -p 'test_*.py' -v
```
