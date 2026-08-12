.PHONY: eval eval-fetch eval-quick test lint

# Run the full eval: drive the reviewer over every golden-set fixture
# through the live API, then score the results.
eval:
	uv run python -m evals.run
	uv run python -m evals.score

# Sanity/cost check: run and score only the first 3 fixtures.
eval-quick:
	uv run python -m evals.run --limit 3
	uv run python -m evals.score

# Re-freeze the golden-set fixtures from GitHub (rarely needed; fixtures
# are committed so evals stay reproducible).
eval-fetch:
	uv run python -m evals.fetch_fixtures

test:
	uv run pytest tests/unit -q

lint:
	uv run ruff check app/ evals/
