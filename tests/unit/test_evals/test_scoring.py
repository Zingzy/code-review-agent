"""Tests for eval scoring: deterministic matching, judge pass, metrics.

The LLM judge is faked/mocked throughout — no provider calls.
"""

from unittest.mock import MagicMock

import pytest

from evals.judge import Judge, MatchVerdict, ValidityVerdict
from evals.models import (
    EvalResult,
    Finding,
    GoldenPR,
    HumanComment,
    JudgedFinding,
    MatchedPair,
    PRScore,
)
from evals.score import (
    JudgeBudget,
    aggregate,
    deterministic_match,
    score_pr,
)

REPO = "https://github.com/encode/httpx"


def human(path="a.py", line=10, body="This loop never terminates on error."):
    return HumanComment(path=path, line=line, body=body, author="reviewer")


def finding(path="a.py", line=10, description="Loop never terminates.", **kw):
    return Finding(path=path, line=line, description=description, **kw)


def golden(comments, patches=None):
    return GoldenPR(
        repo_url=REPO,
        pr_number=1,
        head_sha="deadbeef",
        human_comments=comments,
        patches=patches or {},
    )


def result(findings, succeeded=True, error=None):
    return EvalResult(
        repo_url=REPO,
        pr_number=1,
        succeeded=succeeded,
        findings=findings,
        error=error,
    )


class FakeJudge:
    """Scripted judge recording every call."""

    def __init__(self, match=False, valid=False):
        self.match = match
        self.valid = valid
        self.match_calls = []
        self.validity_calls = []

    def judge_match(self, human_comment, finding):
        self.match_calls.append((human_comment, finding))
        return self.match

    def judge_validity(self, finding, patch_excerpt):
        self.validity_calls.append((finding, patch_excerpt))
        return ValidityVerdict(valid=self.valid, reason="scripted")


class TestDeterministicMatch:
    def test_same_path_within_line_tolerance_matches(self):
        matched, missed, unmatched = deterministic_match(
            [human(line=10)], [finding(line=15)]
        )
        assert len(matched) == 1
        assert matched[0].method == "deterministic"
        assert missed == [] and unmatched == []

    def test_line_delta_beyond_tolerance_does_not_match(self):
        matched, missed, unmatched = deterministic_match(
            [human(line=10)], [finding(line=16)]
        )
        assert matched == []
        assert len(missed) == 1 and len(unmatched) == 1

    def test_different_path_does_not_match(self):
        matched, missed, unmatched = deterministic_match(
            [human(path="a.py")], [finding(path="b.py")]
        )
        assert matched == []

    def test_greedy_matching_never_double_counts_a_finding(self):
        matched, missed, unmatched = deterministic_match(
            [human(line=10), human(line=12)], [finding(line=11)]
        )
        assert len(matched) == 1
        assert len(missed) == 1
        assert unmatched == []

    def test_closest_finding_wins(self):
        far = finding(line=14, description="far")
        near = finding(line=11, description="near")
        matched, _, unmatched = deterministic_match([human(line=10)], [far, near])
        assert matched[0].finding.description == "near"
        assert unmatched == [far]

    def test_comment_without_line_is_left_to_the_judge(self):
        matched, missed, _ = deterministic_match(
            [human(path=None, line=None)], [finding()]
        )
        assert matched == []
        assert len(missed) == 1


