"""LLM judge for semantic comment matching and finding validity.

Structured calls through litellm + instructor, configured from the same
``[llm]`` config as the product (the ``judge`` tier when set, otherwise
the default model). Prompts are skeptical by default: when unsure, the
judge must answer not-a-match / not-valid, so judged numbers can only
understate quality, never inflate it.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import instructor
import litellm
from pydantic import BaseModel, Field

from app.config.settings import get_settings
from evals.models import Finding, HumanComment

# Tier name looked up in [llm].tiers; falls back to the default model.
JUDGE_TIER = "judge"


class MatchVerdict(BaseModel):
    """Judge verdict on whether a finding covers a human comment."""

    is_match: bool = Field(
        ..., description="True only when both raise the same underlying issue."
    )
    reason: str = Field(..., description="One-sentence justification.")


class ValidityVerdict(BaseModel):
    """Judge verdict on whether an unmatched finding is a real issue."""

    valid: bool = Field(
        ...,
        description="True only when the finding is a real, evidenced issue.",
    )
    reason: str = Field(..., description="One-sentence justification.")


_MATCH_SYSTEM = (
    "You judge whether an automated code-review finding raises the SAME "
    "underlying issue as a human review comment on the same pull request. "
    "Be skeptical: superficial overlap (same file, same topic area) is NOT "
    "a match — the root cause must be the same. When unsure, answer "
    "not-a-match (is_match=false)."
)

_VALIDITY_SYSTEM = (
    "You judge whether an automated code-review finding describes a real, "
    "substantive issue in the given change. Be skeptical: vague, "
    "speculative, or nitpick findings are NOT valid, and a finding the "
    "patch does not evidence is NOT valid. When unsure, answer not-valid "
    "(valid=false)."
)


def _describe_comment(comment: HumanComment) -> str:
    location = comment.path or "(PR-level comment, no file)"
    line = comment.line if comment.line is not None else "(none)"
    return f"File: {location}\nLine: {line}\nComment: {comment.body}"


def _describe_finding(finding: Finding) -> str:
    line = finding.line if finding.line is not None else "(none)"
    return (
        f"File: {finding.path}\nLine: {line}\n"
        f"Severity: {finding.severity}\nFinding: {finding.description}"
    )


class Judge:
    """Structured LLM judge for eval scoring."""

    def __init__(
        self, client: Optional[Any] = None, model: Optional[str] = None
    ) -> None:
        """Initialize the judge.

        Args:
            client: Optional pre-built instructor client (tests inject a
                mock).
            model: Optional model override; defaults to the ``judge`` tier
                of the ``[llm]`` config, falling back to the default model.
        """
        self._config = get_settings().llm
        self.model = model or self._config.model_for(JUDGE_TIER)
        self.client = client or instructor.from_litellm(litellm.completion)

    def _structured(
        self, messages: List[Dict[str, str]], response_model: Any
    ) -> Any:
        """One structured judge call with the shared timeout/retry config."""
        return self.client.chat.completions.create(
            model=self.model,
            response_model=response_model,
            messages=messages,
            max_retries=self._config.max_retries,
            timeout=self._config.request_timeout,
            api_base=self._config.api_base,
        )

    def judge_match(
        self, human_comment: HumanComment, finding: Finding
    ) -> bool:
        """Whether a finding raises the same issue as a human comment."""
        prompt = (
            "Human review comment:\n"
            f"{_describe_comment(human_comment)}\n\n"
            "Automated finding:\n"
            f"{_describe_finding(finding)}\n\n"
            "Do these raise the same underlying issue? Default to "
            "not-a-match when unsure."
        )
        verdict: MatchVerdict = self._structured(
            [
                {"role": "system", "content": _MATCH_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            MatchVerdict,
        )
        return verdict.is_match

    def judge_validity(
        self, finding: Finding, patch_excerpt: str
    ) -> ValidityVerdict:
        """Whether an unmatched finding is a real issue in the change."""
        excerpt = patch_excerpt.strip() or "(no patch excerpt available)"
        prompt = (
            "Automated finding:\n"
            f"{_describe_finding(finding)}\n\n"
            "The change it reviews (unified diff excerpt):\n"
            f"```diff\n{excerpt}\n```\n\n"
            "Is this a real, substantive issue in this change? Default to "
            "not-valid when unsure."
        )
        return self._structured(
            [
                {"role": "system", "content": _VALIDITY_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            ValidityVerdict,
        )


__all__ = ["Judge", "MatchVerdict", "ValidityVerdict", "JUDGE_TIER"]
