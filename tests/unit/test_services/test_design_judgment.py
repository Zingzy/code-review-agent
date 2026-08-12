"""Whole-PR design judgment: independent expectation, questions as issues."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.agents.ai_workflow as workflow_mod
from app.agents.ai_workflow import AIWorkflow
from app.agents.pipeline_models import DesignJudgment, ReviewBrief
from app.services.workspace import Workspace
from app.utils.exceptions import LLMAnalysisError

BRIEF = ReviewBrief(
    intent="Add rate limiting to the API",
    change_summary="Introduces a limiter middleware and a config factory",
    file_notes={"a.py": "adds the middleware"},
    risk_areas=["concurrency"],
    cross_file_concerns=[],
)

JUDGMENT = DesignJudgment(
    simplest_alternative="A plain decorator on the two hot endpoints",
    complexity_verdict="over_engineered",
    questions=[
        "Could the LimiterFactory be a plain function?",
        "Why does this need a new config section?",
    ],
    should_flag=True,
)


def make_state(judgment=JUDGMENT, workspace=None):
    state = {
        "pr_data": {"title": "Add rate limiting", "body": "Protects the API"},
        "files_data": [
            {"filename": "a.py", "content": "x = 1", "patch": "@@ +1 @@ limiter"},
            {"filename": "b.py", "content": "y = 2", "patch": "@@ +2 @@ factory"},
        ],
        "critical_files": [],
        "analysis_results": [],
        "final_summary": {},
        "llm_service": AsyncMock(),
        "workspace": workspace,
        "brief": BRIEF,
        "pr_level_issues": [],
    }
    state["llm_service"].structured = AsyncMock(return_value=judgment)
    state["llm_service"]._system_prompt = MagicMock(return_value="system prompt")
    state["llm_service"].config = SimpleNamespace(
        model_for=lambda tier: "openai/test-model"
    )
    return state


@pytest.mark.asyncio
async def test_questions_become_pr_level_question_issues():
    workflow = AIWorkflow.__new__(AIWorkflow)
    state = make_state()

    result = await workflow.design_judgment_node(state)

    issues = result["pr_level_issues"]
    assert len(issues) == 2
    for issue, question in zip(issues, JUDGMENT.questions):
        assert issue["is_question"] is True
        assert issue["type"] == "maintainability"
        assert issue["line"] == 0
        assert issue["description"] == question
        assert JUDGMENT.simplest_alternative in issue["suggestion"]
    call = state["llm_service"].structured.await_args
    assert call.args[1] is DesignJudgment
    assert call.kwargs["tier"] == "judgment"


@pytest.mark.asyncio
async def test_prompt_forms_expectation_first_from_brief_and_files():
    workflow = AIWorkflow.__new__(AIWorkflow)
    state = make_state()

    await workflow.design_judgment_node(state)

    prompt = state["llm_service"].structured.await_args.args[0][-1]["content"]
    assert "simplest design" in prompt  # independent expectation asked first
    assert BRIEF.intent in prompt
    assert "a.py" in prompt and "b.py" in prompt  # file list with sizes
    expectation = prompt.index("simplest design")
    comparison = prompt.index("a.py")
    assert expectation < comparison  # expectation before the actual change-set


@pytest.mark.asyncio
async def test_should_flag_false_adds_no_issues():
    workflow = AIWorkflow.__new__(AIWorkflow)
    judgment = DesignJudgment(
        simplest_alternative="What was done",
        complexity_verdict="proportional",
        questions=["Anything at all?"],
        should_flag=False,
    )
    state = make_state(judgment=judgment)

    result = await workflow.design_judgment_node(state)

    assert result["pr_level_issues"] == []


@pytest.mark.asyncio
async def test_provider_error_fails_the_run():
    workflow = AIWorkflow.__new__(AIWorkflow)
    state = make_state()
    state["llm_service"].structured = AsyncMock(
        side_effect=LLMAnalysisError("provider down")
    )

    with pytest.raises(LLMAnalysisError):
        await workflow.design_judgment_node(state)


@pytest.mark.asyncio
async def test_workspace_enables_tool_investigation(monkeypatch, tmp_path):
    monkeypatch.setattr(
        workflow_mod,
        "get_settings",
        lambda: SimpleNamespace(agent=SimpleNamespace(max_tool_rounds=2)),
    )
    workflow = AIWorkflow.__new__(AIWorkflow)
    ws = Workspace(
        root=str(tmp_path), head_dir=str(tmp_path), base_dir=str(tmp_path)
    )
    state = make_state(workspace=ws)
    state["llm_service"]._investigate = AsyncMock(side_effect=lambda m, *a: m)

    await workflow.design_judgment_node(state)

    investigate = state["llm_service"]._investigate
    assert investigate.await_count == 1
    ctx = investigate.await_args.args[2]
    assert ctx.workspace is ws


@pytest.mark.asyncio
async def test_no_workspace_skips_tool_investigation():
    workflow = AIWorkflow.__new__(AIWorkflow)
    state = make_state(workspace=None)
    state["llm_service"]._investigate = AsyncMock()

    await workflow.design_judgment_node(state)

    state["llm_service"]._investigate.assert_not_awaited()


def test_graph_runs_design_judgment_between_triage_and_analysis():
    graph = AIWorkflow().graph.get_graph()
    edges = {(e.source, e.target) for e in graph.edges}
    assert ("triage_pr", "design_judgment") in edges
    assert ("design_judgment", "analyze_files") in edges
