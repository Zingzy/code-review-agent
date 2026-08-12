"""
Structured-output models for the senior-reviewer pipeline stages.

Each pipeline stage that calls `LLMService.structured()` gets its response
validated against one of these models.
"""

from typing import Dict, List

from pydantic import BaseModel, Field


class ReviewBrief(BaseModel):
    """What this PR is trying to do, distilled from the full diff."""

    intent: str = Field(
        ..., description="What the pull request is trying to achieve."
    )
    change_summary: str = Field(
        ..., description="Summary of the change-set as a whole."
    )
    file_notes: Dict[str, str] = Field(
        default_factory=dict,
        description="Per file path: what changed and why it matters.",
    )
    risk_areas: List[str] = Field(
        default_factory=list,
        description="Areas of the change most likely to hide defects.",
    )
    cross_file_concerns: List[str] = Field(
        default_factory=list,
        description="Interactions between files that reviewers must check.",
    )


class DesignJudgment(BaseModel):
    """Whole-PR proportionality verdict against the simplest alternative."""

    simplest_alternative: str = Field(
        ...,
        description=(
            "The simplest design that would satisfy the PR's intent, "
            "described before looking at the actual code."
        ),
    )
    complexity_verdict: str = Field(
        ...,
        description=(
            "One of: proportional, over_engineered, unclear — how the "
            "actual change-set compares to the simplest alternative."
        ),
    )
    questions: List[str] = Field(
        default_factory=list,
        description="Questions to the author about unearned complexity.",
    )
    should_flag: bool = Field(
        ...,
        description=(
            "True when the questions should be raised on the review; "
            "False when the design is proportional to the intent."
        ),
    )


__all__ = ["DesignJudgment", "ReviewBrief"]