class TestScorePR:
    def test_judge_match_pairs_missed_comment_with_finding(self):
        judge = FakeJudge(match=True)
        score = score_pr(
            golden([human(line=100)]),
            result([finding(line=10)]),
            judge,
            JudgeBudget(10),
        )
        assert len(score.matched) == 1
        assert score.matched[0].method == "judge"
        assert score.missed == [] and score.unmatched == []
        assert len(judge.match_calls) == 1

    def test_judge_rejection_leaves_comment_missed(self):
        judge = FakeJudge(match=False, valid=False)
        score = score_pr(
            golden([human(line=100)]),
            result([finding(line=10)]),
            judge,
            JudgeBudget(10),
        )
        assert score.matched == []
        assert len(score.missed) == 1
        assert len(score.unmatched) == 1
        assert score.unmatched[0].valid is False

    def test_unmatched_finding_judged_valid_with_patch_excerpt(self):
        judge = FakeJudge(valid=True)
        score = score_pr(
            golden([], patches={"a.py": "@@ -1 +1 @@"}),
            result([finding()]),
            judge,
            JudgeBudget(10),
        )
        assert score.unmatched[0].valid is True
        assert judge.validity_calls[0][1] == "@@ -1 +1 @@"

    def test_questions_are_counted_outside_precision(self):
        judge = FakeJudge()
        score = score_pr(
            golden([]),
            result([finding(is_question=True)]),
            judge,
            JudgeBudget(10),
        )
        assert score.questions == 1
        assert score.matched == [] and score.unmatched == []
        assert judge.validity_calls == []

    def test_judge_budget_cap_is_honored(self):
        judge = FakeJudge(match=False, valid=True)
        budget = JudgeBudget(1)
        score = score_pr(
            golden([human(line=100)]),
            result([finding(line=10)]),
            judge,
            budget,
        )
        # One match call consumes the budget; validity is never judged.
        assert len(judge.match_calls) + len(judge.validity_calls) == 1
        assert score.judge_truncated is True
        assert score.unmatched[0].valid is False
        assert "budget" in score.unmatched[0].reason

    def test_failed_run_scores_as_failure(self):
        score = score_pr(
            golden([human()]),
            result([], succeeded=False, error="timed out"),
            FakeJudge(),
            JudgeBudget(10),
        )
        assert score.failed is True
        assert score.error == "timed out"


class TestAggregate:
    def make_score(
        self,
        matched=0,
        judge_matched=0,
        missed=0,
        valid=0,
        invalid=0,
        questions=0,
        failed=False,
    ):
        pairs = [
            MatchedPair(human=human(), finding=finding(), method="deterministic")
            for _ in range(matched)
        ] + [
            MatchedPair(human=human(), finding=finding(), method="judge")
            for _ in range(judge_matched)
        ]
        return PRScore(
            repo_url=REPO,
            pr_number=1,
            failed=failed,
            matched=pairs,
            missed=[human() for _ in range(missed)],
            unmatched=(
                [JudgedFinding(finding=finding(), valid=True) for _ in range(valid)]
                + [
                    JudgedFinding(finding=finding(), valid=False)
                    for _ in range(invalid)
                ]
            ),
            questions=questions,
        )

    def test_metric_arithmetic(self):
        score = self.make_score(
            matched=2,
            judge_matched=1,
            missed=1,
            valid=1,
            invalid=1,
            questions=2,
        )
        report = aggregate([score])
        # 4 humans, 3 matched; 5 findings, 3 matched + 1 judge-validated.
        assert report.recall == pytest.approx(0.75)
        assert report.precision == pytest.approx(0.8)
        assert report.false_positive_rate == pytest.approx(0.2)
        assert report.judge_validated == 1
        assert report.questions == 2
        assert report.total_human_comments == 4
        assert report.total_findings == 5

    def test_zero_denominators_yield_none(self):
        report = aggregate([self.make_score()])
        assert report.precision is None
        assert report.recall is None
        assert report.false_positive_rate is None

    def test_failed_prs_are_excluded_from_metrics_but_counted(self):
        good = self.make_score(matched=1)
        bad = self.make_score(missed=3, failed=True)
        report = aggregate([good, bad])
        assert report.failed_prs == 1
        assert report.total_prs == 2
        assert report.recall == pytest.approx(1.0)


class TestJudge:
    def make_judge(self, verdict):
        client = MagicMock()
        client.chat.completions.create.return_value = verdict
        return Judge(client=client), client

    def test_judge_match_returns_verdict_boolean(self):
        judge, client = self.make_judge(
            MatchVerdict(is_match=True, reason="same root cause")
        )
        assert judge.judge_match(human(), finding()) is True
        kwargs = client.chat.completions.create.call_args.kwargs
        assert kwargs["response_model"] is MatchVerdict

    def test_judge_validity_returns_structured_verdict(self):
        judge, client = self.make_judge(
            ValidityVerdict(valid=False, reason="not evidenced in the patch")
        )
        verdict = judge.judge_validity(finding(), "@@ -1 +1 @@")
        assert verdict.valid is False
        assert verdict.reason == "not evidenced in the patch"
        kwargs = client.chat.completions.create.call_args.kwargs
        assert kwargs["response_model"] is ValidityVerdict

    def test_prompts_are_skeptical_by_default(self):
        judge, client = self.make_judge(MatchVerdict(is_match=False, reason="unsure"))
        judge.judge_match(human(), finding())
        messages = client.chat.completions.create.call_args.kwargs["messages"]
        text = " ".join(m["content"] for m in messages).lower()
        assert "not a match" in text or "not-a-match" in text


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
