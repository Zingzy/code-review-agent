"""Run the reviewer against golden-set fixtures through the live HTTP API.

The runner drives the real system end-to-end — submit, poll, fetch
results — because that is what ships. PRs run sequentially: the pipeline
already parallelizes internally, and concurrent PRs would skew wall-clock
timings and rate limits. Failed analyses are recorded as failures in the
output, never silently skipped.

Usage:
    uv run python -m evals.run [--limit N] [--prs owner/repo#num,...]
        [--api-base http://localhost:8000] [--out evals/out/run.json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import httpx

from evals.models import (
    EvalResult,
    Finding,
    GoldenPR,
    load_fixtures,
    parse_repo,
)

DEFAULT_API_BASE = "http://localhost:8000"
DEFAULT_FIXTURES_DIR = Path("evals/fixtures")
DEFAULT_OUT = Path("evals/out/run.json")
DEFAULT_TIMEOUT_S = 1800.0
DEFAULT_POLL_INTERVAL_S = 10.0

_TERMINAL_FAILURES = ("failed", "cancelled")


class EvalRunError(RuntimeError):
    """One PR's analysis failed, was cancelled, or timed out."""


def _selector(golden: GoldenPR) -> str:
    """Human-readable ``owner/repo#num`` label for one golden PR."""
    owner, repo = parse_repo(golden.repo_url)
    return f"{owner}/{repo}#{golden.pr_number}"


def flatten_findings(results: Dict[str, Any]) -> List[Finding]:
    """Flatten an analysis-results payload into per-file findings.

    Questions to the author are kept but flagged via ``is_question`` so
    the scorer can report them outside precision/recall.
    """
    findings: List[Finding] = []
    for file_result in results.get("files") or []:
        path = file_result.get("path") or file_result.get("name") or ""
        for issue in file_result.get("issues") or []:
            findings.append(
                Finding(
                    path=path,
                    line=issue.get("line"),
                    description=issue.get("description") or "",
                    severity=issue.get("severity") or "low",
                    is_question=bool(issue.get("is_question", False)),
                )
            )
    return findings


def run_pr(
    api_base: str,
    golden: GoldenPR,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    client: Optional[httpx.Client] = None,
) -> List[Finding]:
    """Analyze one golden PR through the API and return its findings.

    Submits the PR (never with ``post_comments`` — evals must not write
    to real PRs), polls the status endpoint until the task completes,
    then fetches and flattens the results.

    Raises:
        EvalRunError: If the analysis fails, is cancelled, or the
            ``timeout_s`` deadline passes before completion.
    """
    owns_client = client is None
    if client is None:
        client = httpx.Client(base_url=api_base, timeout=30.0)
    try:
        payload = {"repo_url": golden.repo_url, "pr_number": golden.pr_number}
        # External golden-set repos exhaust anonymous GitHub rate limits fast;
        # pass a token through when the environment provides one.
        github_token = os.environ.get("GITHUB_TOKEN")
        if github_token:
            payload["github_token"] = github_token
        response = client.post("/api/v1/analyze-pr", json=payload)
        if response.status_code != 202:
            raise EvalRunError(
                f"submission rejected with HTTP {response.status_code}: "
                f"{response.text[:200]}"
            )
        task_id = response.json()["task_id"]

        deadline = time.monotonic() + timeout_s
        while True:
            status_response = client.get(f"/api/v1/status/{task_id}")
            status_response.raise_for_status()
            payload = status_response.json()
            state = payload["status"]
            if state == "completed":
                break
            if state in _TERMINAL_FAILURES:
                raise EvalRunError(
                    f"analysis {state}: {payload.get('error_message')}"
                )
            if time.monotonic() >= deadline:
                raise EvalRunError(
                    f"timed out after {timeout_s:g}s (last status: {state})"
                )
            time.sleep(poll_interval_s)

        results_response = client.get(f"/api/v1/results/{task_id}")
        results_response.raise_for_status()
        return flatten_findings(results_response.json())
    finally:
        if owns_client:
            client.close()


