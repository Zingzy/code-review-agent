"""Fetch and freeze golden-set fixtures from GitHub.

Reads ``evals/manifest.yaml``, pulls each PR's metadata, human review
comments, and per-file patch excerpts once, and writes them to
``evals/fixtures/`` as committed JSON. Evals then never touch GitHub
again — fixtures stay reproducible even as the live PRs evolve.

Usage:
    uv run python -m evals.fetch_fixtures [--pr owner/repo#num]
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any, List, Mapping, Optional, Sequence

import yaml
from pydantic import BaseModel, Field

from app.services.github import GitHubService
from evals.models import GoldenPR, HumanComment, parse_repo, save_fixture

DEFAULT_MANIFEST = Path("evals/manifest.yaml")
DEFAULT_FIXTURES_DIR = Path("evals/fixtures")

# Comments shorter than this carry no reviewable substance.
MIN_BODY_CHARS = 30

# Patch excerpts frozen for the LLM judge are capped per file so one big
# refactor cannot bloat the fixture set.
PATCH_EXCERPT_CAP = 4000

# Pure-approval bodies, compared after normalization (lowercased, emoji
# and punctuation stripped).
_APPROVAL_BODIES = frozenset(
    {
        "lgtm",
        "+1",
        "-1",
        "nice",
        "thanks",
        "ship it",
        "looks good",
        "looks good to me",
        "approved",
    }
)


class ManifestEntry(BaseModel):
    """One curated golden-set entry from ``manifest.yaml``."""

    repo_url: str
    pr_number: int
    notes: str = Field(
        default="", description="Why this PR belongs in the golden set."
    )


def load_manifest(path: Path) -> List[ManifestEntry]:
    """Load the golden-set manifest.

    The manifest is a YAML mapping with a ``prs`` list of
    ``{repo_url, pr_number, notes}`` entries.
    """
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return [ManifestEntry(**entry) for entry in (data.get("prs") or [])]


def is_substantive(comment: Mapping[str, Any]) -> bool:
    """Whether a review comment carries reviewable substance.

    Drops bot authors (``[bot]`` suffix), bodies shorter than
    ``MIN_BODY_CHARS``, and pure approvals (``LGTM``, ``+1``,
    emoji-only bodies).
    """
    author = comment.get("author") or ""
    if author.endswith("[bot]"):
        return False

    body = (comment.get("body") or "").strip()
    if len(body) < MIN_BODY_CHARS:
        return False

    normalized = re.sub(r"[^a-z0-9+\- ]", " ", body.lower())
    normalized = " ".join(normalized.split())
    if not normalized or normalized in _APPROVAL_BODIES:
        return False

    return True


def fetch_golden_pr(
    service: GitHubService, repo_url: str, pr_number: int
) -> GoldenPR:
    """Fetch one PR and freeze it as a golden-set entry.

    Keeps only substantive comments from humans other than the PR author
    (author replies like "fixed, thanks" are conversation, not review),
    sorted by ``(path, line, body)`` for stable fixture diffs. Per-file
    patch excerpts are frozen alongside so the scorer's judge never needs
    GitHub.
    """
    metadata = service.get_pull_request_metadata(repo_url, pr_number)
    pr_author = metadata["author"]["login"]

    comments = service.get_existing_review_comments(repo_url, pr_number)
    human_comments = [
        HumanComment(**comment)
        for comment in comments
        if is_substantive(comment) and comment.get("author") != pr_author
    ]
    human_comments.sort(key=lambda c: (c.path or "", c.line or 0, c.body))

    files = service.get_pull_request_files(repo_url, pr_number)
    patches = {
        file["filename"]: file["patch"][:PATCH_EXCERPT_CAP]
        for file in files["files"]
        if file.get("patch")
    }

    return GoldenPR(
        repo_url=repo_url,
        pr_number=pr_number,
        head_sha=metadata["head"]["sha"],
        human_comments=human_comments,
        patches=patches,
    )


def _matches_selector(entry: ManifestEntry, selector: str) -> bool:
    """Whether a manifest entry matches an ``owner/repo#num`` selector."""
    owner, repo = parse_repo(entry.repo_url)
    return f"{owner}/{repo}#{entry.pr_number}" == selector


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point: fetch fixtures for every manifest entry."""
    parser = argparse.ArgumentParser(
        description="Freeze golden-set PR fixtures from GitHub."
    )
    parser.add_argument(
        "--pr",
        default=None,
        help="Fetch only this manifest entry (format: owner/repo#num).",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST,
        help=f"Manifest path (default: {DEFAULT_MANIFEST}).",
    )
    parser.add_argument(
        "--fixtures-dir",
        type=Path,
        default=DEFAULT_FIXTURES_DIR,
        help=f"Output directory (default: {DEFAULT_FIXTURES_DIR}).",
    )
    args = parser.parse_args(argv)

    entries = load_manifest(args.manifest)
    if args.pr:
        entries = [e for e in entries if _matches_selector(e, args.pr)]
        if not entries:
            print(f"No manifest entry matches {args.pr!r}", file=sys.stderr)
            return 1
    if not entries:
        print("Manifest has no PR entries; nothing to fetch.", file=sys.stderr)
        return 1

    service = GitHubService()
    failures = 0
    for entry in entries:
        label = f"{entry.repo_url}#{entry.pr_number}"
        try:
            golden = fetch_golden_pr(service, entry.repo_url, entry.pr_number)
        except Exception as exc:  # keep going; report at the end
            failures += 1
            print(f"FAILED  {label}: {exc}", file=sys.stderr)
            continue
        path = save_fixture(golden, args.fixtures_dir)
        print(
            f"wrote {path} "
            f"({len(golden.human_comments)} substantive human comment(s), "
            f"{len(golden.patches)} patch excerpt(s))"
        )

    if failures:
        print(f"{failures} fetch(es) failed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
