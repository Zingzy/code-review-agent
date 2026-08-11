"""Tests for the LLM analysis exception."""

import pytest

from app.utils.exceptions import CodeReviewerException, LLMAnalysisError


def test_llm_analysis_error_is_code_reviewer_exception():
    err = LLMAnalysisError("provider exploded", details={"model": "openai/gpt-4o"})
    assert isinstance(err, CodeReviewerException)
    assert err.error_code == "LLM_ANALYSIS_ERROR"
    assert err.status_code == 502
    assert err.details == {"model": "openai/gpt-4o"}


def test_llm_analysis_error_raisable():
    with pytest.raises(LLMAnalysisError):
        raise LLMAnalysisError("boom")