def run_many(
    api_base: str,
    goldens: Sequence[GoldenPR],
    timeout_s: float = DEFAULT_TIMEOUT_S,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    client: Optional[httpx.Client] = None,
) -> List[EvalResult]:
    """Run every golden PR sequentially, recording failures as results.

    Every PR yields exactly one ``EvalResult``; a failed analysis is a
    ``succeeded=False`` entry with its error message, never a silent skip.
    """
    results: List[EvalResult] = []
    for index, golden in enumerate(goldens, start=1):
        label = _selector(golden)
        print(f"[{index}/{len(goldens)}] analyzing {label} ...")
        started = time.monotonic()
        try:
            findings = run_pr(
                api_base,
                golden,
                timeout_s=timeout_s,
                poll_interval_s=poll_interval_s,
                client=client,
            )
        except (EvalRunError, httpx.HTTPError) as exc:
            duration = time.monotonic() - started
            print(f"    FAILED after {duration:.1f}s: {exc}", file=sys.stderr)
            results.append(
                EvalResult(
                    repo_url=golden.repo_url,
                    pr_number=golden.pr_number,
                    succeeded=False,
                    error=str(exc),
                    duration_s=round(duration, 2),
                )
            )
            continue
        duration = time.monotonic() - started
        questions = sum(1 for f in findings if f.is_question)
        print(
            f"    done in {duration:.1f}s: {len(findings)} finding(s), "
            f"of which {questions} question(s) to the author"
        )
        results.append(
            EvalResult(
                repo_url=golden.repo_url,
                pr_number=golden.pr_number,
                succeeded=True,
                findings=findings,
                duration_s=round(duration, 2),
            )
        )
    return results


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point: run fixtures against the API and write raw results."""
    parser = argparse.ArgumentParser(
        description="Run the reviewer against the golden set via the API."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Run at most N fixtures (the rest are listed as skipped).",
    )
    parser.add_argument(
        "--prs",
        default=None,
        help="Comma-separated owner/repo#num selectors to run.",
    )
    parser.add_argument(
        "--api-base",
        default=DEFAULT_API_BASE,
        help=f"Reviewer API base URL (default: {DEFAULT_API_BASE}).",
    )
    parser.add_argument(
        "--fixtures-dir",
        type=Path,
        default=DEFAULT_FIXTURES_DIR,
        help=f"Fixtures directory (default: {DEFAULT_FIXTURES_DIR}).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help=f"Raw results output path (default: {DEFAULT_OUT}).",
    )
    parser.add_argument(
        "--timeout-s",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"Per-PR timeout in seconds (default: {DEFAULT_TIMEOUT_S:g}).",
    )
    args = parser.parse_args(argv)

    goldens = load_fixtures(args.fixtures_dir)
    if not goldens:
        print(f"No fixtures found in {args.fixtures_dir}", file=sys.stderr)
        return 1

    if args.prs:
        wanted = {s.strip() for s in args.prs.split(",") if s.strip()}
        missing = wanted - {_selector(g) for g in goldens}
        if missing:
            print(
                f"No fixture for selector(s): {', '.join(sorted(missing))}",
                file=sys.stderr,
            )
            return 1
        goldens = [g for g in goldens if _selector(g) in wanted]

    skipped: List[str] = []
    if args.limit is not None and args.limit < len(goldens):
        skipped = [_selector(g) for g in goldens[args.limit :]]
        print(
            f"--limit {args.limit}: skipping {len(skipped)} fixture(s): "
            f"{', '.join(skipped)}"
        )
        goldens = goldens[: args.limit]

    started_at = datetime.now(timezone.utc).isoformat()
    results = run_many(
        args.api_base, goldens, timeout_s=args.timeout_s
    )

    failed = sum(1 for r in results if not r.succeeded)
    output = {
        "api_base": args.api_base,
        "started_at": started_at,
        "ran": len(results),
        "failed": failed,
        "skipped": skipped,
        "results": [r.model_dump() for r in results],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(output, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(
        f"wrote {args.out}: {len(results)} PR(s) run, {failed} failed, "
        f"{len(skipped)} skipped by --limit"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
