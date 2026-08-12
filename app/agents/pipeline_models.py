"""
Structured-output models for the senior-reviewer pipeline stages.

Each pipeline stage that calls `LLMService.structured()` gets its response
validated against one of these models.
"""

import json
from typing import Annotated, Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator

from app.services.llm_service import AIAnalysisIssue


def _decode_stringified(v: Any) -> Any:
    """Decode containers the provider double-encoded as JSON strings.

    Anthropic tool calls occasionally serialize a nested list/dict field as
    a JSON string; decode it rather than failing the whole stage. Invalid
    JSON is returned untouched so pydantic reports the real shape error.
    """
    if isinstance(v, str):
        try:
            return json.loads(v)
        except json.JSONDecodeError:
            return v
    return v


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

    _decode = field_validator(
        "file_notes", "risk_areas", "cross_file_concerns", mode="before"
    )(_decode_stringified)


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

    _decode = field_validator("questions", mode="before")(_decode_stringified)


class CrossFileIssue(AIAnalysisIssue):
    """An issue spanning files, attributed to the file where it should be
    fixed (the line number refers to that file's new version)."""

    file_path: str = Field(
        ...,
        description=(
            "Path of the changed file this issue is attributed to — the "
            "file where the fix belongs."
        ),
    )


class ConsistencyReview(BaseModel):
    """Whole-change-set pass: cross-file drift plus duplicate findings."""

    cross_file_issues: List[CrossFileIssue] = Field(
        default_factory=list,
        description=(
            "Issues visible only across files: signature changes whose "
            "callers were not updated, changed-X-forgot-Y drift, the same "
            "concern handled inconsistently in different files."
        ),
    )
    duplicate_indexes: List[Annotated[int, Field(ge=0)]] = Field(
        default_factory=list,
        description=(
            "Indexes (from the numbered candidate list) of issues that "
            "duplicate another candidate and must be dropped. Keep the "
            "best-phrased duplicate; list only the redundant ones."
        ),
    )

    _decode = field_validator(
        "cross_file_issues", "duplicate_indexes", mode="before"
    )(_decode_stringified)


class VerifiedIssue(BaseModel):
    """Adversarial verification verdict for one candidate finding."""

    refuted: bool = Field(
        ...,
        description=(
            "True when the finding does not hold against the actual code "
            "— including when the evidence for it is missing."
        ),
    )
    reason: str = Field(
        ...,
        description="The concrete evidence that refutes or confirms it.",
    )
    confidence: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Confidence in this verdict, 0 to 1.",
    )
    should_report: bool = Field(
        True,
        description=(
            "False when the finding holds but should not be posted to the "
            "PR — e.g. a comment already on the PR raises the same point."
        ),
    )
    skip_reason: Optional[str] = Field(
        None,
        description=(
            "Why the finding should not be posted: duplicate, nitpick, "
            "out_of_scope, or low_confidence. None when should_report is "
            "true."
        ),
    )


class SynthesisSummary(BaseModel):
    """The reviewer's closing words for the whole pull request."""

    overall_summary: str = Field(
        ...,
        description=(
            "A short prose summary of the review: the vital few findings, "
            "prioritized, in plain language for the author."
        ),
    )


__all__ = [
    "ConsistencyReview",
    "CrossFileIssue",
    "DesignJudgment",
    "ReviewBrief",
    "SynthesisSummary",
    "VerifiedIssue",
]
