"""
Deterministic duplicate guard for PR comment posting.

Layer 2 of the two-layer dedup: whatever the model decided upstream
(`should_report` / `skip_reason`), nothing that matches a comment already
on the PR — or another finding from the same run — may reach posting.
Pure functions only; every drop is logged with its reason.
"""

import re
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Set, Tuple

from app.utils.logger import logger

# An existing comment within this many lines of a finding on the same file
# counts as already covering it (review comments drift as commits land).
EXISTING_LINE_PROXIMITY = 3

# Two findings from the same run on the same file within this many lines
# and with fuzzy-similar descriptions are the same finding twice.
INTRA_RUN_LINE_PROXIMITY = 2
INTRA_RUN_SIMILARITY = 0.7


def filter_postable(
    issues: List[Dict[str, Any]],
    existing_comments: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split findings into what may be posted and what must be skipped.

    Args:
        issues: Flattened findings, each carrying `file_path` plus the
            standard issue fields (`line`, `description`, `should_report`,
            `skip_reason`, `is_question`, ...).
        existing_comments: Comments already on the PR, as returned by
            `GitHubService.get_existing_review_comments`.

    Returns:
        (postable, skipped): postable findings pass through unchanged;
        skipped entries are copies with `skip_reason` set. Every skip is
        logged with `{path, line, skip_reason}`.

    Drop rules, in order:
        1. the model marked it `should_report=False` (layer 1's verdict);
        2. questions to the author — they belong in the summary body,
           never as inline comments;
        3. an existing comment sits on the same path within ±3 lines;
        4. an already-kept finding from this run sits on the same path
           within ±2 lines with a fuzzy-similar description (>= 0.7).
    """
    postable: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []

    def skip(issue: Dict[str, Any], reason: str) -> None:
        skipped.append({**issue, "skip_reason": reason})
        logger.info(
            "Posting guard skipped finding "
            f"{{'path': {issue.get('file_path')!r}, "
            f"'line': {issue.get('line')}, 'skip_reason': {reason!r}}}"
        )

    for issue in issues:
        if not issue.get("should_report", True):
            skip(issue, issue.get("skip_reason") or "duplicate")
        elif issue.get("is_question"):
            skip(issue, "question")
        elif _covered_by_existing(issue, existing_comments):
            skip(issue, "duplicate")
        elif _duplicates_kept_finding(issue, postable):
            skip(issue, "intra_run_duplicate")
        else:
            postable.append(issue)

    return postable, skipped


def _covered_by_existing(
    issue: Dict[str, Any], existing_comments: List[Dict[str, Any]]
) -> bool:
    """True when an existing comment sits on the same path within ±3 lines."""
    path = issue.get("file_path")
    line = issue.get("line")
    if path is None or line is None:
        return False
    for comment in existing_comments:
        if comment.get("path") != path or comment.get("line") is None:
            continue
        if abs(comment["line"] - line) <= EXISTING_LINE_PROXIMITY:
            return True
    return False


def _duplicates_kept_finding(
    issue: Dict[str, Any], kept: List[Dict[str, Any]]
) -> bool:
    """True when an already-kept finding is the same problem said twice:
    same path, within ±2 lines, fuzzy-similar description (>= 0.7)."""
    path = issue.get("file_path")
    line = issue.get("line")
    description = (issue.get("description") or "").lower()
    for other in kept:
        if other.get("file_path") != path:
            continue
        if line is None or other.get("line") is None:
            continue
        if abs(other["line"] - line) > INTRA_RUN_LINE_PROXIMITY:
            continue
        other_description = (other.get("description") or "").lower()
        ratio = SequenceMatcher(None, description, other_description).ratio()
        if ratio >= INTRA_RUN_SIMILARITY:
            return True
    return False


# Unified-diff hunk header: "@@ -old_start[,count] +new_start[,count] @@".
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def patch_changed_lines(patch: Optional[str]) -> Set[int]:
    """RIGHT-side (new file) line numbers a unified diff actually changed.

    Walks each `@@` hunk tracking the new-file line counter: added lines
    are changed, context lines advance the counter, deletions and the
    `\\ No newline` marker do not. GitHub only accepts inline review
    comments on these lines. No patch means no valid positions.
    """
    if not patch:
        return set()
    changed: Set[int] = set()
    new_line: Optional[int] = None
    for raw in patch.splitlines():
        match = _HUNK_HEADER.match(raw)
        if match:
            new_line = int(match.group(1))
            continue
        if new_line is None:
            continue
        if raw.startswith("+"):
            changed.add(new_line)
            new_line += 1
        elif raw.startswith("-") or raw.startswith("\\"):
            continue
        else:
            new_line += 1
    return changed


def build_inline_comments(
    postable: List[Dict[str, Any]],
    patches: Dict[str, Optional[str]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split postable findings into inline comments and summary overflow.

    A finding becomes an inline comment only when its line is one the
    file's patch actually changed; everything else (lines outside the
    hunks, files without a patch) folds into the summary body instead of
    being posted at an invalid position.

    Returns:
        (inline, overflow): inline entries are `{path, line, body}` dicts
        ready for `GitHubService.post_review`; overflow entries are the
        original findings.
    """
    inline: List[Dict[str, Any]] = []
    overflow: List[Dict[str, Any]] = []
    for issue in postable:
        path = issue.get("file_path")
        line = issue.get("line")
        if line in patch_changed_lines(patches.get(path)):
            inline.append(
                {"path": path, "line": line, "body": _format_finding(issue)}
            )
        else:
            logger.info(
                f"Finding at {path} line {line} is outside the diff's "
                "changed lines; folding into the review summary."
            )
            overflow.append(issue)
    return inline, overflow


def _format_finding(issue: Dict[str, Any]) -> str:
    """One finding as a plain review-comment body (no tool branding)."""
    severity = str(issue.get("severity", "")).capitalize()
    issue_type = str(issue.get("type", "")).replace("_", " ")
    body = f"**{severity} ({issue_type}):** {issue.get('description', '')}"
    if issue.get("suggestion"):
        body += f"\n\nSuggested fix: {issue['suggestion']}"
    return body


def build_summary_body(
    summary: Dict[str, Any],
    overflow: List[Dict[str, Any]],
    inline_count: int,
) -> str:
    """The review's summary comment: overall assessment, counts, findings
    that could not be placed inline, and questions to the author.

    Contains no tool names or branding of any kind — it reads as a plain
    code review.
    """
    parts = ["## Review summary"]

    overall = summary.get("overall_summary")
    if overall:
        parts.append(str(overall))

    total = summary.get("total_issues", 0)
    counts_line = (
        f"**Findings:** {total} total, {inline_count} posted inline."
    )
    severity_breakdown = summary.get("severity_breakdown") or {}
    breakdown = ", ".join(
        f"{count} {name}"
        for name, count in severity_breakdown.items()
        if count
    )
    if breakdown:
        counts_line += f" Severity: {breakdown}."
    parts.append(counts_line)

    if overflow:
        bullets = "\n".join(
            f"- `{issue.get('file_path')}` line {issue.get('line')}: "
            f"{issue.get('description', '')}"
            + (
                f" Suggested fix: {issue['suggestion']}"
                if issue.get("suggestion")
                else ""
            )
            for issue in overflow
        )
        parts.append(
            "### Findings outside the changed lines\n"
            "These findings could not be attached to a changed line:\n"
            f"{bullets}"
        )

    questions = summary.get("questions_to_author") or []
    if questions:
        bullets = "\n".join(
            f"- {question.get('description', '')}" for question in questions
        )
        parts.append(f"### Questions to the author\n{bullets}")

    return "\n\n".join(parts)


__all__ = [
    "build_inline_comments",
    "build_summary_body",
    "filter_postable",
    "patch_changed_lines",
]
