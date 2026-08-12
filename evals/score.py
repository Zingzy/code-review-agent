"""Score a runner output against the golden-set fixtures.

Deterministic matching first (same path, |Δline| <= 5, greedy
one-to-one), then the LLM judge for semantic matches and for validity of
unmatched findings. Judge calls are capped; every truncation is logged
and reflected in the report rather than silently improving the numbers.

Metrics:
    recall     = matched substantive human comments / total substantive
                 human comments
    precision  = findings that matched a human comment or were judged
                 valid / total findings
    FP rate    = 1 - precision

Questions to the author are reported as their own count, outside
precision/recall. Failed PR runs are excluded from metric denominators
but reported as failures.

Usage:
    uv run python -m evals.score [--run evals/out/run.json]
        [--max-judge-calls 200] [--out evals/out/report.json]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional, Protocol, Sequence, Tuple

from evals.judge import Judge, ValidityVerdict
from evals.models import (
    EvalReport,
    EvalResult,
    Finding,
    GoldenPR,
    HumanComment,
    JudgedFinding,
    MatchedPair,
    PRScore,
    load_fixtures,
    parse_repo,
)

LINE_TOLERANCE = 5
DEFAULT_MAX_JUDGE_CALLS = 200
DEFAULT_RUN = Path("evals/out/run.json")
DEFAULT_OUT = Path("evals/out/report.json")
DEFAULT_FIXTURES_DIR = Path("evals/fixtures")


class MatchJudge(Protocol):
    """The judge interface the scorer needs (see ``evals.judge.Judge``)."""

    def judge_match(
        self, human_comment: HumanComment, finding: Finding
    ) -> bool: ...

    def judge_validity(
        self, finding: Finding, patch_excerpt: str
    ) -> ValidityVerdict: ...


class JudgeBudget:
    """A shared cap on judge calls across the whole scoring run.

    ``take()`` grants one call while the budget lasts; once exhausted it
    denies and records the truncation so the report can show it.
    """

    def __init__(self, max_calls: int) -> None:
        self.max_calls = max_calls
        self.calls = 0
        self.denied = 0

    def take(self) -> bool:
        """Try to spend one judge call; ``False`` once the cap is hit."""
        if self.calls < self.max_calls:
            self.calls += 1
            return True
        self.denied += 1
        return False

    @property
    def truncated(self) -> bool:
        """Whether any judge call was denied by the cap."""
        return self.denied > 0


def deterministic_match(
    human_comments: Sequence[HumanComment], findings: Sequence[Finding]
) -> Tuple[List[MatchedPair], List[HumanComment], List[Finding]]:
    """Greedy one-to-one matching: same path, |Δline| <= ``LINE_TOLERANCE``.

    Each human comment claims at most one finding (the closest by line
    delta among the still-unclaimed ones), so a single finding can never
    satisfy two comments. Comments without a line are left for the judge.

    Returns:
        ``(matched pairs, missed human comments, unmatched findings)``.
    """
    matched: List[MatchedPair] = []
    missed: List[HumanComment] = []
    remaining = list(findings)

    for comment in human_comments:
        if comment.path is None or comment.line is None:
            missed.append(comment)
            continue
        candidates = [
            (abs(finding.line - comment.line), index)
            for index, finding in enumerate(remaining)
            if finding.path == comment.path
            and finding.line is not None
            and abs(finding.line - comment.line) <= LINE_TOLERANCE
        ]
        if not candidates:
            missed.append(comment)
            continue
        _, best_index = min(candidates)
        matched.append(
            MatchedPair(
                human=comment,
                finding=remaining.pop(best_index),
                method="deterministic",
            )
        )
    return matched, missed, remaining


def score_pr(
    golden: GoldenPR,
    result: EvalResult,
    judge: MatchJudge,
    budget: JudgeBudget,
) -> PRScore:
    """Score one PR: deterministic pass, judge matches, judge validity.

    Questions to the author are counted separately and never enter the
    matched/unmatched pools. When the judge budget runs out, remaining
    candidates keep their conservative default (missed / not valid) and
    the score is flagged as truncated.
    """
    label = f"{golden.repo_url}#{golden.pr_number}"
    if not result.succeeded:
        return PRScore(
            repo_url=golden.repo_url,
            pr_number=golden.pr_number,
            failed=True,
            error=result.error,
        )

    questions = [f for f in result.findings if f.is_question]
    defects = [f for f in result.findings if not f.is_question]

    calls_before = budget.calls
    matched, missed, unmatched = deterministic_match(
        golden.human_comments, defects
    )

    # Judge pass 1: semantic matches for the comments the deterministic
    # pass missed. Candidates are restricted to the same file when the
    # comment names one; PR-level comments may match any finding.
    still_missed: List[HumanComment] = []
    for comment in missed:
        match_index: Optional[int] = None
        for index, finding in enumerate(unmatched):
            if comment.path is not None and finding.path != comment.path:
                continue
            if not budget.take():
                break
            if judge.judge_match(comment, finding):
                match_index = index
                break
        if match_index is None:
            still_missed.append(comment)
        else:
            matched.append(
                MatchedPair(
                    human=comment,
                    finding=unmatched.pop(match_index),
                    method="judge",
                )
            )

    # Judge pass 2: validity of findings no human comment covers.
    judged: List[JudgedFinding] = []
    for finding in unmatched:
        if budget.take():
            verdict = judge.judge_validity(
                finding, golden.patches.get(finding.path, "")
            )
            judged.append(
                JudgedFinding(
                    finding=finding,
                    valid=verdict.valid,
                    reason=verdict.reason,
                )
            )
        else:
            judged.append(
                JudgedFinding(
                    finding=finding,
                    valid=False,
                    reason="judge call budget exhausted; defaulted to not valid",
                )
            )

    truncated = budget.truncated
    if truncated:
        print(
            f"  judge budget exhausted while scoring {label}; "
            "remaining items defaulted to missed / not valid",
            file=sys.stderr,
        )
    return PRScore(
        repo_url=golden.repo_url,
        pr_number=golden.pr_number,
        matched=matched,
        missed=still_missed,
        unmatched=judged,
        questions=len(questions),
        judge_calls=budget.calls - calls_before,
        judge_truncated=truncated,
    )


def aggregate(scores: Sequence[PRScore]) -> EvalReport:
    """Aggregate per-PR scores into the three headline metrics.

    Failed PRs are excluded from every denominator (an infrastructure
    failure is not a review miss) but stay visible via ``failed_prs``.
    Metrics are ``None`` when their denominator is zero.
    """
    scored = [s for s in scores if not s.failed]
    total_humans = sum(len(s.matched) + len(s.missed) for s in scored)
    matched_humans = sum(len(s.matched) for s in scored)
    total_findings = sum(len(s.matched) + len(s.unmatched) for s in scored)
    matched_findings = sum(len(s.matched) for s in scored)
    judge_validated = sum(
        1 for s in scored for judged in s.unmatched if judged.valid
    )

    precision = (
        (matched_findings + judge_validated) / total_findings
        if total_findings
        else None
    )
    recall = matched_humans / total_humans if total_humans else None

    return EvalReport(
        scores=list(scores),
        total_prs=len(scores),
        failed_prs=len(scores) - len(scored),
        total_human_comments=total_humans,
        matched_human_comments=matched_humans,
        total_findings=total_findings,
        matched_findings=matched_findings,
        judge_validated=judge_validated,
        questions=sum(s.questions for s in scored),
        judge_calls=sum(s.judge_calls for s in scores),
        judge_truncated=any(s.judge_truncated for s in scores),
        precision=precision,
        recall=recall,
        false_positive_rate=(
            1.0 - precision if precision is not None else None
        ),
    )


def _load_run(path: Path) -> List[EvalResult]:
    """Load the runner's raw output JSON into ``EvalResult`` entries."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    return [EvalResult(**entry) for entry in payload.get("results", [])]


