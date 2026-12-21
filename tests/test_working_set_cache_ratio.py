"""Tests for provider-scoped, variable cache_ratio resolution and logging."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from toolrecall.proxy import working_set_policy as wsp


def test_builtin_provider_cache_ratio_scopes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TOOLRECALL_WORKING_SET_CACHE_RATIO", raising=False)
    empty_cfg: dict[str, object] = {}

    assert wsp.resolve_cache_ratio(cfg=empty_cfg, provider_hint="DeepInfra") == (
        0.03,
        "provider:deepinfra",
    )
    assert wsp.resolve_cache_ratio(cfg=empty_cfg, model="deepseek/deepseek-v4.1-flash-1214") == (
        0.03,
        "provider:deepseek",
    )
    assert wsp.resolve_cache_ratio(cfg=empty_cfg, is_anthropic=True, is_1h_ttl=False) == (
        0.10,
        "provider:anthropic_5m",
    )
    assert wsp.resolve_cache_ratio(cfg=empty_cfg, is_anthropic=True, is_1h_ttl=True) == (
        0.10,
        "provider:anthropic_1h",
    )
    assert wsp.resolve_cache_ratio(
        cfg=empty_cfg, model="gpt-4o", upstream_host="api.openai.com"
    ) == (0.25, "provider:openai")
    assert wsp.resolve_cache_ratio(cfg=empty_cfg, model="gemini-2.5-pro") == (
        0.25,
        "provider:google_gemini",
    )
    assert wsp.resolve_cache_ratio(cfg=empty_cfg, model="grok-3", upstream_host="api.x.ai") == (
        0.25,
        "provider:xai",
    )
    assert wsp.resolve_cache_ratio(cfg=empty_cfg, model="custom-local-model") == (
        0.10,
        "provider:default_openai_compat",
    )


def test_cache_ratio_override_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TOOLRECALL_WORKING_SET_CACHE_RATIO", raising=False)
    cfg = {
        "cache_ratio": 0.15,
        "provider_cache_ratios": {
            "DeepInfra": 0.04,
            "openai": 0.20,
        },
    }
    explicit = frozenset({"cache_ratio", "provider_cache_ratios"})

    # Built-in default when neither override matches
    assert wsp.resolve_cache_ratio(cfg={}, model="deepseek/deepseek-v4.1-flash-1214") == (
        0.03,
        "provider:deepseek",
    )
    # Scalar cache_ratio beats built-in default
    assert wsp.resolve_cache_ratio(
        cfg={"cache_ratio": 0.15},
        explicit_keys=frozenset({"cache_ratio"}),
        model="deepseek/deepseek-v4.1-flash-1214",
    ) == (0.15, "config:cache_ratio")
    # provider_cache_ratios map beats scalar cache_ratio (case-insensitive)
    assert wsp.resolve_cache_ratio(
        cfg=cfg,
        explicit_keys=explicit,
        provider_hint="deepinfra",
        model="deepseek/deepseek-v4.1-flash-1214",
    ) == (0.04, "config:provider_cache_ratios[DeepInfra]")
    # Environment variable beats everything
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_CACHE_RATIO", "0.02")
    assert wsp.resolve_cache_ratio(
        cfg=cfg,
        explicit_keys=explicit,
        provider_hint="deepinfra",
        model="deepseek/deepseek-v4.1-flash-1214",
    ) == (0.02, "env:TOOLRECALL_WORKING_SET_CACHE_RATIO")


def test_maybe_working_set_body_uses_provider_scope_and_logs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TOOLRECALL_WORKING_SET_CACHE_RATIO", raising=False)
    monkeypatch.delenv("TOOLRECALL_WORKING_SET_SWITCHBACK_SALT", raising=False)
    monkeypatch.setenv("TOOLRECALL_DATA_DIR", str(tmp_path))
    decisions_path = tmp_path / "working_set_decisions.jsonl"
    state_path = tmp_path / "working_set_state.json"
    cfg_path = tmp_path / "working_set.json"
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_DECISIONS", str(decisions_path))
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_STATE", str(state_path))
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_CONFIG", str(cfg_path))
    monkeypatch.setenv("TOOLRECALL_FORWARD_WORKING_SET", "true")

    # Configure thresholds so one clean read (~10k tok) faces a large tail (~25k tok).
    # At r=0.10 x 20 turns: saved*0.10*20 = 20k vs tail*0.90 = 22.5k (close) —
    # tune exact sizes: 10k saved, 18k tail ->
    #   r=0.10: payback = 10k * 0.10 * 20 = 20,000 >= bust = 18k * 0.90 = 16,200 (ALLOWED)
    #   r=0.03: payback = 10k * 0.03 * 20 =  6,000 <  bust = 18k * 0.97 = 17,460 (REFUSED)
    cfg_path.write_text(
        json.dumps(
            {
                "enabled": True,
                "trigger_tokens": 1000,
                "target_tokens": 1000,
                "min_batch_tokens": 500,
                "protect_last": 1,
                "expected_turns": 20,
                "evict_ephemeral": True,
                "evict_superseded_files": True,
                "min_ephemeral_chars": 384,
            }
        ),
        encoding="utf-8",
    )

    body_dict = {
        "model": "deepseek/deepseek-v4.1-flash-1214",
        "provider": {"order": ["DeepInfra"], "allow_fallbacks": False},
        "messages": [
            {"role": "system", "content": "sys"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"a.py"}'},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "name": "read_file",
                "content": "a" * 40_000,  # ~10,000 tokens
            },
            {"role": "user", "content": "t" * 72_000},  # ~18,000 tokens tail
        ],
    }
    raw = json.dumps(body_dict).encode("utf-8")

    # Under DeepInfra's built-in 0.03 ratio, this borderline cut is refused and labeled.
    out_refused, st_refused = wsp._maybe_working_set_body(
        raw, "/v1/chat/completions", upstream_host="openrouter.ai"
    )
    assert out_refused == raw
    assert st_refused is None

    rows = [json.loads(ln) for ln in decisions_path.read_text(encoding="utf-8").splitlines() if ln]
    assert rows, "expected refusal decision logged"
    last = rows[-1]
    assert last["allowed"] is False
    assert last["cache_ratio"] == 0.03
    assert last["cache_ratio_scope"] == "provider:deepinfra"
    assert "provider:deepinfra" in last["reason"]
    assert "r=0.03" in last["reason"]

    # Confirm the exact same payload passes when cache_ratio is explicitly 0.10.
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_CACHE_RATIO", "0.10")
    out_allowed, st_allowed = wsp._maybe_working_set_body(
        raw, "/v1/chat/completions", upstream_host="openrouter.ai"
    )
    assert out_allowed != raw
    assert st_allowed is not None
    assert st_allowed["cache_ratio"] == 0.10
    assert st_allowed["cache_ratio_scope"] == "env:TOOLRECALL_WORKING_SET_CACHE_RATIO"


def test_observed_cache_ratio_recovers_deepinfra_and_rejects_noisy_mix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TOOLRECALL_WORKING_SET_CACHE_RATIO", raising=False)
    wsp.clear_observed_cache_ratios()

    # Exact DeepInfra rates: $0.098 fresh, $0.00294 cached (r=0.03), $0.294 completion per Mtok
    c_fresh, c_cached, c_compl = 0.098e-6, 0.00294e-6, 0.294e-6
    samples = [
        (50_000, 0, 500),
        (30_000, 20_000, 800),
        (10_000, 50_000, 400),
        (5_000, 80_000, 1200),
        (2_000, 100_000, 300),
        (40_000, 10_000, 900),
        (8_000, 90_000, 600),
        (3_000, 120_000, 1500),
        (15_000, 60_000, 700),
        (1_000, 140_000, 400),
    ]
    # Cold start: < 8 samples returns None
    for fr, ca, co in samples[:5]:
        cost = fr * c_fresh + ca * c_cached + co * c_compl
        wsp.record_observed_cost_sample(
            upstream_host="openrouter.ai",
            model="deepseek/deepseek-v4.1-flash-1214",
            provider="DeepInfra",
            fresh_tokens=fr,
            cache_read_tokens=ca,
            completion_tokens=co,
            cost_usd=cost,
        )
    assert (
        wsp.get_observed_cache_ratio(
            upstream_host="openrouter.ai",
            model="deepseek/deepseek-v4.1-flash-1214",
            provider="DeepInfra",
        )
        is None
    )

    # Feed remaining samples -> recovers r=0.03 within tolerance
    for fr, ca, co in samples[5:]:
        cost = fr * c_fresh + ca * c_cached + co * c_compl
        wsp.record_observed_cost_sample(
            upstream_host="openrouter.ai",
            model="deepseek/deepseek-v4.1-flash-1214",
            provider="DeepInfra",
            fresh_tokens=fr,
            cache_read_tokens=ca,
            completion_tokens=co,
            cost_usd=cost,
        )
    obs = wsp.get_observed_cache_ratio(
        upstream_host="openrouter.ai",
        model="deepseek/deepseek-v4.1-flash-1214",
        provider="DeepInfra",
    )
    assert obs is not None
    r_val, r_scope = obs
    assert abs(r_val - 0.03) < 0.01
    assert r_scope == "observed:DeepInfra:deepseek/deepseek-v4.1-flash-1214"

    # Precedence: observed beats built-in default, but config/env override observed
    resolved_obs = wsp.resolve_cache_ratio(
        cfg={},
        upstream_host="openrouter.ai",
        model="deepseek/deepseek-v4.1-flash-1214",
        provider_hint="DeepInfra",
    )
    assert abs(resolved_obs[0] - 0.03) < 0.01
    assert resolved_obs[1] == "observed:DeepInfra:deepseek/deepseek-v4.1-flash-1214"

    resolved_cfg = wsp.resolve_cache_ratio(
        cfg={"cache_ratio": 0.12},
        explicit_keys=frozenset({"cache_ratio"}),
        upstream_host="openrouter.ai",
        model="deepseek/deepseek-v4.1-flash-1214",
        provider_hint="DeepInfra",
    )
    assert resolved_cfg == (0.12, "config:cache_ratio")

    # Mixed 6x provider routing under one key has high residual -> rejected (returns None)
    mixed = [
        (fr, ca, co, (fr * c_fresh + ca * c_cached + co * c_compl) * (6.0 if i % 2 else 1.0))
        for i, (fr, ca, co) in enumerate(samples)
    ]
    assert wsp.estimate_observed_cache_ratio(mixed) is None
    wsp.clear_observed_cache_ratios()
