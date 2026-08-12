"""Tests for the eval golden-set models and fixture fetcher.

No network: GitHub access is exercised through a mocked service object.
"""

from unittest.mock import MagicMock

import pytest

from evals.fetch_fixtures import (
    fetch_golden_pr,
    is_substantive,
    load_manifest,
)
from evals.models import (
    GoldenPR,
    HumanComment,
    fixture_filename,
    load_fixture,
    load_fixtures,
    save_fixture,
)


def make_comment(**overrides):
    """A comment dict in the shape GitHubService returns."""
    comment = {
        "path": "app/example.py",
        "line": 42,
        "body": "This helper swallows the exception; re-raise it instead.",
        "author": "reviewer",
    }
    comment.update(overrides)
    return comment


class TestIsSubstantive:
    def test_keeps_real_review_comment(self):
        assert is_substantive(make_comment()) is True

    def test_keeps_pr_level_comment_without_path_or_line(self):
        comment = make_comment(path=None, line=None)
        assert is_substantive(comment) is True

    def test_drops_bot_authors(self):
        comment = make_comment(author="codecov[bot]")
        assert is_substantive(comment) is False

    def test_drops_short_bodies(self):
        comment = make_comment(body="Please fix this.")
        assert is_substantive(comment) is False

    def test_drops_empty_and_missing_bodies(self):
        assert is_substantive(make_comment(body="")) is False
        assert is_substantive(make_comment(body=None)) is False

    def test_drops_pure_approvals(self):
        assert is_substantive(make_comment(body="LGTM")) is False
        assert is_substantive(make_comment(body="+1")) is False

    def test_drops_emoji_only_bodies(self):
        comment = make_comment(body="\U0001f389 \U0001f680 \U0001f44d \U0001f44d \U0001f44d \U0001f44d")
        assert is_substantive(comment) is False


class TestFixtureRoundTrip:
    def golden(self) -> GoldenPR:
        return GoldenPR(
            repo_url="https://github.com/encode/httpx",
            pr_number=123,
            head_sha="abc123def456",
            human_comments=[
                HumanComment(
                    path="httpx/_client.py",
                    line=10,
                    body="This retry loop never terminates on connect errors.",
                    author="reviewer",
                ),
                HumanComment(
                    path=None,
                    line=None,
                    body="The changelog entry is missing for this behavior change.",
                    author="maintainer",
                ),
            ],
            patches={"httpx/_client.py": "@@ -1,3 +1,4 @@\n+import anyio\n"},
        )

    def test_fixture_filename_uses_owner_repo_pr(self):
        name = fixture_filename("https://github.com/encode/httpx", 123)
        assert name == "encode__httpx__123.json"

    def test_save_then_load_round_trips(self, tmp_path):
        golden = self.golden()
        path = save_fixture(golden, tmp_path)
        assert path.name == "encode__httpx__123.json"
        assert load_fixture(path) == golden

    def test_save_is_deterministic(self, tmp_path):
        golden = self.golden()
        first = save_fixture(golden, tmp_path).read_text()
        second = save_fixture(golden, tmp_path).read_text()
        assert first == second
        # Pretty-printed for reviewable diffs.
        assert "\n  " in first

    def test_load_fixtures_reads_every_fixture(self, tmp_path):
        golden = self.golden()
        other = golden.model_copy(update={"pr_number": 456})
        save_fixture(golden, tmp_path)
        save_fixture(other, tmp_path)
        loaded = load_fixtures(tmp_path)
        assert {g.pr_number for g in loaded} == {123, 456}


class TestLoadManifest:
    def test_loads_entries_with_notes(self, tmp_path):
        manifest = tmp_path / "manifest.yaml"
        manifest.write_text(
            "prs:\n"
            "  - repo_url: https://github.com/encode/httpx\n"
            "    pr_number: 123\n"
            "    notes: retry logic reviewed by two maintainers\n"
            "  - repo_url: https://github.com/pallets/click\n"
            "    pr_number: 7\n"
        )
        entries = load_manifest(manifest)
        assert len(entries) == 2
        assert entries[0].repo_url == "https://github.com/encode/httpx"
        assert entries[0].pr_number == 123
        assert entries[0].notes == "retry logic reviewed by two maintainers"
        assert entries[1].notes == ""

    def test_empty_manifest_returns_no_entries(self, tmp_path):
        manifest = tmp_path / "manifest.yaml"
        manifest.write_text("prs: []\n")
        assert load_manifest(manifest) == []


class TestFetchGoldenPR:
    def make_service(self, comments, patch="@@ -1 +1 @@\n-a\n+b"):
        service = MagicMock()
        service.get_pull_request_metadata.return_value = {
            "author": {"login": "pr-author"},
            "head": {"sha": "deadbeef"},
        }
        service.get_existing_review_comments.return_value = comments
        service.get_pull_request_files.return_value = {
            "files": [{"filename": "app/example.py", "patch": patch}]
        }
        return service

    def test_filters_bots_and_pr_author_replies(self):
        comments = [
            make_comment(),
            make_comment(author="codecov[bot]"),
            make_comment(
                author="pr-author",
                body="Good catch, fixed in the latest commit, thanks!",
            ),
        ]
        service = self.make_service(comments)
        golden = fetch_golden_pr(
            service, "https://github.com/encode/httpx", 123
        )
        assert len(golden.human_comments) == 1
        assert golden.human_comments[0].author == "reviewer"
        assert golden.head_sha == "deadbeef"

    def test_comments_are_sorted_for_stable_fixtures(self):
        comments = [
            make_comment(path="b.py", line=5),
            make_comment(path="a.py", line=9),
            make_comment(path="a.py", line=2),
        ]
        service = self.make_service(comments)
        golden = fetch_golden_pr(
            service, "https://github.com/encode/httpx", 123
        )
        keys = [(c.path, c.line) for c in golden.human_comments]
        assert keys == [("a.py", 2), ("a.py", 9), ("b.py", 5)]

    def test_patch_excerpts_are_capped(self):
        service = self.make_service([make_comment()], patch="x" * 10_000)
        golden = fetch_golden_pr(
            service, "https://github.com/encode/httpx", 123
        )
        assert len(golden.patches["app/example.py"]) == 4000


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
