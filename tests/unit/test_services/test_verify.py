"""Consistency + adversarial verify: dedup, cross-file drift, refutation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.agents.ai_workflow as workflow_mod
from app.agents.ai_workflow import PR_PSEUDO_FILE, AIWorkflow
from app.agents.pipeline_models import (
    ConsistencyReview,
    CrossFileIssue,
    VerifiedIssue,
)
from app.services.workspace import Workspace
from app.utils.exceptions import LLMAnalysisError


def issue(description="bug", severity="medium", is_question=False):
    return {
        "type": "bug",
        "severity": severity,
        "line": 3,
        "description": description,
        "suggestion": "fix it",
        "confidence": 1.0,
        "is_question": is_question,
        "verified": False,
    }


def make_state(analysis_results=None, pr_level_issues=None, workspace=None):
    state = {
        "pr_data": {"title": "t", "body": "b"},
        "files_data": [
            {"filename": "a.py", "content": "x = 1", "patch": "@@ +1 @@ alpha"},
            {"filename": "b.py", "content": "y = 2", "patch": "@@ +2 @@ beta"},
        ],
        "critical_files": ["a.py", "b.py"],
        "analysis_results": analysis_results or [],
        "final_summary": {},
        "llm_service": AsyncMock(),
        "workspace": workspace,
        "brief": None,
        "pr_level_issues": pr_level_issues or [],
    }
    state["llm_service"]._system_prompt = MagicMock(return_value="system prompt")
    state["llm_service"].config = SimpleNamespace(
        model_for=lambda tier: "openai/test-model"
    )
    return state


CROSS = CrossFileIssue(
    type="bug",
    severity="high",
    line=2,
    description="signature changed but caller not updated",
    suggestion="update the caller",
    file_path="b.py",
)


class TestConsistencyNode:
    @pytest.mark.asyncio
    async def test_duplicates_dropped_and_cross_file_issues_attributed(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[
                {
                    "file_path": "a.py",
                    "issues": [issue("first"), issue("dupe of first")],
                },
                {"file_path": "b.py", "issues": [issue("solo")]},
            ],
            # index 0 is the PR-level question; per-file issues follow
            pr_level_issues=[issue("pr question", is_question=True)],
        )
        review = ConsistencyReview(
            cross_file_issues=[CROSS], duplicate_indexes=[2]
        )
        state["llm_service"].structured = AsyncMock(return_value=review)

        result = await workflow.consistency_node(state)

        by_path = {r["file_path"]: r["issues"] for r in result["analysis_results"]}
        assert [i["description"] for i in by_path["a.py"]] == ["first"]
        assert [i["description"] for i in by_path["b.py"]] == [
            "solo",
            CROSS.description,
        ]
        assert "file_path" not in by_path["b.py"][1]  # dict shape matches peers
        assert len(result["pr_level_issues"]) == 1  # index 0 untouched
        call = state["llm_service"].structured.await_args
        assert call.args[1] is ConsistencyReview
        assert call.kwargs["tier"] == "consistency"

    @pytest.mark.asyncio
    async def test_cross_file_issue_for_unanalyzed_file_creates_entry(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[{"file_path": "a.py", "issues": []}]
        )
        review = ConsistencyReview(cross_file_issues=[CROSS])
        state["llm_service"].structured = AsyncMock(return_value=review)

        result = await workflow.consistency_node(state)

        by_path = {r["file_path"]: r["issues"] for r in result["analysis_results"]}
        assert by_path["b.py"][0]["description"] == CROSS.description

    @pytest.mark.asyncio
    async def test_prompt_carries_all_hunks_and_numbered_candidates(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[{"file_path": "a.py", "issues": [issue("first")]}]
        )
        state["llm_service"].structured = AsyncMock(
            return_value=ConsistencyReview()
        )

        await workflow.consistency_node(state)

        prompt = state["llm_service"].structured.await_args.args[0][-1]["content"]
        assert "@@ +1 @@ alpha" in prompt and "@@ +2 @@ beta" in prompt
        assert "[0]" in prompt and "first" in prompt

    @pytest.mark.asyncio
    async def test_out_of_range_duplicate_index_is_ignored(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[{"file_path": "a.py", "issues": [issue("keep")]}]
        )
        state["llm_service"].structured = AsyncMock(
            return_value=ConsistencyReview(duplicate_indexes=[99])
        )

        result = await workflow.consistency_node(state)

        assert result["analysis_results"][0]["issues"][0]["description"] == "keep"

    @pytest.mark.asyncio
    async def test_provider_error_fails_the_run(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state()
        state["llm_service"].structured = AsyncMock(
            side_effect=LLMAnalysisError("provider down")
        )

        with pytest.raises(LLMAnalysisError):
            await workflow.consistency_node(state)


class TestVerifyNode:
    @pytest.mark.asyncio
    async def test_refuted_dropped_and_survivors_marked(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[
                {
                    "file_path": "a.py",
                    "issues": [issue("phantom", "high"), issue("real", "medium")],
                }
            ]
        )
        state["llm_service"].structured = AsyncMock(
            side_effect=[
                VerifiedIssue(refuted=True, reason="line unreachable", confidence=0.9),
                VerifiedIssue(refuted=False, reason="confirmed", confidence=0.8),
            ]
        )

        result = await workflow.verify_node(state, max_concurrency=1)

        issues = result["analysis_results"][0]["issues"]
        assert [i["description"] for i in issues] == ["real"]
        assert issues[0]["verified"] is True
        assert issues[0]["confidence"] == 0.8
        call = state["llm_service"].structured.await_args
        assert call.args[1] is VerifiedIssue
        assert call.kwargs["tier"] == "verify"

    @pytest.mark.asyncio
    async def test_questions_and_low_severity_bypass_verification(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[
                {
                    "file_path": "a.py",
                    "issues": [
                        issue("a question", "critical", is_question=True),
                        issue("small nit", "low"),
                    ],
                }
            ],
            pr_level_issues=[issue("pr question", is_question=True)],
        )
        state["llm_service"].structured = AsyncMock()

        result = await workflow.verify_node(state, max_concurrency=1)

        state["llm_service"].structured.assert_not_awaited()
        issues = result["analysis_results"][0]["issues"]
        assert [i["description"] for i in issues] == ["a question", "small nit"]
        assert all(i["verified"] is False for i in issues)  # skipped, not blessed
        assert len(result["pr_level_issues"]) == 1

    @pytest.mark.asyncio
    async def test_verification_bounded_by_semaphore(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[
                {
                    "file_path": "a.py",
                    "issues": [issue(f"i{i}", "medium") for i in range(4)],
                }
            ]
        )
        probe = SimpleNamespace(in_flight=0, max_in_flight=0)

        async def counted(*args, **kwargs):
            probe.in_flight += 1
            probe.max_in_flight = max(probe.max_in_flight, probe.in_flight)
            await asyncio.sleep(0.01)
            probe.in_flight -= 1
            return VerifiedIssue(refuted=False, reason="ok", confidence=1.0)

        state["llm_service"].structured = counted

        await workflow.verify_node(state, max_concurrency=2)

        assert probe.max_in_flight <= 2
        assert probe.max_in_flight > 1  # actually parallel, not sequential

    @pytest.mark.asyncio
    async def test_workspace_enables_tool_investigation_per_issue(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(
            workflow_mod,
            "get_settings",
            lambda: SimpleNamespace(
                agent=SimpleNamespace(max_tool_rounds=2, max_concurrent_analyses=2)
            ),
        )
        workflow = AIWorkflow.__new__(AIWorkflow)
        ws = Workspace(
            root=str(tmp_path), head_dir=str(tmp_path), base_dir=str(tmp_path)
        )
        state = make_state(
            analysis_results=[
                {"file_path": "a.py", "issues": [issue("check me", "high")]}
            ],
            workspace=ws,
        )
        state["llm_service"]._investigate = AsyncMock(side_effect=lambda m, *a: m)
        state["llm_service"].structured = AsyncMock(
            return_value=VerifiedIssue(refuted=False, reason="ok", confidence=1.0)
        )

        await workflow.verify_node(state, max_concurrency=1)

        investigate = state["llm_service"]._investigate
        assert investigate.await_count == 1
        assert investigate.await_args.args[2].workspace is ws

    @pytest.mark.asyncio
    async def test_provider_error_fails_the_run(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[
                {"file_path": "a.py", "issues": [issue("boom", "critical")]}
            ]
        )
        state["llm_service"].structured = AsyncMock(
            side_effect=LLMAnalysisError("provider down")
        )

        with pytest.raises(LLMAnalysisError):
            await workflow.verify_node(state, max_concurrency=1)


class TestModels:
    def test_verified_issue_confidence_is_bounded(self):
        with pytest.raises(Exception):
            VerifiedIssue(refuted=False, reason="r", confidence=1.5)

    def test_duplicate_indexes_must_be_non_negative(self):
        with pytest.raises(Exception):
            ConsistencyReview(duplicate_indexes=[-1])

    def test_cross_file_issue_requires_file_path(self):
        with pytest.raises(Exception):
            CrossFileIssue(
                type="bug",
                severity="high",
                line=1,
                description="d",
                suggestion="s",
            )


def test_graph_runs_consistency_then_verify_before_synthesis():
    graph = AIWorkflow().graph.get_graph()
    edges = {(e.source, e.target) for e in graph.edges}
    assert ("analyze_files", "consistency") in edges
    assert ("consistency", "verify") in edges
    assert ("verify", "synthesize_report") in edges
