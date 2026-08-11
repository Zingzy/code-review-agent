"""The AI tool must propagate provider failures, not hide them."""

from unittest.mock import AsyncMock

import pytest

from app.agents.tools.ai_tools import analyze_code_with_ai
from app.utils.exceptions import LLMAnalysisError


@pytest.mark.asyncio
async def test_analyze_code_with_ai_propagates_llm_errors():
    llm_service = AsyncMock()
    llm_service.analyze_code.side_effect = LLMAnalysisError("provider down")

    with pytest.raises(LLMAnalysisError):
        await analyze_code_with_ai(llm_service, "a.py", "print(1)")


@pytest.mark.asyncio
async def test_analyze_code_with_ai_returns_issues():
    llm_service = AsyncMock()
    llm_service.analyze_code.return_value = [{"line": 1}]

    assert await analyze_code_with_ai(llm_service, "a.py", "print(1)") == [{"line": 1}]
