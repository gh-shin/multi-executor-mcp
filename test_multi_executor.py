"""Unit tests for multi-executor MCP routing, externalized config, cooldowns, and fallback logic."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["MULTI_EXECUTOR_STATE_DIR"] = _TMP_DIR.name

import model_catalog  # noqa: E402
import quota  # noqa: E402
import routing  # noqa: E402
import runners  # noqa: E402
import server  # noqa: E402


class TestMultiExecutor(unittest.TestCase):
    def setUp(self) -> None:
        routing.clear_cooldown("all")
        if routing.USAGE_LOG_FILE.exists():
            routing.USAGE_LOG_FILE.unlink()
        cache_path = quota._cache_file()
        if cache_path.exists():
            cache_path.unlink()

    def test_slot_chains_and_cross_verification(self) -> None:
        fake_latest = {
            "claude_standard": "claude-sonnet-5-5",
            "claude_hard": "claude-opus-5-5",
            "codex_standard": "gpt-6.2-sol",
            "codex_oracle": "gpt-6.2-astra",
        }
        with mock.patch.object(model_catalog, "resolve_latest_models", return_value=fake_latest):
            impl = routing.resolve_candidates("implement")
            self.assertEqual([(c.provider, c.model, c.effort) for c in impl], [
                ("claude", "claude-sonnet-5-5", "medium"),
                ("codex", "gpt-6.2-sol", "medium"),
            ])

            hard = routing.resolve_candidates("implement_hard")
            self.assertEqual([(c.provider, c.model, c.effort) for c in hard], [
                ("claude", "claude-opus-5-5", "high"),
                ("codex", "gpt-6.2-sol", "high"),
            ])

            verify_default = routing.resolve_candidates("verify", last_implementer="claude")
            self.assertEqual(verify_default[0].provider, "codex")
            self.assertEqual(verify_default[0].model, "gpt-6.2-sol")

            verify_cross = routing.resolve_candidates("verify", last_implementer="codex")
            self.assertEqual(verify_cross[0].provider, "claude")
            self.assertEqual(verify_cross[0].model, "claude-opus-5-5")
            self.assertTrue(verify_cross[0].readonly)

            oracle = routing.resolve_candidates("oracle")
            self.assertEqual([(c.provider, c.model) for c in oracle], [
                ("codex", "gpt-6.2-astra"),
                ("codex", "gpt-6.2-sol"),
                ("claude", "claude-opus-5-5"),
            ])
            self.assertTrue(all(c.readonly for c in oracle))

            overridden = routing.resolve_candidates("implement", model_override="claude-sonnet-5")
            self.assertEqual(overridden[0].model, "claude-sonnet-5")

    def test_dynamic_model_config_override(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(
                {
                    "models": {
                        "claude_standard": "claude-sonnet-5",
                        "codex_oracle": "gpt-6.3-astra",
                    }
                },
                tf,
            )
            cfg_path = Path(tf.name)
        try:
            with mock.patch.object(routing, "CONFIG_FILE", cfg_path):
                impl = routing.resolve_candidates("implement")
                oracle = routing.resolve_candidates("oracle")
                self.assertEqual(impl[0].model, "claude-sonnet-5")
                self.assertEqual(oracle[0].model, "gpt-6.3-astra")
                self.assertEqual(routing.cooldown_target_for(oracle[0]), "codex:gpt-6.3-astra")
                self.assertEqual(routing.resolve_target_alias("codex_oracle"), "codex:gpt-6.3-astra")
        finally:
            cfg_path.unlink(missing_ok=True)

    def test_rate_limit_detection_and_reset_parsing(self) -> None:
        self.assertTrue(routing.is_rate_limit_error("You have hit your usage limit. Try again in 2h 15m."))
        self.assertTrue(routing.is_rate_limit_error("HTTP 429 Too Many Requests"))
        self.assertFalse(routing.is_rate_limit_error("SyntaxError: invalid syntax"))

        now = 1_700_000_000.0
        parsed = routing.parse_reset_epoch("Try again in 1h 10m", now=now)
        self.assertEqual(parsed, int(now + 70 * 60 + 60))

        default_parsed = routing.parse_reset_epoch("Rate limit exceeded", now=now)
        self.assertEqual(default_parsed, int(now + routing.DEFAULT_COOLDOWN_SECONDS))

    def test_astra_cooldown_does_not_block_sol(self) -> None:
        future = int(time.time() + 1800)
        routing.set_cooldown("codex_oracle", future, reason="astra quota")
        oracle_chain = routing.resolve_candidates("oracle")
        self.assertIsNotNone(routing.get_active_cooldown(oracle_chain[0]))
        self.assertIsNone(routing.get_active_cooldown(oracle_chain[1]))

    def test_oracle_fallback_astra_to_sol_and_cooldown_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as workdir:
            calls = []

            def fake_exec(candidate, prompt, workdir, session_id=None, timeout_seconds=600):
                calls.append((candidate.provider, candidate.model, prompt[:30]))
                if candidate.role == "codex_oracle":
                    return runners.RunResult(
                        ok=False,
                        rate_limited=True,
                        summary="",
                        error="Usage limit reached. Try again in 1h.",
                        session_id=None,
                        duration_sec=1.2,
                    )
                return runners.RunResult(
                    ok=True,
                    rate_limited=False,
                    summary="Root cause identified.",
                    error="",
                    session_id="sess-123",
                    duration_sec=3.4,
                )

            with mock.patch.object(server, "execute_candidate", side_effect=fake_exec):
                raw = server.run_task(slot="oracle", prompt="Analyze bug", workdir=workdir)
                data = json.loads(raw)

            self.assertEqual(data["status"], "ok")
            self.assertEqual(data["provider_used"], "codex")
            self.assertEqual(data["model_used"], "gpt-6.2-sol")
            self.assertTrue(data["fallback_used"])
            self.assertEqual(len(calls), 2)
            self.assertTrue(calls[0][2].startswith("[ORACLE MODE"))

            status = json.loads(server.get_status(include_live_quota=False))
            self.assertIn("codex:gpt-6.2-astra", status["active_cooldowns"])
            self.assertNotIn("codex", status["active_cooldowns"])
            self.assertEqual(status["usage"]["5h"]["total"], 2)
            self.assertNotIn("quotas", status)

    def test_all_rate_limited_returns_fallback_to_agy(self) -> None:
        future = int(time.time() + 1800)
        routing.set_cooldown("claude", future, reason="limit")
        routing.set_cooldown("codex", future, reason="limit")
        with tempfile.TemporaryDirectory() as workdir:
            raw = server.run_task(slot="implement", prompt="Add feature", workdir=workdir)
            data = json.loads(raw)
        self.assertEqual(data["status"], "fallback_to_agy")
        self.assertEqual(len(data["attempts"]), 2)

    def test_parse_claude_usage_response(self) -> None:
        now = 1_796_740_000.0
        payload = {
            "five_hour": {
                "utilization": 14.0,
                "utilization_precise": 13.5,
                "resets_at": "2026-12-08T17:20:00+00:00",
                "locked_reason": None,
            },
            "seven_day": {
                "utilization": 2.0,
                "utilization_precise": 1.7,
                "resets_at": "2026-12-15T02:00:00+00:00",
                "locked_reason": None,
            },
            "seven_day_sonnet": {
                "utilization": 25.0,
                "resets_at": "2026-12-15T02:00:00+00:00",
            },
            "extra_usage": {
                "is_enabled": False,
                "monthly_limit": 0,
                "used_credits": 0.0,
                "currency": "USD",
                "spend_limit_reached": False,
            },
        }
        parsed = quota.parse_claude_usage_response(
            payload,
            oauth_meta={"subscriptionType": "max", "rateLimitTier": "default_claude_max_5x"},
            now=now,
        )
        self.assertTrue(parsed["ok"])
        self.assertTrue(parsed["available"])
        self.assertEqual(parsed["plan"], "max")
        self.assertEqual(parsed["windows"]["5h"]["used_percent"], 13.5)
        self.assertEqual(parsed["windows"]["5h"]["remaining_percent"], 86.5)
        self.assertEqual(parsed["windows"]["7d"]["remaining_percent"], 98.3)
        self.assertEqual(parsed["model_limits"]["sonnet_7d"]["remaining_percent"], 75.0)

    def test_parse_codex_usage_response_strips_pii(self) -> None:
        now = 1_796_734_311.0
        payload = {
            "user_id": "user-secret",
            "account_id": "acct-secret",
            "email": "secret@example.com",
            "plan_type": "plus",
            "rate_limit": {
                "allowed": False,
                "limit_reached": True,
                "primary_window": {
                    "used_percent": 0,
                    "limit_window_seconds": 18000,
                    "reset_after_seconds": 18000,
                    "reset_at": 1796752311,
                },
                "secondary_window": {
                    "used_percent": 100,
                    "limit_window_seconds": 604800,
                    "reset_after_seconds": 163720,
                    "reset_at": 1796898030,
                },
            },
            "model_usage": {
                "gpt-6-astra": {
                    "available": False,
                    "available_at": "2026-12-10T10:20:31+00:00",
                    "credits_would_enable": True,
                }
            },
            "credits": {
                "has_credits": False,
                "unlimited": False,
                "balance": "0",
            },
        }
        parsed = quota.parse_codex_usage_response(payload, now=now)
        serialized = json.dumps(parsed)
        self.assertNotIn("secret@example.com", serialized)
        self.assertNotIn("user-secret", serialized)
        self.assertNotIn("acct-secret", serialized)
        self.assertTrue(parsed["ok"])
        self.assertFalse(parsed["available"])
        self.assertTrue(parsed["limit_reached"])
        self.assertEqual(parsed["windows"]["5h"]["remaining_percent"], 100.0)
        self.assertEqual(parsed["windows"]["7d"]["remaining_percent"], 0.0)
        self.assertFalse(parsed["model_limits"]["gpt-6-astra"]["available"])

    def test_quota_cache_and_force_refresh_and_status_summary(self) -> None:
        claude_calls = 0
        codex_calls = 0

        def fake_claude(now=None, stale_cache=None):
            nonlocal claude_calls
            claude_calls += 1
            return {
                "ok": True,
                "source": "live_api",
                "fetched_at": "2026-12-08 21:55:00",
                "plan": "max",
                "available": True,
                "limit_reached": False,
                "windows": {
                    "5h": {"used_percent": 13.5, "remaining_percent": 86.5, "reset_in_minutes": 265.0},
                    "7d": {"used_percent": 1.7, "remaining_percent": 98.3, "reset_in_minutes": 9425.0},
                },
            }

        def fake_codex(now=None, stale_cache=None):
            nonlocal codex_calls
            codex_calls += 1
            return {
                "ok": True,
                "source": "live_api",
                "fetched_at": "2026-12-08 21:55:00",
                "plan": "plus",
                "available": False,
                "limit_reached": True,
                "windows": {
                    "5h": {"used_percent": 0.0, "remaining_percent": 100.0, "reset_in_minutes": 300.0},
                    "7d": {"used_percent": 100.0, "remaining_percent": 0.0, "reset_in_minutes": 2728.0},
                },
                "model_limits": {
                    "gpt-6-astra": {"available": False, "available_in_minutes": 2728.0}
                },
            }

        with (
            mock.patch.object(quota, "fetch_claude_quota", side_effect=fake_claude),
            mock.patch.object(quota, "fetch_codex_quota", side_effect=fake_codex),
        ):
            first = json.loads(server.get_status(include_live_quota=True, force_refresh=False))
            second = json.loads(server.get_status(include_live_quota=True, force_refresh=False))
            third = json.loads(server.get_status(include_live_quota=True, force_refresh=True))

        self.assertEqual(claude_calls, 2)
        self.assertEqual(codex_calls, 2)
        self.assertEqual(first["quotas"]["claude"]["source"], "live_api")
        self.assertEqual(second["quotas"]["claude"]["source"], "cache")
        self.assertEqual(third["quotas"]["claude"]["source"], "live_api")
        self.assertIn("86.5% 남음", first["summary"]["claude"])
        self.assertIn("LIMIT REACHED", first["summary"]["codex"])
        self.assertIn("gpt-6-astra: 불가", first["summary"]["codex"])

    def test_claude_429_falls_back_to_stale_cache(self) -> None:
        import urllib.error

        stale = {
            "ok": True,
            "source": "live_api",
            "plan": "max",
            "available": True,
            "windows": {"5h": {"used_percent": 20.0, "remaining_percent": 80.0}},
        }
        err_429 = urllib.error.HTTPError(quota.CLAUDE_USAGE_URL, 429, "Too Many Requests", {}, None)
        with (
            mock.patch.object(quota, "_load_claude_oauth", return_value={"accessToken": "tok"}),
            mock.patch.object(quota, "_http_get_json", side_effect=err_429),
        ):
            res = quota.fetch_claude_quota(stale_cache=stale)
        self.assertTrue(res["ok"])
        self.assertEqual(res["source"], "stale_cache")
        self.assertIn("429", res["warning"])

    def test_codex_session_fallback_when_api_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sess_dir = Path(tmp) / "2026" / "12" / "08"
            sess_dir.mkdir(parents=True)
            rollout = sess_dir / "rollout-test.jsonl"
            rollout.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-08T12:00:00Z",
                        "payload": {
                            "rate_limits": {
                                "limit_id": "codex",
                                "plan_type": "plus",
                                "primary": {"used_percent": 35.0, "window_minutes": 300, "resets_at": 1796800000},
                                "secondary": {"used_percent": 80.0, "window_minutes": 10080, "resets_at": 1796900000},
                            }
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with (
                mock.patch.object(quota, "_load_codex_auth", return_value=(None, None)),
                mock.patch.object(quota, "CODEX_SESSIONS_DIR", Path(tmp)),
            ):
                res = quota.fetch_codex_quota(now=1796790000.0)
            self.assertTrue(res["ok"])
            self.assertEqual(res["source"], "session_cache")
            self.assertEqual(res["windows"]["5h"]["remaining_percent"], 65.0)
            self.assertEqual(res["windows"]["7d"]["remaining_percent"], 20.0)

    def test_model_catalog_prefers_latest_and_lists_models(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            claude_dir = Path(tmp) / "claude"
            claude_dir.mkdir()
            (claude_dir / "test-cc.json").write_text(
                json.dumps(
                    {
                        "catalog": {
                            "config": {
                                "models": [
                                    {"id": "claude-sonnet-5", "name": "Sonnet 5", "section": "overflow"},
                                    {"id": "claude-sonnet-5-5", "name": "Sonnet 5.5", "section": "main"},
                                    {"id": "claude-opus-5-5", "name": "Opus 5.5", "section": "main"},
                                    {"id": "claude-opus-4-8", "name": "Opus 4.8", "section": "overflow"},
                                ]
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            codex_cache = Path(tmp) / "models_cache.json"
            codex_cache.write_text(
                json.dumps(
                    {
                        "models": [
                            {"slug": "gpt-6-astra", "visibility": "list", "priority": 6},
                            {"slug": "gpt-6.2-astra", "visibility": "list", "priority": 2},
                            {"slug": "gpt-6.1-sol", "visibility": "list", "priority": 5},
                            {"slug": "gpt-6.2-sol", "visibility": "list", "priority": 1},
                            {"slug": "gpt-reserve", "visibility": "hide", "priority": 4},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.object(model_catalog, "CLAUDE_CATALOG_DIR", claude_dir),
                mock.patch.object(model_catalog, "CODEX_MODELS_CACHE", codex_cache),
            ):
                resolved = model_catalog.resolve_role_models(
                    {
                        "claude_standard": "auto",
                        "claude_hard": "auto",
                        "codex_standard": "auto",
                        "codex_oracle": "auto",
                    }
                )
                self.assertEqual(resolved["claude_standard"], "claude-sonnet-5-5")
                self.assertEqual(resolved["claude_hard"], "claude-opus-5-5")
                self.assertEqual(resolved["codex_standard"], "gpt-6.2-sol")
                self.assertEqual(resolved["codex_oracle"], "gpt-6.2-astra")

                pinned = model_catalog.resolve_role_models({"codex_oracle": "gpt-6-astra"})
                self.assertEqual(pinned["codex_oracle"], "gpt-6-astra")
                self.assertEqual(pinned["codex_standard"], "gpt-6.2-sol")

                listed = json.loads(server.list_models(include_hidden=False))
                self.assertEqual(listed["claude"]["count"], 2)
                self.assertEqual(listed["codex"]["count"], 4)
                self.assertEqual(listed["resolved_defaults"]["codex_oracle"]["resolved"], "gpt-6.2-astra")

                listed_all = json.loads(server.list_models(include_hidden=True))
                self.assertEqual(listed_all["claude"]["count"], 4)
                self.assertEqual(listed_all["codex"]["count"], 5)


if __name__ == "__main__":
    unittest.main()
