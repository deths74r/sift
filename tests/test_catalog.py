"""Tests for ModelCatalogService: discovery, Antigravity parsing, profile preservation, validation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sift.catalog import ModelCatalogService, group_antigravity_models, parse_agy_models_output
from sift.config import WorkerConfig
from sift.errors import ErrorCode, SiftError


def test_parse_antigravity_tab_and_tty_output():
    tab_out = (
        "gemini-4-neon-high\tGemini Neon (High)\n"
        "gemini-4-neon-low\tGemini Neon (Low)\n"
        "gemini-4-hydrogen-low\tGemini Hydrogen (Low)\n"
        "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
    )
    entries = parse_agy_models_output(tab_out)
    grouped = group_antigravity_models(entries)
    by_id = {g.model_id: g for g in grouped}
    assert "gemini-4-neon" in by_id
    assert by_id["gemini-4-neon"].section == "main"
    assert by_id["gemini-4-neon"].supported_efforts == ["low", "high"]
    assert "gemini-4-neon-high" in (by_id["gemini-4-neon"].aliases or [])
    assert by_id["claude-opus-5-5"].section == "overflow"

    tty_out = (
        "Fetching available models...\n"
        "MODEL                   NAME\n"
        "--------------------    ----------------------\n"
        "gemini-4-carbon-medium  Gemini Carbon (Medium)\n"
        "gemini-4-carbon-high    Gemini Carbon (High)\n"
    )
    tty_grouped = group_antigravity_models(parse_agy_models_output(tty_out))
    assert len(tty_grouped) == 1
    assert tty_grouped[0].model_id == "gemini-4-carbon"
    assert tty_grouped[0].supported_efforts == ["medium", "high"]


def test_catalog_discovery_profile_preservation_and_validation(sift_env):
    svc = sift_env["service"]
    home: Path = sift_env["home_dir"]

    # Seed Claude local catalog & settings
    cc_dir = home / ".claude" / "cache" / "model-catalog"
    cc_dir.mkdir(parents=True)
    (cc_dir / "abc-cc.json").write_text(
        json.dumps(
            {
                "version": 2,
                "catalog": {
                    "config": {
                        "models": [
                            {
                                "id": "claude-opus-5-6",
                                "name": "Opus 5.6",
                                "section": "main",
                                "runtime": {
                                    "max_input_tokens": 1000000,
                                    "max_output_tokens": 128000,
                                    "effort_levels": ["low", "medium", "high", "max"],
                                    "default_effort": "medium",
                                },
                            },
                            {
                                "id": "claude-haiku-5-5",
                                "name": "Haiku 5.5",
                                "section": "main",
                                "runtime": {
                                    "effort_levels": ["low", "medium"],
                                    "default_effort": "low",
                                },
                            },
                        ],
                        "provider_alias_targets": {
                            "opus": {"default": "claude-opus-5-6"},
                            "haiku": {"default": "claude-haiku-5-5"},
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (home / ".claude" / "settings.json").write_text(json.dumps({"model": "opus"}), encoding="utf-8")

    # Seed Codex local catalog & config
    cx_dir = home / ".codex"
    cx_dir.mkdir(parents=True)
    (cx_dir / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "gpt-6.3-astra",
                        "display_name": "GPT-6.3-Astra",
                        "description": "Flagship coding model",
                        "default_reasoning_level": "medium",
                        "supported_reasoning_levels": [
                            {"effort": "low"},
                            {"effort": "medium"},
                            {"effort": "high"},
                            {"effort": "xhigh"},
                        ],
                        "visibility": "list",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (cx_dir / "config.toml").write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")

    # Seed Antigravity local cache
    svc.paths.antigravity_models_cache_path.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [
                    {"slug": "gemini-4-hydrogen-low", "display_name": "Gemini Hydrogen (Low)"},
                    {"slug": "gemini-4-hydrogen-high", "display_name": "Gemini Hydrogen (High)"},
                ],
            }
        ),
        encoding="utf-8",
    )

    # Initial sync & list
    avail = svc.list_available_models()
    ids = {(m.provider, m.model_id) for m in avail["models"]}
    assert ("claude", "claude-opus-5-6") in ids
    assert ("codex", "gpt-6.3-astra") in ids
    assert ("antigravity", "gemini-4-hydrogen") in ids
    assert len(avail["unprofiled_main_models"]) >= 3

    # Save a researched profile and verify re-sync preserves it completely
    svc.upsert_model_profile(
        actor="claude",
        provider="codex",
        model_id="gpt-6.3-astra",
        profile_summary="Strong deep refactoring & concurrency auditor",
        strengths=["deep reasoning", "low regression rate"],
        weaknesses=["slower at xhigh"],
        recommended_tasks=["architecture review", "hard bug fixes"],
        speed_tier="medium",
        cost_tier="high",
        effort_by_task={"review": "high", "quick_check": "low"},
        source_urls=["https://example.invalid/codex-models"],
    )
    svc.catalog.sync_local_catalogs(refresh_antigravity=False)
    refreshed = {
        (m.provider, m.model_id): m
        for m in svc.catalog.list_models(sync_passive=False)
    }
    codex_rec = refreshed[("codex", "gpt-6.3-astra")]
    assert codex_rec.profile_summary == "Strong deep refactoring & concurrency auditor"
    assert codex_rec.strengths == ["deep reasoning", "low regression rate"]
    assert codex_rec.source_urls == ["https://example.invalid/codex-models"]
    assert codex_rec.profiled_at is not None

    # Alias resolution + automatic effort inference for Antigravity
    wcfg = WorkerConfig(
        enabled=True,
        allowed_models={"claude": ["claude-opus-5-6"]},
        max_effort="high",
    )
    m_agy, e_agy = svc.catalog.validate_and_resolve_selection(
        "antigravity", "gemini-4-hydrogen-low", None, wcfg
    )
    assert m_agy == "gemini-4-hydrogen"
    assert e_agy == "low"

    # Claude alias resolves to canonical model_id and passes allowlist
    m_cc, e_cc = svc.catalog.validate_and_resolve_selection("claude", "opus", "high", wcfg)
    assert m_cc == "claude-opus-5-6"
    assert e_cc == "high"

    # Flag-like injection string rejected
    with pytest.raises(SiftError) as inj_err:
        svc.catalog.validate_and_resolve_selection("claude", "--dangerously-skip-permissions", None, wcfg)
    assert inj_err.value.code == ErrorCode.MODEL_VALIDATION_ERROR

    # Model outside allowed_models rejected
    with pytest.raises(SiftError) as allow_err:
        svc.catalog.validate_and_resolve_selection("claude", "haiku", "low", wcfg)
    assert allow_err.value.code == ErrorCode.MODEL_VALIDATION_ERROR

    # Effort exceeding worker.max_effort rejected
    with pytest.raises(SiftError) as cap_err:
        svc.catalog.validate_and_resolve_selection("codex", "gpt-6.3-astra", "xhigh", wcfg)
    assert cap_err.value.code == ErrorCode.MODEL_VALIDATION_ERROR

    # Unknown model rejected
    with pytest.raises(SiftError) as unk_err:
        svc.catalog.validate_and_resolve_selection("codex", "nonexistent-model-99", "low", wcfg)
    assert unk_err.value.code == ErrorCode.MODEL_VALIDATION_ERROR
