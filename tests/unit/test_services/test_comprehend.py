"""Comprehend stage: full-diff review brief, capped digest, loud failures."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.ai_workflow import (
    AIWorkflow,
    DIFF_DIGEST_CAP,
    build_diff_digest,
)
from app.agents.pipeline_models import ReviewBrief
from app.utils.exceptions import LLMAnalysisError

BRIEF = ReviewBrief(
    intent="Add rate limiting to the API",
    change_summary="Introduces a limiter middleware and its settings",
    file_notes={"a.py": "adds the middleware"},
    risk_areas=["concurrency"],
    cross_file_concerns=["settings must match middleware defaults"],
)


def make_state(files_data=None):
    llm_service = AsyncMock()
    llm_service._system_prompt = MagicMock(return_value="system prompt")
    return {
        "pr_data": {"title": "Add rate limiting", "body": "Protects the API"},
        "files_data": files_data
        or [{"filename": "a.py", "content": "x = 1", "patch": "@@ +1 @@ limiter"}],
        "critical_files": [],
        "analysis_results": [],
        "final_summary": {},
        "llm_service": llm_service,
        "brief": None,
    }


@pytest.mark.asyncio
async def test_brief_lands_in_state_via_comprehend_tier():
    workflow = AIWorkflow.__new__(AIWorkflow)
    state = make_state()
    state["llm_service"].structured = AsyncMock(return_value=BRIEF)

    result = await workflow.comprehend_node(state)

    assert result["brief"] == BRIEF
    call = state["llm_service"].structured.await_args
    assert call.args[1] is ReviewBrief
    assert call.kwargs["tier"] == "comprehend"
    prompt = call.args[0][-1]["content"]
    assert "Add rate limiting" in prompt  # PR intent reaches the model
    assert "@@ +1 @@ limiter" in prompt  # the diff reaches the model


@pytest.mark.asyncio
async def test_provider_error_fails_the_run():
    workflow = AIWorkflow.__new__(AIWorkflow)
    state = make_state()
    state["llm_service"].structured = AsyncMock(
        side_effect=LLMAnalysisError("provider down")
    )

    with pytest.raises(LLMAnalysisError):
        await workflow.comprehend_node(state)


@pytest.mark.asyncio
async def test_oversized_diff_is_capped_in_the_prompt():
    workflow = AIWorkflow.__new__(AIWorkflow)
    files = [
        {"filename": "big.py", "content": "x", "patch": "+big " * 30000},
        {"filename": "small.py", "content": "y", "patch": "+small_change"},
    ]
    state = make_state(files_data=files)
    state["llm_service"].structured = AsyncMock(return_value=BRIEF)

    await workflow.comprehend_node(state)

    prompt = state["llm_service"].structured.await_args.args[0][-1]["content"]
    assert len(prompt) < DIFF_DIGEST_CAP + 5000  # digest capped, not the raw diff
    assert "+small_change" in prompt  # small files survive intact


def test_digest_truncates_largest_files_first():
    files = [
        {"filename": "big.py", "patch": "B" * 50000},
        {"filename": "small.py", "patch": "S" * 100},
    ]

    digest = build_diff_digest(files, cap=1000)

    assert len(digest) <= 1000 + 200  # headers + marker overhead only
    assert "S" * 100 in digest  # small file kept whole
    assert "truncated" in digest  # cap is visible, never silent
    assert "big.py" in digest and "small.py" in digest


def test_digest_under_cap_is_untouched():
    files = [{"filename": "a.py", "patch": "+tiny"}]

    digest = build_diff_digest(files, cap=1000)

    assert "+tiny" in digest
    assert "truncated" not in digest


def test_graph_runs_comprehend_before_triage():
    graph = AIWorkflow().graph.get_graph()
    edges = {(e.source, e.target) for e in graph.edges}
    assert "comprehend" in graph.nodes
    assert ("__start__", "comprehend") in edges
    assert ("comprehend", "triage_pr") in edges
