"""Lens fan-out: files × lenses under one semaphore, merged per file."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.agents.ai_workflow as workflow_mod
from app.agents.ai_workflow import AIWorkflow
from app.agents.lenses import LENSES
from app.agents.pipeline_models import ReviewBrief
from app.config.settings import LLMConfig
from app.services.llm_service import AIAnalysisResult, LLMService

BRIEF = ReviewBrief(
    intent="Add rate limiting to the API",
    change_summary="Introduces a limiter middleware",
    file_notes={"f0.py": "adds the middleware"},
    risk_areas=[],
    cross_file_concerns=[],
)


def make_state(n_files, brief=None):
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
        "brief": brief,
        "pr_level_issues": [],
    }


class CallRecorder:
    def __init__(self):
        self.calls = []

    async def __call__(self, file_path, code_content, analysis_type, **kwargs):
        self.calls.append((file_path, kwargs.get("lens"), kwargs))
        return [{"line": 1, "lens": kwargs.get("lens")}]


@pytest.mark.asyncio
async def test_fanout_covers_files_times_lenses_and_merges_per_file():
    workflow = AIWorkflow.__new__(AIWorkflow)
    state = make_state(2)
    recorder = CallRecorder()
    state["llm_service"].analyze_code = recorder

    result = await workflow.analyze_files_node(
        state, max_concurrency=2, lenses=["correctness", "security"]
    )

    assert len(recorder.calls) == 4  # 2 files × 2 lenses
    assert {(path, lens) for path, lens, _ in recorder.calls} == {
        ("f0.py", "correctness"),
        ("f0.py", "security"),
        ("f1.py", "correctness"),
        ("f1.py", "security"),
    }
    assert len(result["analysis_results"]) == 2  # merged back per file
    for analysis in result["analysis_results"]:
        lenses_seen = {issue["lens"] for issue in analysis["issues"]}
        assert lenses_seen == {"correctness", "security"}


@pytest.mark.asyncio
async def test_brief_context_reaches_each_lens_call():
    workflow = AIWorkflow.__new__(AIWorkflow)
    state = make_state(1, brief=BRIEF)
    recorder = CallRecorder()
    state["llm_service"].analyze_code = recorder

    await workflow.analyze_files_node(
        state, max_concurrency=2, lenses=["correctness"]
    )

    _, _, kwargs = recorder.calls[0]
    assert kwargs["brief_context"] == {
        "intent": BRIEF.intent,
        "file_note": "adds the middleware",
    }


@pytest.mark.asyncio
async def test_default_lenses_come_from_config(monkeypatch):
    monkeypatch.setattr(
        workflow_mod,
        "get_settings",
        lambda: SimpleNamespace(
            agent=SimpleNamespace(max_concurrent_analyses=2, lenses=["tests"])
        ),
    )
    workflow = AIWorkflow.__new__(AIWorkflow)
    state = make_state(1)
    recorder = CallRecorder()
    state["llm_service"].analyze_code = recorder

    await workflow.analyze_files_node(state)

    assert [(path, lens) for path, lens, _ in recorder.calls] == [
        ("f0.py", "tests")
    ]


@pytest.mark.asyncio
async def test_unknown_lens_fails_loudly():
    workflow = AIWorkflow.__new__(AIWorkflow)
    state = make_state(1)
    state["llm_service"].analyze_code = CallRecorder()

    with pytest.raises(ValueError, match="bogus"):
        await workflow.analyze_files_node(
            state, max_concurrency=2, lenses=["bogus"]
        )


def make_service(mock_create) -> LLMService:
    service = LLMService.__new__(LLMService)
    service.config = LLMConfig(model="openai/test-model")
    service.client = AsyncMock()
    service.client.chat.completions.create = mock_create
    return service


@pytest.mark.asyncio
async def test_lens_instruction_reaches_prompt_and_system():
    mock_create = AsyncMock(return_value=AIAnalysisResult(issues=[]))
    service = make_service(mock_create)

    await service.analyze_code("a.py", "print(1)", "security", lens="security")

    messages = mock_create.call_args.kwargs["messages"]
    system, prompt = messages[0]["content"], messages[-1]["content"]
    assert LENSES["security"] in prompt  # the focus block reaches the model
    assert "security" in system  # the system prompt names the lens


@pytest.mark.asyncio
async def test_brief_context_reaches_prompt():
    mock_create = AsyncMock(return_value=AIAnalysisResult(issues=[]))
    service = make_service(mock_create)

    await service.analyze_code(
        "a.py",
        "print(1)",
        "comprehensive",
        brief_context={"intent": "MARK_INTENT", "file_note": "MARK_NOTE"},
    )

    prompt = mock_create.call_args.kwargs["messages"][-1]["content"]
    assert "MARK_INTENT" in prompt
    assert "MARK_NOTE" in prompt


def test_every_configured_lens_has_an_instruction():
    assert set(LENSES) == {"correctness", "security", "tests", "clarity"}
    assert all(instruction.strip() for instruction in LENSES.values())
    # clarity is the judgment lens: findings default to questions
    assert "question" in LENSES["clarity"].lower()
