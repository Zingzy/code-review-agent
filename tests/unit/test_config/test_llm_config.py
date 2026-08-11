"""Tests for tier-aware LLM configuration."""

from app.config.settings import LLMConfig


def test_llm_config_defaults():
    cfg = LLMConfig()
    assert cfg.model == "openai/gpt-4o"
    assert cfg.fallback_models == []
    assert cfg.tiers == {}
    assert cfg.request_timeout == 120
    assert cfg.max_retries == 2


def test_model_for_returns_tier_override():
    cfg = LLMConfig(
        model="openai/gpt-4o",
        tiers={"synthesis": "anthropic/claude-sonnet-4-5"},
    )
    assert cfg.model_for("synthesis") == "anthropic/claude-sonnet-4-5"


def test_model_for_falls_back_to_default_model():
    cfg = LLMConfig(model="ollama/qwen3", tiers={})
    assert cfg.model_for("review") == "ollama/qwen3"