def _fixture_key(repo_url: str, pr_number: int) -> str:
    owner, repo = parse_repo(repo_url)
    return f"{owner}/{repo}#{pr_number}"


def _format_metric(value: Optional[float]) -> str:
    return f"{value:.3f}" if value is not None else "n/a"


def _print_report(report: EvalReport) -> None:
    """Per-PR table plus the aggregate block, on stdout."""
    header = (
        f"{'PR':<45} {'matched':>8} {'missed':>7} {'FP':>4} "
        f"{'valid':>6} {'quest':>6} {'status':>8}"
    )
    print(header)
    print("-" * len(header))
    for score in report.scores:
        label = _fixture_key(score.repo_url, score.pr_number)
        if score.failed:
            print(f"{label:<45} {'-':>8} {'-':>7} {'-':>4} {'-':>6} {'-':>6} "
                  f"{'FAILED':>8}")
            continue
        false_positives = sum(1 for j in score.unmatched if not j.valid)
        validated = sum(1 for j in score.unmatched if j.valid)
        print(
            f"{label:<45} {len(score.matched):>8} {len(score.missed):>7} "
            f"{false_positives:>4} {validated:>6} {score.questions:>6} "
            f"{'ok':>8}"
        )
    print("-" * len(header))
    print(
        f"PRs scored: {report.total_prs - report.failed_prs}/"
        f"{report.total_prs} (failed: {report.failed_prs})\n"
        f"Human comments: {report.matched_human_comments}/"
        f"{report.total_human_comments} matched\n"
        f"Findings: {report.total_findings} "
        f"({report.matched_findings} matched, "
        f"{report.judge_validated} judge-validated)\n"
        f"Questions to author: {report.questions}\n"
        f"Judge calls: {report.judge_calls}"
        + (" (TRUNCATED by cap)" if report.judge_truncated else "")
    )
    print(
        f"precision={_format_metric(report.precision)} "
        f"recall={_format_metric(report.recall)} "
        f"fp_rate={_format_metric(report.false_positive_rate)}"
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point: score a run output and write the report."""
    parser = argparse.ArgumentParser(
        description="Score a reviewer run against the golden set."
    )
    parser.add_argument(
        "--run",
        type=Path,
        default=DEFAULT_RUN,
        help=f"Runner output JSON (default: {DEFAULT_RUN}).",
    )
    parser.add_argument(
        "--fixtures-dir",
        type=Path,
        default=DEFAULT_FIXTURES_DIR,
        help=f"Fixtures directory (default: {DEFAULT_FIXTURES_DIR}).",
    )
    parser.add_argument(
        "--max-judge-calls",
        type=int,
        default=DEFAULT_MAX_JUDGE_CALLS,
        help=f"Judge call cap (default: {DEFAULT_MAX_JUDGE_CALLS}).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help=f"Report output path (default: {DEFAULT_OUT}).",
    )
    args = parser.parse_args(argv)

    results = _load_run(args.run)
    if not results:
        print(f"No results in {args.run}", file=sys.stderr)
        return 1

    goldens = {
        _fixture_key(g.repo_url, g.pr_number): g
        for g in load_fixtures(args.fixtures_dir)
    }
    judge = Judge()
    budget = JudgeBudget(args.max_judge_calls)

    scores: List[PRScore] = []
    for result in results:
        key = _fixture_key(result.repo_url, result.pr_number)
        golden = goldens.get(key)
        if golden is None:
            print(f"No fixture for {key}; cannot score it.", file=sys.stderr)
            return 1
        scores.append(score_pr(golden, result, judge, budget))

    report = aggregate(scores)
    _print_report(report)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        report.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
