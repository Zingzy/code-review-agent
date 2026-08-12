"""Write side: posting verified findings back to the PR as a review."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.models.schemas import AnalysisRequest
from app.services.comment_filter import (
    build_inline_comments,
    build_summary_body,
    patch_changed_lines,
)
from app.services.github import GitHubService
from app.tasks.analyze_tasks import maybe_post_review
from app.utils.exceptions import GitHubAPIException


PATCH = (
    "@@ -1,4 +1,6 @@\n"
    " import os\n"
    "-old = 1\n"
    "+new = 1\n"
    "+extra = 2\n"
    " \n"
    " print(os)\n"
    "@@ -20,3 +22,4 @@\n"
    " def f():\n"
    "+    return None\n"
    " # end\n"
)


def finding(path="a.py", line=2, description="bug here", suggestion="fix it"):
    return {
        "type": "bug",
        "severity": "high",
        "line": line,
        "description": description,
        "suggestion": suggestion,
        "confidence": 0.9,
        "is_question": False,
        "verified": True,
        "should_report": True,
        "skip_reason": None,
        "file_path": path,
    }


class TestPatchChangedLines:
    def test_added_lines_are_changed_on_the_right_side(self):
        assert patch_changed_lines(PATCH) == {2, 3, 23}

    def test_context_lines_are_not_changed(self):
        assert 1 not in patch_changed_lines(PATCH)
        assert 4 not in patch_changed_lines(PATCH)

    def test_deletions_do_not_advance_the_right_side(self):
        # "-old = 1" removed; "+new = 1" lands on line 2, not 3
        assert 2 in patch_changed_lines(PATCH)

    def test_hunk_header_without_count_is_parsed(self):
        patch = "@@ -1 +1 @@\n-old\n+new\n"
        assert patch_changed_lines(patch) == {1}

    def test_new_file_hunk_is_parsed(self):
        patch = "@@ -0,0 +1,3 @@\n+a\n+b\n+c\n"
        assert patch_changed_lines(patch) == {1, 2, 3}

    def test_no_newline_marker_is_ignored(self):
        patch = "@@ -1,2 +1,2 @@\n one\n+two\n\\ No newline at end of file\n"
        assert patch_changed_lines(patch) == {2}

    def test_empty_or_missing_patch_has_no_valid_lines(self):
        assert patch_changed_lines(None) == set()
        assert patch_changed_lines("") == set()


class TestBuildInlineComments:
    def test_patch_valid_line_becomes_an_inline_comment(self):
        inline, overflow = build_inline_comments(
            [finding(line=2)], {"a.py": PATCH}
        )
        assert overflow == []
        assert inline[0]["path"] == "a.py"
        assert inline[0]["line"] == 2
        assert "bug here" in inline[0]["body"]
        assert "fix it" in inline[0]["body"]

    def test_line_outside_changed_ranges_folds_into_overflow(self):
        inline, overflow = build_inline_comments(
            [finding(line=99)], {"a.py": PATCH}
        )
        assert inline == []
        assert overflow[0]["line"] == 99

    def test_file_without_patch_folds_into_overflow(self):
        inline, overflow = build_inline_comments(
            [finding(path="b.py", line=2)], {"a.py": PATCH}
        )
        assert inline == []
        assert len(overflow) == 1

    def test_inline_bodies_carry_no_assistant_branding(self):
        inline, _ = build_inline_comments([finding(line=2)], {"a.py": PATCH})
        for banned in ("AI", "Claude", "GPT", "Copilot", "assistant"):
            assert banned not in inline[0]["body"]


class TestBuildSummaryBody:
    SUMMARY = {
        "total_issues": 3,
        "severity_breakdown": {"critical": 0, "high": 2, "medium": 1, "low": 0},
        "overall_summary": "Two real defects around error handling.",
        "questions_to_author": [
            {"description": "Why a class instead of a function?"}
        ],
        "code_quality_score": 88.0,
    }

    def test_summary_contains_assessment_counts_and_questions(self):
        body = build_summary_body(self.SUMMARY, [finding(line=99)], 2)
        assert "Two real defects around error handling." in body
        assert "3" in body
        assert "Why a class instead of a function?" in body

    def test_overflow_findings_appear_as_bullets_with_location(self):
        body = build_summary_body(self.SUMMARY, [finding(line=99)], 0)
        assert "a.py" in body
        assert "99" in body
        assert "bug here" in body

    def test_sections_absent_when_empty(self):
        body = build_summary_body(
            {"total_issues": 0, "overall_summary": "Clean."}, [], 0
        )
        assert "Questions" not in body
        assert "outside" not in body

    def test_summary_carries_no_assistant_branding(self):
        body = build_summary_body(self.SUMMARY, [finding(line=99)], 2)
        for banned in ("AI", "Claude", "GPT", "Copilot", "assistant"):
            assert banned not in body


class TestPostReview:
    def test_single_review_with_inline_comments_on_the_right_side(self):
        service = GitHubService("test_token")
        mock_pr = Mock()

        with patch.object(service, "get_pull_request", return_value=mock_pr):
            service.post_review(
                "https://github.com/testorg/testrepo",
                42,
                "summary text",
                [{"path": "a.py", "line": 2, "body": "bug here"}],
            )

        mock_pr.create_review.assert_called_once()
        kwargs = mock_pr.create_review.call_args.kwargs
        assert kwargs["event"] == "COMMENT"
        assert kwargs["body"] == "summary text"
        assert kwargs["comments"] == [
            {"path": "a.py", "line": 2, "side": "RIGHT", "body": "bug here"}
        ]

    def test_unexpected_error_wraps_as_github_api_exception(self):
        service = GitHubService("test_token")
        mock_pr = Mock()
        mock_pr.create_review.side_effect = RuntimeError("boom")

        with patch.object(service, "get_pull_request", return_value=mock_pr):
            with pytest.raises(GitHubAPIException):
                service.post_review(
                    "https://github.com/testorg/testrepo", 42, "s", []
                )


def make_results():
    return {
        "files": {
            "a.py": {
                "language": "python",
                "size": 10,
                "issues": [finding(line=2)],
            }
        },
        "summary": {
            "total_issues": 1,
            "severity_breakdown": {"high": 1},
            "overall_summary": "One defect.",
            "questions_to_author": [],
        },
    }


def files_for_analysis():
    return [{"filename": "a.py", "patch": PATCH, "content": "x"}]


def _settings(post_comments):
    return SimpleNamespace(github=SimpleNamespace(post_comments=post_comments))


class TestMaybePostReview:
    def test_posts_when_config_and_request_both_allow(self, monkeypatch):
        monkeypatch.setattr(
            "app.tasks.analyze_tasks.get_settings", lambda: _settings(True)
        )
        service = Mock()

        maybe_post_review(
            service,
            "https://github.com/o/r",
            1,
            make_results(),
            files_for_analysis(),
            [],
            post_comments=True,
        )

        service.post_review.assert_called_once()
        args = service.post_review.call_args.args
        assert args[3][0]["path"] == "a.py"

    def test_config_off_blocks_posting(self, monkeypatch):
        monkeypatch.setattr(
            "app.tasks.analyze_tasks.get_settings", lambda: _settings(False)
        )
        service = Mock()

        maybe_post_review(
            service,
            "https://github.com/o/r",
            1,
            make_results(),
            files_for_analysis(),
            [],
            post_comments=True,
        )

        service.post_review.assert_not_called()

    def test_request_flag_off_blocks_posting(self, monkeypatch):
        monkeypatch.setattr(
            "app.tasks.analyze_tasks.get_settings", lambda: _settings(True)
        )
        service = Mock()

        maybe_post_review(
            service,
            "https://github.com/o/r",
            1,
            make_results(),
            files_for_analysis(),
            [],
            post_comments=False,
        )

        service.post_review.assert_not_called()

    def test_nothing_new_to_post_skips_the_review(self, monkeypatch):
        monkeypatch.setattr(
            "app.tasks.analyze_tasks.get_settings", lambda: _settings(True)
        )
        service = Mock()
        results = make_results()
        # The only finding is already covered by an existing comment.
        existing = [
            {"path": "a.py", "line": 2, "body": "bug here", "author": "x"}
        ]

        maybe_post_review(
            service,
            "https://github.com/o/r",
            1,
            results,
            files_for_analysis(),
            existing,
            post_comments=True,
        )

        service.post_review.assert_not_called()

    def test_posting_failure_never_raises(self, monkeypatch):
        monkeypatch.setattr(
            "app.tasks.analyze_tasks.get_settings", lambda: _settings(True)
        )
        service = Mock()
        service.post_review.side_effect = RuntimeError("github down")

        maybe_post_review(
            service,
            "https://github.com/o/r",
            1,
            make_results(),
            files_for_analysis(),
            [],
            post_comments=True,
        )  # must not raise


class TestAnalysisRequestFlag:
    def test_post_comments_defaults_off(self):
        request = AnalysisRequest(
            repo_url="https://github.com/owner/repo", pr_number=1
        )
        assert request.post_comments is False

    def test_post_comments_accepts_true(self):
        request = AnalysisRequest(
            repo_url="https://github.com/owner/repo",
            pr_number=1,
            post_comments=True,
        )
        assert request.post_comments is True
