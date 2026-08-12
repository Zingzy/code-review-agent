"""Layer-2 deterministic guard: nothing duplicate ever reaches posting."""

from unittest.mock import patch

from app.services.comment_filter import filter_postable


def issue(
    path="a.py",
    line=10,
    description="unchecked None dereference",
    should_report=True,
    skip_reason=None,
    is_question=False,
):
    return {
        "type": "bug",
        "severity": "high",
        "line": line,
        "description": description,
        "suggestion": "fix it",
        "confidence": 0.9,
        "is_question": is_question,
        "verified": True,
        "should_report": should_report,
        "skip_reason": skip_reason,
        "file_path": path,
    }


def comment(path="a.py", line=10, body="already covered", author="someone"):
    return {"path": path, "line": line, "body": body, "author": author}


class TestModelSkipRule:
    def test_should_report_false_is_dropped(self):
        postable, skipped = filter_postable(
            [issue(should_report=False, skip_reason="duplicate")], []
        )
        assert postable == []
        assert skipped[0]["skip_reason"] == "duplicate"

    def test_model_skip_without_reason_still_carries_a_reason(self):
        postable, skipped = filter_postable([issue(should_report=False)], [])
        assert postable == []
        assert skipped[0]["skip_reason"]


class TestExistingCommentProximity:
    def test_same_path_same_line_is_dropped(self):
        postable, skipped = filter_postable([issue(line=10)], [comment(line=10)])
        assert postable == []
        assert skipped[0]["skip_reason"] == "duplicate"

    def test_within_three_lines_is_dropped(self):
        postable, _ = filter_postable([issue(line=13)], [comment(line=10)])
        assert postable == []

    def test_four_lines_away_is_kept(self):
        postable, skipped = filter_postable([issue(line=14)], [comment(line=10)])
        assert len(postable) == 1
        assert skipped == []

    def test_other_path_is_kept(self):
        postable, _ = filter_postable(
            [issue(path="b.py", line=10)], [comment(path="a.py", line=10)]
        )
        assert len(postable) == 1

    def test_pr_level_comments_without_a_path_never_match(self):
        postable, _ = filter_postable(
            [issue(line=10)], [comment(path=None, line=None)]
        )
        assert len(postable) == 1


class TestIntraRunNearDuplicates:
    def test_similar_description_nearby_is_dropped(self):
        postable, skipped = filter_postable(
            [
                issue(line=10, description="unchecked None dereference of user"),
                issue(line=11, description="unchecked None dereference of users"),
            ],
            [],
        )
        assert len(postable) == 1
        assert skipped[0]["skip_reason"] == "intra_run_duplicate"

    def test_dissimilar_description_nearby_is_kept(self):
        postable, _ = filter_postable(
            [
                issue(line=10, description="unchecked None dereference of user"),
                issue(line=11, description="SQL built by string concatenation"),
            ],
            [],
        )
        assert len(postable) == 2

    def test_similar_description_far_apart_is_kept(self):
        postable, _ = filter_postable(
            [
                issue(line=10, description="unchecked None dereference of user"),
                issue(line=13, description="unchecked None dereference of users"),
            ],
            [],
        )
        assert len(postable) == 2

    def test_similar_description_other_file_is_kept(self):
        postable, _ = filter_postable(
            [
                issue(path="a.py", line=10),
                issue(path="b.py", line=10),
            ],
            [],
        )
        assert len(postable) == 2


class TestQuestionRule:
    def test_questions_are_dropped_from_inline_posting(self):
        postable, skipped = filter_postable([issue(is_question=True)], [])
        assert postable == []
        assert skipped[0]["skip_reason"] == "question"


class TestLoggingAndShape:
    def test_every_drop_is_logged_with_path_line_and_reason(self):
        with patch("app.services.comment_filter.logger") as mock_logger:
            filter_postable(
                [issue(path="a.py", line=13)], [comment(path="a.py", line=10)]
            )
        assert mock_logger.info.called
        message = mock_logger.info.call_args.args[0]
        assert "a.py" in message
        assert "13" in message
        assert "duplicate" in message

    def test_clean_issues_pass_through_unchanged(self):
        clean = issue()
        postable, skipped = filter_postable([clean], [])
        assert postable == [clean]
        assert skipped == []

    def test_pure_function_does_not_mutate_inputs(self):
        issues = [issue(should_report=False)]
        original = dict(issues[0])
        filter_postable(issues, [])
        assert issues[0] == original


class TestIdempotence:
    def test_second_run_posts_nothing_once_first_batch_is_on_the_pr(self):
        issues = [
            issue(path="a.py", line=10, description="unchecked None dereference"),
            issue(path="b.py", line=5, description="SQL built by concatenation"),
            issue(is_question=True, path="__pr__", line=0),
        ]
        first_postable, _ = filter_postable(issues, [])
        assert len(first_postable) == 2

        now_existing = [
            {
                "path": item["file_path"],
                "line": item["line"],
                "body": item["description"],
                "author": "reviewer",
            }
            for item in first_postable
        ]
        second_postable, second_skipped = filter_postable(issues, now_existing)

        assert second_postable == []
        assert all(entry["skip_reason"] for entry in second_skipped)
