"""Deterministic code-quality score from the severity breakdown."""

from app.agents.ai_workflow import compute_quality_score


def test_no_issues_is_perfect_score():
    breakdown = {"critical": 0, "high": 0, "medium": 0, "low": 0}
    assert compute_quality_score(breakdown, 5) == 100.0


def test_score_penalizes_by_severity_per_file():
    # 1 critical (25) + 2 medium (8) = 33 penalty over 2 files -> 100 - 16.5
    breakdown = {"critical": 1, "high": 0, "medium": 2, "low": 0}
    assert compute_quality_score(breakdown, 2) == 83.5


def test_score_floors_at_zero():
    assert compute_quality_score({"critical": 100}, 1) == 0.0


def test_zero_files_does_not_divide_by_zero():
    assert compute_quality_score({"low": 1}, 0) == 99.0
