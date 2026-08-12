"""Data models and fixture serialization for the eval harness.

This module depends only on pydantic and the standard library so that the
runner and scorer stay decoupled from the product package.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field


class HumanComment(BaseModel):
    """One substantive human review comment frozen into a fixture.

    ``path``/``line`` are ``None`` for PR-level comments and review
    summaries; those are matchable only by the LLM judge.
    """

    path: Optional[str] = None
    line: Optional[int] = None
    body: str
    author: str


class GoldenPR(BaseModel):
    """A frozen golden-set entry: one PR plus its human review comments.

    ``patches`` maps changed-file paths to (capped) unified-diff excerpts,
    frozen at fetch time so the judge can assess finding validity without
    ever touching GitHub at score time.
    """

    repo_url: str
    pr_number: int
    head_sha: str
    human_comments: List[HumanComment] = Field(default_factory=list)
    patches: Dict[str, str] = Field(default_factory=dict)


class Finding(BaseModel):
    """One reviewer finding as flattened from the analysis results API."""

    path: str
    line: Optional[int] = None
    description: str
    severity: str = "low"
    is_question: bool = False


class EvalResult(BaseModel):
    """Outcome of running the reviewer against one golden PR."""

    repo_url: str
    pr_number: int
    succeeded: bool
    findings: List[Finding] = Field(default_factory=list)
    error: Optional[str] = None
    duration_s: float = 0.0


class MatchedPair(BaseModel):
    """A human comment paired with the finding that covers it."""

    human: HumanComment
    finding: Finding
    method: Literal["deterministic", "judge"]


class JudgedFinding(BaseModel):
    """An agent finding with no human counterpart, judged for validity."""

    finding: Finding
    valid: bool
    reason: str = ""


class PRScore(BaseModel):
    """Per-PR scoring detail: matched, missed, and unmatched lists."""

    repo_url: str
    pr_number: int
    failed: bool = False
    error: Optional[str] = None
    matched: List[MatchedPair] = Field(default_factory=list)
    missed: List[HumanComment] = Field(default_factory=list)
    unmatched: List[JudgedFinding] = Field(default_factory=list)
    questions: int = 0
    judge_calls: int = 0
    judge_truncated: bool = False


class EvalReport(BaseModel):
    """Aggregate metrics over the whole golden set.

    ``precision``/``recall``/``false_positive_rate`` are ``None`` when the
    corresponding denominator is zero. ``judge_validated`` counts unmatched
    findings the judge accepted as valid — its own precision bucket, kept
    visible so judge leniency can be audited.
    """

    scores: List[PRScore] = Field(default_factory=list)
    total_prs: int = 0
    failed_prs: int = 0
    total_human_comments: int = 0
    matched_human_comments: int = 0
    total_findings: int = 0
    matched_findings: int = 0
    judge_validated: int = 0
    questions: int = 0
    judge_calls: int = 0
    judge_truncated: bool = False
    precision: Optional[float] = None
    recall: Optional[float] = None
    false_positive_rate: Optional[float] = None


def parse_repo(repo_url: str) -> Tuple[str, str]:
    """Extract ``(owner, repo)`` from a GitHub repository URL.

    Accepts ``https://github.com/owner/repo`` (with optional trailing
    slash or ``.git``) and the short ``owner/repo`` form.

    Raises:
        ValueError: If the URL does not name an owner and repository.
    """
    cleaned = repo_url.strip().rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[: -len(".git")]
    match = re.search(r"(?:github\.com[:/])?([^/]+)/([^/]+)$", cleaned)
    if not match:
        raise ValueError(f"Cannot parse GitHub repository URL: {repo_url!r}")
    return match.group(1), match.group(2)


def fixture_filename(repo_url: str, pr_number: int) -> str:
    """Fixture file name for one golden PR: ``{owner}__{repo}__{pr}.json``."""
    owner, repo = parse_repo(repo_url)
    return f"{owner}__{repo}__{pr_number}.json"


def save_fixture(golden: GoldenPR, fixtures_dir: Path) -> Path:
    """Write one golden PR as a pretty-printed, stably ordered JSON file.

    Returns:
        The path the fixture was written to.
    """
    fixtures_dir.mkdir(parents=True, exist_ok=True)
    path = fixtures_dir / fixture_filename(golden.repo_url, golden.pr_number)
    payload = json.dumps(
        golden.model_dump(), indent=2, sort_keys=True, ensure_ascii=False
    )
    path.write_text(payload + "\n", encoding="utf-8")
    return path


def load_fixture(path: Path) -> GoldenPR:
    """Load one golden PR fixture from disk."""
    return GoldenPR.model_validate_json(path.read_text(encoding="utf-8"))


def load_fixtures(fixtures_dir: Path) -> List[GoldenPR]:
    """Load every ``*.json`` fixture in a directory, sorted by file name."""
    return [
        load_fixture(path) for path in sorted(fixtures_dir.glob("*.json"))
    ]


__all__ = [
    "HumanComment",
    "GoldenPR",
    "Finding",
    "EvalResult",
    "MatchedPair",
    "JudgedFinding",
    "PRScore",
    "EvalReport",
    "parse_repo",
    "fixture_filename",
    "save_fixture",
    "load_fixture",
    "load_fixtures",
]
