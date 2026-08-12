"""Synthesis v2: questions split from defects, verified-only scoring,
dynamic system prompt assembly."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.ai_workflow import PR_PSEUDO_FILE, AIWorkflow
from app.agents.lenses import LENSES
from app.agents.pipeline_models import ReviewBrief, SynthesisSummary
from app.config.settings import LLMConfig
from app.services.llm_service import AIAnalysisResult, LLMService
from app.utils.exceptions import LLMAnalysisError

BRIEF = ReviewBrief(
    intent="Add rate limiting to the API",
    change_summary="Introduces a limiter middleware",
    file_notes={},
    risk_areas=[],
    cross_file_concerns=[],
)

PROFILE = {
    "stack": ["python", "fastapi"],
    "conventions": ["use loguru for logging"],
    "never_do": ["never commit secrets"],
    "testing": "pytest under tests/unit",
}


def issue(
    description="bug",
    severity="medium",
    is_question=False,
    verified=False,
    issue_type="bug",
):
    return {
        "type": issue_type,
        "severity": severity,
        "line": 3,
        "description": description,
        "suggestion": "fix it",
        "confidence": 1.0,
        "is_question": is_question,
        "verified": verified,
    }


def make_state(analysis_results, pr_level_issues=None, brief=BRIEF):
    llm_service = AsyncMock()
    llm_service.structured = AsyncMock(
        return_value=SynthesisSummary(overall_summary="The vital few.")
    )
    llm_service._system_prompt = MagicMock(return_value="system prompt")
    return {
        "pr_data": {"title": "t", "body": "b"},
        "files_data": [{"filename": "a.py", "content": "x = 1", "patch": "@@"}],
        "critical_files": ["a.py"],
        "analysis_results": analysis_results,
        "final_summary": {},
        "llm_service": llm_service,
        "workspace": None,
        "brief": brief,
        "pr_level_issues": pr_level_issues or [],
    }


class TestSynthesizeNode:
    @pytest.mark.asyncio
    async def test_questions_surfaced_separately_and_never_scored(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[
                {
                    "file_path": "a.py",
                    "issues": [
                        issue("real defect", "high", verified=True),
                        issue("why this?", "critical", is_question=True),
                    ],
                }
            ],
            pr_level_issues=[issue("pr question", is_question=True)],
        )

        result = await workflow.synthesize_report_node(state)

        summary = result["final_summary"]
        questions = summary["questions_to_author"]
        assert {q["description"] for q in questions} == {
            "why this?",
            "pr question",
        }
        assert {q["file_path"] for q in questions} == {"a.py", PR_PSEUDO_FILE}
        # questions never inflate counts, breakdowns, or the score
        assert summary["total_issues"] == 1
        assert summary["severity_breakdown"]["critical"] == 0
        assert summary["severity_breakdown"]["high"] == 1
        assert summary["code_quality_score"] == 90.0

    @pytest.mark.asyncio
    async def test_unverified_medium_excluded_but_low_counts(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[
                {
                    "file_path": "a.py",
                    "issues": [
                        issue("slipped past verify", "medium", verified=False),
                        issue("small nit", "low", verified=False),
                        issue("confirmed", "medium", verified=True),
                    ],
                }
            ]
        )

        result = await workflow.synthesize_report_node(state)

        summary = result["final_summary"]
        assert summary["total_issues"] == 2
        assert summary["severity_breakdown"] == {
            "critical": 0,
            "high": 0,
            "medium": 1,
            "low": 1,
        }

    @pytest.mark.asyncio
    async def test_overall_summary_written_by_synthesize_tier(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(
            analysis_results=[
                {
                    "file_path": "a.py",
                    "issues": [issue("real defect", "high", verified=True)],
                }
            ]
        )

        result = await workflow.synthesize_report_node(state)

        assert result["final_summary"]["overall_summary"] == "The vital few."
        call = state["llm_service"].structured.await_args
        assert call.args[1] is SynthesisSummary
        assert call.kwargs["tier"] == "synthesize"
        prompt = call.args[0][-1]["content"]
        assert BRIEF.intent in prompt  # brief reaches the writer
        assert "real defect" in prompt  # surviving findings reach the writer

    @pytest.mark.asyncio
    async def test_provider_error_fails_the_run(self):
        workflow = AIWorkflow.__new__(AIWorkflow)
        state = make_state(analysis_results=[])
        state["llm_service"].structured = AsyncMock(
            side_effect=LLMAnalysisError("provider down")
        )

        with pytest.raises(LLMAnalysisError):
            await workflow.synthesize_report_node(state)


def make_prompt_service() -> LLMService:
    return LLMService.__new__(LLMService)


class TestSystemPromptAssembly:
    def test_lens_prompt_has_all_blocks(self):
        service = make_prompt_service()

        prompt = service._system_prompt("security", PROFILE, has_tools=True)

        assert "code reviewer" in prompt  # base persona
        assert "'security' lens" in prompt  # lens instruction
        assert "structured JSON" in prompt
        assert "grep" in prompt and "kb_search" in prompt  # tool block
        assert "Repository knowledge" in prompt  # profile block
        assert "use loguru for logging" in prompt

    def test_stage_prompt_without_tools_or_profile_is_bare(self):
        service = make_prompt_service()

        prompt = service._system_prompt("judgment")

        assert "proportional" in prompt  # judgment instruction
        assert "grep" not in prompt
        assert "Repository knowledge" not in prompt

    def test_every_stage_and_lens_gets_a_distinct_instruction(self):
        service = make_prompt_service()
        stages = [
            "review",
            "comprehend",
            "judgment",
            "consistency",
            "verify",
            "synthesize",
            *LENSES,
        ]

        prompts = [service._system_prompt(stage) for stage in stages]

        assert all(prompts)
        assert len(set(prompts)) == len(stages)


def make_service(mock_create) -> LLMService:
    service = LLMService.__new__(LLMService)
    service.config = LLMConfig(model="openai/test-model")
    service.client = AsyncMock()
    service.client.chat.completions.create = mock_create
    return service


@pytest.mark.asyncio
async def test_analyze_code_assembles_system_prompt_dynamically():
    mock_create = AsyncMock(return_value=AIAnalysisResult(issues=[]))
    service = make_service(mock_create)

    await service.analyze_code(
        "a.py", "print(1)", "comprehensive", repo_context=PROFILE
    )

    messages = mock_create.call_args.kwargs["messages"]
    system, prompt = messages[0]["content"], messages[-1]["content"]
    assert "Repository knowledge" in system  # profile lives in the system prompt
    assert "Repository knowledge" not in prompt  # and only there
