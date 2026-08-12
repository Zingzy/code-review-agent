"""Layer-1 dedup: findings are judged against comments already on the PR."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from app.agents.ai_workflow import (
    AIWorkflow,
    render_existing_comments_digest,
)
from app.agents.pipeline_models import SynthesisSummary, VerifiedIssue
from app.services.llm_service import AIAnalysisIssue
from app.tasks.analyze_tasks import fetch_existing_comments


EXISTING = [
    {
        "path": "a.py",
        "line": 3,
        "body": "This query is vulnerable to SQL injection.",
        "author": "sourcery-ai[bot]",
    },
    {
        "path": None,
        "line": None,
        "body": "Overall the approach looks fine.",
        "author": "humanreviewer",
    },
]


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


def make_state(analysis_results=None, existing_comments=None):
    state = {
        "pr_data": {"title": "t", "body": "b"},
        "files_data": [
            {"filename": "a.py", "content": "x = 1", "patch": "@@ +1 @@ alpha"},
        ],
        "critical_files": ["a.py"],
        "analysis_results": analysis_results or [],
        "final_summary": {},
        "llm_service": AsyncMock(),
        "workspace": None,
        "brief": None,
        "pr_level_issues": [],
        "existing_comments": existing_comments or [],
    }
    state["llm_service"]._system_prompt = MagicMock(return_value="system prompt")
    state["llm_service"].config = SimpleNamespace(
        model_for=lambda tier: "openai/test-model"
    )
    return state


class TestIssueModelExtension:
    def test_ai_analysis_issue_defaults_keep_reporting_on(self):
        dumped = AIAnalysisIssue(
            type="bug",
            severity="low",
            line=1,
            description="d",
            suggestion="s",
        ).model_dump()
        assert dumped["should_report"] is True
        assert dumped["skip_reason"] is None

    def test_verified_issue_defaults_keep_reporting_on(self):
        verdict = VerifiedIssue(refuted=False, reason="ok", confidence=1.0)
        assert verdict.should_report is True
        assert verdict.skip_reason is None


class TestExistingCommentsDigest:
    def test_digest_renders_comments_with_location_and_author(self):
        digest = render_existing_comments_digest(EXISTING)
        assert "Already raised on this PR" in digest
        assert "a.py line 3" in digest
        assert "sourcery-ai[bot]" in digest
        assert "SQL injection" in digest

    def test_pr_level_comments_render_without_a_path(self):
        digest = render_existing_comments_digest(EXISTING)
        assert "PR-level" in digest
        assert "humanreviewer" in digest

    def test_other_tools_framed_as_valid_prior_findings(self):
        digest = render_existing_comments_digest(EXISTING)
        assert "equally valid prior findings" in digest

    def test_empty_comments_render_nothing(self):
        assert render_existing_comments_digest([]) == ""


class TestVerifyAgainstExistingComments:
    @pytest.mark.asyncio
    async def test_verify_prompt_carries_the_digest(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[
                {"file_path": "a.py", "issues": [issue("sql injection", "high")]}
            ],
            existing_comments=EXISTING,
        )
        state["llm_service"].structured = AsyncMock(
            return_value=VerifiedIssue(refuted=False, reason="ok", confidence=1.0)
        )

        await workflow.verify_node(state, max_concurrency=1)

        prompt = state["llm_service"].structured.await_args.args[0][-1]["content"]
        assert "Already raised on this PR" in prompt
        assert "SQL injection" in prompt

    @pytest.mark.asyncio
    async def test_verify_prompt_has_no_digest_without_comments(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[
                {"file_path": "a.py", "issues": [issue("sql injection", "high")]}
            ],
        )
        state["llm_service"].structured = AsyncMock(
            return_value=VerifiedIssue(refuted=False, reason="ok", confidence=1.0)
        )

        await workflow.verify_node(state, max_concurrency=1)

        prompt = state["llm_service"].structured.await_args.args[0][-1]["content"]
        assert "Already raised on this PR" not in prompt

    @pytest.mark.asyncio
    async def test_duplicate_verdict_marks_the_finding_skipped(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[
                {"file_path": "a.py", "issues": [issue("sql injection", "high")]}
            ],
            existing_comments=EXISTING,
        )
        state["llm_service"].structured = AsyncMock(
            return_value=VerifiedIssue(
                refuted=False,
                reason="real but already raised by sourcery",
                confidence=0.9,
                should_report=False,
                skip_reason="duplicate",
            )
        )

        result = await workflow.verify_node(state, max_concurrency=1)

        surviving = result["analysis_results"][0]["issues"][0]
        assert surviving["verified"] is True
        assert surviving["should_report"] is False
        assert surviving["skip_reason"] == "duplicate"

    @pytest.mark.asyncio
    async def test_reportable_verdict_keeps_the_finding_postable(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[
                {"file_path": "a.py", "issues": [issue("novel bug", "high")]}
            ],
            existing_comments=EXISTING,
        )
        state["llm_service"].structured = AsyncMock(
            return_value=VerifiedIssue(refuted=False, reason="ok", confidence=0.8)
        )

        result = await workflow.verify_node(state, max_concurrency=1)

        surviving = result["analysis_results"][0]["issues"][0]
        assert surviving["should_report"] is True
        assert surviving["skip_reason"] is None


class TestSynthesizeAgainstExistingComments:
    @pytest.mark.asyncio
    async def test_synthesis_prompt_carries_the_digest(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(existing_comments=EXISTING)
        state["llm_service"].structured = AsyncMock(
            return_value=SynthesisSummary(overall_summary="fine")
        )

        await workflow.synthesize_report_node(state)

        prompt = state["llm_service"].structured.await_args.args[0][-1]["content"]
        assert "Already raised on this PR" in prompt


class TestBestEffortFetch:
    def test_fetch_passes_comments_through(self):
        service = Mock()
        service.get_existing_review_comments.return_value = EXISTING

        result = fetch_existing_comments(service, "https://github.com/o/r", 1)

        assert result == EXISTING

    def test_fetch_failure_degrades_to_empty_list(self):
        service = Mock()
        service.get_existing_review_comments.side_effect = RuntimeError("api down")

        result = fetch_existing_comments(service, "https://github.com/o/r", 1)

        assert result == []


class TestWorkflowThreading:
    @pytest.mark.asyncio
    async def test_run_seeds_existing_comments_into_state(self, monkeypatch):
        workflow = AIWorkflow.__new__(AIWorkflow)
        captured = {}

        async def fake_ainvoke(initial_state):
            captured.update(initial_state)
            return initial_state

        workflow.graph = SimpleNamespace(ainvoke=fake_ainvoke)

        await workflow.run(
            {"title": "t"}, [], existing_comments=EXISTING
        )

        assert captured["existing_comments"] == EXISTING

    @pytest.mark.asyncio
    async def test_run_defaults_to_no_existing_comments(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        captured = {}

        async def fake_ainvoke(initial_state):
            captured.update(initial_state)
            return initial_state

        workflow.graph = SimpleNamespace(ainvoke=fake_ainvoke)

        await workflow.run({"title": "t"}, [])

        assert captured["existing_comments"] == []
