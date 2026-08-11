"""Parallel bounded analysis: all files analyzed, concurrency capped, failures loud."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from app.agents.ai_workflow import AIWorkflow
from app.utils.exceptions import LLMAnalysisError


def make_state(n_files):
    return {
        "pr_data": {"title": "t", "body": "b"},
        "files_data": [
            {"filename": f"f{i}.py", "content": f"x = {i}", "patch": f"@@ {i} @@"}
            for i in range(n_files)
        ],
        "critical_files": [f"f{i}.py" for i in range(n_files)],
        "analysis_results": [],
        "final_summary": {},
        "llm_service": AsyncMock(),
    }


class ConcurrencyProbe:
    def __init__(self):
        self.in_flight = 0
        self.max_in_flight = 0

    async def __call__(self, file_path, code_content, analysis_type, **kwargs):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        await asyncio.sleep(0.01)
        self.in_flight -= 1
        return [{"line": 1, "file": file_path}]


@pytest.mark.asyncio
async def test_all_files_analyzed_with_bounded_concurrency():
    workflow = AIWorkflow.__new__(AIWorkflow)
    state = make_state(6)
    probe = ConcurrencyProbe()
    state["llm_service"].analyze_code = probe

    result = await workflow.analyze_files_node(state, max_concurrency=2)

    assert len(result["analysis_results"]) == 6
    assert probe.max_in_flight <= 2
    assert probe.max_in_flight > 1  # actually parallel, not sequential


@pytest.mark.asyncio
async def test_one_failure_fails_the_run():
    workflow = AIWorkflow.__new__(AIWorkflow)
    state = make_state(3)
    state["llm_service"].analyze_code = AsyncMock(
        side_effect=LLMAnalysisError("provider down")
    )

    with pytest.raises(LLMAnalysisError):
        await workflow.analyze_files_node(state, max_concurrency=2)


@pytest.mark.asyncio
async def test_files_without_content_are_skipped():
    workflow = AIWorkflow.__new__(AIWorkflow)
    state = make_state(2)
    state["files_data"][1]["content"] = ""
    probe = ConcurrencyProbe()
    state["llm_service"].analyze_code = probe

    result = await workflow.analyze_files_node(state, max_concurrency=2)

    assert len(result["analysis_results"]) == 1
    assert result["analysis_results"][0]["file_path"] == "f0.py"
