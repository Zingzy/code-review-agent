"""Tests for the LiteLLM-backed LLM service."""

from unittest.mock import AsyncMock

import pytest

from app.config.settings import LLMConfig
from app.models.database import IssueSeverity, IssueType
from app.services.llm_service import AIAnalysisIssue, AIAnalysisResult, LLMService
from app.utils.exceptions import LLMAnalysisError


def make_service(mock_create, config=None) -> LLMService:
    """Build an LLMService without touching global settings/config.toml."""
    service = LLMService.__new__(LLMService)
    service.config = config or LLMConfig(model="openai/test-model")
    service.client = AsyncMock()
    service.client.chat.completions.create = mock_create
    return service


def issue() -> AIAnalysisIssue:
    return AIAnalysisIssue(
        type=IssueType.BUG,
        severity=IssueSeverity.HIGH,
        line=3,
        description="off-by-one",
        suggestion="use range(n)",
    )


def test_issue_defaults_include_pipeline_fields():
    dumped = issue().model_dump()
    assert dumped["confidence"] == 1.0
    assert dumped["is_question"] is False
    assert dumped["verified"] is False


@pytest.mark.asyncio
async def test_analyze_code_returns_issue_dicts():
    mock_create = AsyncMock(return_value=AIAnalysisResult(issues=[issue()]))
    service = make_service(mock_create)

    result = await service.analyze_code("a.py", "print(1)", "comprehensive")

    assert result == [issue().model_dump()]


@pytest.mark.asyncio
async def test_analyze_code_raises_llm_analysis_error_on_provider_failure():
    mock_create = AsyncMock(side_effect=RuntimeError("rate limited"))
    service = make_service(mock_create)

    with pytest.raises(LLMAnalysisError):
        await service.analyze_code("a.py", "print(1)", "comprehensive")


@pytest.mark.asyncio
async def test_analyze_code_uses_tier_model():
    mock_create = AsyncMock(return_value=AIAnalysisResult(issues=[]))
    config = LLMConfig(
        model="openai/test-model", tiers={"review": "anthropic/tier-model"}
    )
    service = make_service(mock_create, config=config)

    await service.analyze_code("a.py", "print(1)", "comprehensive", tier="review")

    assert mock_create.call_args.kwargs["model"] == "anthropic/tier-model"


@pytest.mark.asyncio
async def test_structured_passes_shared_call_kwargs():
    mock_create = AsyncMock(return_value=AIAnalysisResult(issues=[issue()]))
    config = LLMConfig(
        model="openai/test-model",
        tiers={"profile": "openai/profile-model"},
        fallback_models=["openai/backup"],
        request_timeout=42,
        max_retries=5,
    )
    service = make_service(mock_create, config=config)
    messages = [{"role": "user", "content": "summarize"}]

    result = await service.structured(messages, AIAnalysisResult, tier="profile")

    assert result == AIAnalysisResult(issues=[issue()])
    kwargs = mock_create.call_args.kwargs
    assert kwargs["model"] == "openai/profile-model"
    assert kwargs["response_model"] is AIAnalysisResult
    assert kwargs["messages"] == messages
    assert kwargs["max_retries"] == 5
    assert kwargs["timeout"] == 42
    assert kwargs["fallbacks"] == ["openai/backup"]


@pytest.mark.asyncio
async def test_structured_wraps_provider_failure():
    mock_create = AsyncMock(side_effect=RuntimeError("rate limited"))
    service = make_service(mock_create)

    with pytest.raises(LLMAnalysisError):
        await service.structured(
            [{"role": "user", "content": "x"}], AIAnalysisResult
        )


def test_analysis_result_decodes_stringified_issues():
    """Anthropic sometimes double-encodes the issues array as a JSON string."""
    import json as _json

    payload = _json.dumps(
        [
            {
                "type": "bug",
                "severity": "high",
                "line": 3,
                "description": "off-by-one",
                "suggestion": "use range(n)",
            }
        ]
    )
    result = AIAnalysisResult(issues=payload)
    assert len(result.issues) == 1
    assert result.issues[0].line == 3


def test_analysis_result_repairs_invalid_x_escapes():
    """Double-encoded payloads quoting ANSI codes carry invalid x-escapes."""
    payload = (
        '[{"type": "bug", "severity": "low", "line": 9,'
        ' "description": "uses \\x1b[0m reset", "suggestion": "quote it"}]'
    )
    result = AIAnalysisResult(issues=payload)
    assert len(result.issues) == 1
    assert "[0m" in result.issues[0].description


def test_analysis_result_tolerates_trailing_garbage():
    """Malformed double-encoded payloads can carry a stray closing brace."""
    payload = (
        '[{"type": "bug", "severity": "low", "line": 2,'
        ' "description": "d", "suggestion": "s", "confidence": 0.6}]}\n'
    )
    result = AIAnalysisResult(issues=payload)
    assert len(result.issues) == 1
    assert result.issues[0].confidence == 0.6
