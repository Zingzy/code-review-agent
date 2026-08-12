"""Tests for the eval runner that drives the reviewer through the API.

All HTTP traffic goes through ``httpx.MockTransport`` — no live API.
"""

import json

import httpx
import pytest

from evals.models import EvalResult, GoldenPR
from evals.run import EvalRunError, run_many, run_pr

API_BASE = "http://testserver"
TASK_ID = "11111111-2222-3333-4444-555555555555"


def golden(pr_number: int = 123) -> GoldenPR:
    return GoldenPR(
        repo_url="https://github.com/encode/httpx",
        pr_number=pr_number,
        head_sha="deadbeef",
    )


def results_payload() -> dict:
    return {
        "task_id": TASK_ID,
        "status": "completed",
        "progress": 100.0,
        "files": [
            {
                "name": "client.py",
                "path": "httpx/client.py",
                "language": "python",
                "size": 1000,
                "issues": [
                    {
                        "type": "bug",
                        "severity": "high",
                        "line": 42,
                        "description": "Retry loop never terminates.",
                        "suggestion": "Bound the retries.",
                        "confidence": 0.9,
                    },
                    {
                        "type": "maintainability",
                        "severity": "low",
                        "line": 7,
                        "description": "Could this be a plain function?",
                        "suggestion": "Consider a function.",
                        "confidence": 0.8,
                        "is_question": True,
                    },
                ],
            }
        ],
        "summary": None,
        "created_at": "2026-08-12T00:00:00",
    }


class RecordingApi:
    """A scripted fake of the analyze/status/results API."""

    def __init__(self, statuses, results=None, error_message=None):
        self.statuses = list(statuses)
        self.results = results if results is not None else results_payload()
        self.error_message = error_message
        self.submissions = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/analyze-pr":
            self.submissions.append(json.loads(request.content))
            return httpx.Response(
                202,
                json={
                    "task_id": TASK_ID,
                    "status": "pending",
                    "message": "queued",
                },
            )
        if request.url.path == f"/api/v1/status/{TASK_ID}":
            status = (
                self.statuses.pop(0) if len(self.statuses) > 1
                else self.statuses[0]
            )
            return httpx.Response(
                200,
                json={
                    "task_id": TASK_ID,
                    "status": status,
                    "progress": 50.0,
                    "created_at": "2026-08-12T00:00:00",
                    "error_message": self.error_message,
                    "retry_count": 0,
                },
            )
        if request.url.path == f"/api/v1/results/{TASK_ID}":
            return httpx.Response(200, json=self.results)
        return httpx.Response(404, json={"detail": "not found"})

    def client(self) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(self.handler), base_url=API_BASE
        )


class TestRunPR:
    def test_happy_path_flattens_findings(self):
        api = RecordingApi(statuses=["processing", "completed"])
        with api.client() as client:
            findings = run_pr(
                API_BASE, golden(), poll_interval_s=0, client=client
            )

        assert len(findings) == 2
        defect = findings[0]
        assert defect.path == "httpx/client.py"
        assert defect.line == 42
        assert defect.severity == "high"
        assert defect.description == "Retry loop never terminates."
        assert defect.is_question is False
        assert findings[1].is_question is True

    def test_never_submits_post_comments(self):
        api = RecordingApi(statuses=["completed"])
        with api.client() as client:
            run_pr(API_BASE, golden(), poll_interval_s=0, client=client)

        submission = api.submissions[0]
        assert submission["repo_url"] == "https://github.com/encode/httpx"
        assert submission["pr_number"] == 123
        assert "post_comments" not in submission

    def test_failed_task_raises(self):
        api = RecordingApi(
            statuses=["failed"], error_message="workspace clone failed"
        )
        with api.client() as client:
            with pytest.raises(EvalRunError, match="workspace clone failed"):
                run_pr(API_BASE, golden(), poll_interval_s=0, client=client)

    def test_timeout_raises(self):
        api = RecordingApi(statuses=["processing"])
        with api.client() as client:
            with pytest.raises(EvalRunError, match="[Tt]imed out"):
                run_pr(
                    API_BASE,
                    golden(),
                    timeout_s=0,
                    poll_interval_s=0,
                    client=client,
                )


class TestRunMany:
    def test_failures_are_recorded_never_skipped(self):
        api = RecordingApi(statuses=["failed"], error_message="boom")

        def handler(request: httpx.Request) -> httpx.Response:
            # PR 1 fails at status polling; PR 2 completes.
            if request.url.path == "/api/v1/analyze-pr":
                body = json.loads(request.content)
                api.error_message = (
                    "boom" if body["pr_number"] == 1 else None
                )
                api.statuses = (
                    ["failed"] if body["pr_number"] == 1 else ["completed"]
                )
            return api.handler(request)

        client = httpx.Client(
            transport=httpx.MockTransport(handler), base_url=API_BASE
        )
        with client:
            results = run_many(
                API_BASE,
                [golden(1), golden(2)],
                poll_interval_s=0,
                client=client,
            )

        assert [r.succeeded for r in results] == [False, True]
        failed, succeeded = results
        assert isinstance(failed, EvalResult)
        assert "boom" in failed.error
        assert failed.findings == []
        assert len(succeeded.findings) == 2
        assert succeeded.duration_s >= 0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
