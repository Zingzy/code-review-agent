# Eval Harness

Measures the reviewer against a golden set of real, human-reviewed pull
requests and reports **precision**, **recall**, and **false-positive
rate** — so every prompt, pipeline, or knowledge-base change becomes a
measured decision instead of a vibe.

## How it works

1. **Golden set.** `manifest.yaml` lists merged, Python-dominant PRs
   (≤ 15 changed files) that each received at least 3 substantive human
   review comments. Every entry's `notes` field records why it was
   chosen — comment quality is verified by reading, not by trusting
   counts.
2. **Frozen fixtures.** `fetch_fixtures.py` pulls each PR's human review
   comments, head SHA, and per-file patch excerpts **once** and commits
   them under `fixtures/`. Bot comments (`[bot]` authors), the PR
   author's own replies, bodies under 30 characters, and pure approvals
   ("LGTM", "+1", emoji-only) are dropped. Scoring never touches GitHub,
   so results stay reproducible as the live PRs evolve.
3. **Runner.** `run.py` drives the real system end-to-end through the
   HTTP API — submit, poll, fetch results — because that is what ships.
   PRs run sequentially (the pipeline parallelizes internally). Failed
   analyses are recorded as failures in the output, never silently
   skipped. Reviews are never posted back to the PRs.
4. **Scoring.** `score.py` matches agent findings to human comments
   deterministically first (same file, |Δline| ≤ 5, greedy one-to-one),
   then asks an LLM judge (`judge.py`) about semantic matches and about
   the validity of findings no human raised. Judge prompts are skeptical
   by default: when unsure, the verdict is not-a-match / not-valid.

## Metrics

- **recall** — matched substantive human comments / total substantive
  human comments.
- **precision** — findings that matched a human comment or were judged
  valid / total findings.
- **false-positive rate** — 1 − precision.

Judge-validated findings (valid but no human counterpart) are reported
as their own bucket so judge leniency can be audited. Questions to the
author are counted separately and never enter precision or recall.
Failed PR runs are excluded from metric denominators but reported.

## Usage

The reviewer stack (API + worker) must be running, e.g.
`docker compose up`. The judge uses the same `[llm]` configuration as
the app (add a `judge` entry under `[llm.tiers]` to pin a judge model).

```bash
make eval          # full golden set: run + score
make eval-quick    # first 3 fixtures only (sanity/cost check)
make eval-fetch    # re-freeze fixtures from GitHub (rarely needed)
```

Or directly, with the full option set:

```bash
uv run python -m evals.run [--limit N] [--prs owner/repo#num,...] \
    [--api-base http://localhost:8000] [--out evals/out/run.json] \
    [--timeout-s 900]

uv run python -m evals.score [--run evals/out/run.json] \
    [--max-judge-calls 200] [--out evals/out/report.json]

uv run python -m evals.fetch_fixtures [--pr owner/repo#num]
```

Cost controls: `--limit`/`--prs` bound the run; `--max-judge-calls`
caps judge spend (capped items keep their conservative default and the
report is flagged as truncated). Every skip, cap, and failure is visible
in the output — silent skips would fake good numbers.

## Layout

```
evals/
├── manifest.yaml     # curated golden set with per-PR rationale
├── fixtures/         # frozen human comments + patches (committed)
├── models.py         # pydantic models + fixture serialization
├── fetch_fixtures.py # freeze fixtures from GitHub
├── run.py            # drive the reviewer through the live API
├── score.py          # deterministic matching, metrics, report
├── judge.py          # skeptical LLM judge (litellm + instructor)
└── out/              # run.json / report.json (not committed)
```
