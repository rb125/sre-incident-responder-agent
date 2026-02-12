"""Unit tests for the Context Collector agent's scripts.

Tests cover fetch_commits.py (GitLab API interaction) and parse_logs.py
(log parsing and error extraction).  All external API calls are mocked
using responses or unittest.mock.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
import responses

# Use sys.path manipulation so imports work regardless of how pytest is invoked.
import sys
import os

_SCRIPTS_DIR = os.path.join(
    os.path.dirname(__file__), os.pardir, "scripts"
)
sys.path.insert(0, os.path.abspath(_SCRIPTS_DIR))

from fetch_commits import fetch_commits, _fetch_commit_diff
from parse_logs import parse_log_text, ErrorEntry


# ---------------------------------------------------------------------------
# Constants used across tests
# ---------------------------------------------------------------------------

API_URL = "https://gitlab.example.com/api/v4"
PROJECT_ID = "42"
TOKEN = "test-token"
BRANCH = "main"
SINCE = "2025-01-15T00:00:00Z"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def sample_commits_response() -> list[dict]:
    """A mock GitLab commits API response."""
    return [
        {
            "id": "abc123def456789000000000000000000000dead",
            "short_id": "abc123de",
            "title": "Fix payment timeout handling",
            "message": "Fix payment timeout handling\n\nIncreased timeout from 5s to 30s.",
            "author_name": "Alice Engineer",
            "author_email": "alice@example.com",
            "created_at": "2025-01-15T10:15:00Z",
            "stats": {"additions": 12, "deletions": 3, "total": 15},
            "web_url": "https://gitlab.example.com/project/-/commit/abc123de",
        },
        {
            "id": "def456abc789012000000000000000000000beef",
            "short_id": "def456ab",
            "title": "Update database connection pool",
            "message": "Update database connection pool\n\nReduced pool size from 20 to 5.",
            "author_name": "Bob Developer",
            "author_email": "bob@example.com",
            "created_at": "2025-01-15T09:00:00Z",
            "stats": {"additions": 5, "deletions": 2, "total": 7},
            "web_url": "https://gitlab.example.com/project/-/commit/def456ab",
        },
    ]


@pytest.fixture
def sample_diff_response() -> list[dict]:
    """A mock GitLab commit diff API response."""
    return [
        {
            "old_path": "services/payment/handler.py",
            "new_path": "services/payment/handler.py",
            "new_file": False,
            "renamed_file": False,
            "deleted_file": False,
            "diff": "@@ -42,7 +42,7 @@ def process_payment(request):\n-    timeout = 5\n+    timeout = 30\n",
        }
    ]


# ---------------------------------------------------------------------------
# Tests for fetch_commits
# ---------------------------------------------------------------------------


class TestFetchCommitsReturnsCorrectStructure:
    """Verify that fetch_commits returns enriched commit dicts."""

    @responses.activate
    def test_returns_list_of_enriched_commits(
        self, sample_commits_response, sample_diff_response
    ):
        # Mock the commits list endpoint
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/repository/commits",
            json=sample_commits_response,
            status=200,
        )
        # Mock diff endpoints for each commit
        for commit in sample_commits_response:
            sha = commit["id"]
            responses.add(
                responses.GET,
                f"{API_URL}/projects/{PROJECT_ID}/repository/commits/{sha}/diff",
                json=sample_diff_response,
                status=200,
            )

        result = fetch_commits(
            API_URL, PROJECT_ID, TOKEN, since=SINCE, count=10, branch=BRANCH
        )

        assert isinstance(result, list)
        assert len(result) == 2

    @responses.activate
    def test_commit_has_required_keys(
        self, sample_commits_response, sample_diff_response
    ):
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/repository/commits",
            json=sample_commits_response,
            status=200,
        )
        for commit in sample_commits_response:
            sha = commit["id"]
            responses.add(
                responses.GET,
                f"{API_URL}/projects/{PROJECT_ID}/repository/commits/{sha}/diff",
                json=sample_diff_response,
                status=200,
            )

        result = fetch_commits(
            API_URL, PROJECT_ID, TOKEN, since=SINCE, count=10, branch=BRANCH
        )

        expected_keys = {
            "sha", "short_id", "title", "message", "author_name",
            "author_email", "created_at", "stats", "web_url", "diff",
        }
        for commit in result:
            assert expected_keys.issubset(commit.keys())

    @responses.activate
    def test_diff_is_attached_to_each_commit(
        self, sample_commits_response, sample_diff_response
    ):
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/repository/commits",
            json=sample_commits_response,
            status=200,
        )
        for commit in sample_commits_response:
            sha = commit["id"]
            responses.add(
                responses.GET,
                f"{API_URL}/projects/{PROJECT_ID}/repository/commits/{sha}/diff",
                json=sample_diff_response,
                status=200,
            )

        result = fetch_commits(
            API_URL, PROJECT_ID, TOKEN, since=SINCE, count=10, branch=BRANCH
        )

        for commit in result:
            assert isinstance(commit["diff"], list)
            assert len(commit["diff"]) > 0

    @responses.activate
    def test_count_parameter_limits_results(
        self, sample_commits_response, sample_diff_response
    ):
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/repository/commits",
            json=sample_commits_response,
            status=200,
        )
        # Only mock diff for the first commit since count=1
        sha = sample_commits_response[0]["id"]
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/repository/commits/{sha}/diff",
            json=sample_diff_response,
            status=200,
        )

        result = fetch_commits(
            API_URL, PROJECT_ID, TOKEN, since=SINCE, count=1, branch=BRANCH
        )

        assert len(result) == 1


class TestFetchCommitsHandlesAPIErrors:
    """Verify graceful error handling for API failures."""

    @responses.activate
    def test_raises_on_commits_api_error(self):
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/repository/commits",
            json={"error": "Unauthorized"},
            status=401,
        )

        with pytest.raises(Exception):
            fetch_commits(
                API_URL, PROJECT_ID, TOKEN, since=SINCE, count=10, branch=BRANCH
            )

    @responses.activate
    def test_raises_on_server_error(self):
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/repository/commits",
            json={"error": "Internal Server Error"},
            status=500,
        )

        with pytest.raises(Exception):
            fetch_commits(
                API_URL, PROJECT_ID, TOKEN, since=SINCE, count=10, branch=BRANCH
            )

    @responses.activate
    def test_diff_failure_returns_empty_diff(self, sample_commits_response):
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/repository/commits",
            json=sample_commits_response[:1],
            status=200,
        )
        sha = sample_commits_response[0]["id"]
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/repository/commits/{sha}/diff",
            json={"error": "Not found"},
            status=404,
        )

        result = fetch_commits(
            API_URL, PROJECT_ID, TOKEN, since=SINCE, count=1, branch=BRANCH
        )

        # Diff fetch failure is handled gracefully with empty list
        assert result[0]["diff"] == []


# ---------------------------------------------------------------------------
# Tests for parse_logs
# ---------------------------------------------------------------------------


class TestParseLogsExtractsErrorEntries:
    """Verify that parse_log_text extracts error entries correctly."""

    def test_extracts_python_exception(self):
        log_text = (
            "2025-01-15T10:30:00Z ERROR app.payment: Processing failed\n"
            "ConnectionError: Connection refused to database host db-primary:5432\n"
            "  File \"/app/services/payment/handler.py\", line 42, in process\n"
            "  File \"/app/lib/db_pool.py\", line 18, in get_connection\n"
        )
        errors = parse_log_text(log_text)
        assert len(errors) >= 1
        # Should detect ConnectionError as an exception
        exception_errors = [
            e for e in errors if e["error_type"] == "exception"
        ]
        assert len(exception_errors) >= 1
        assert "ConnectionError" in exception_errors[0]["message"]

    def test_extracts_java_exception(self):
        log_text = (
            "2025-01-15T10:30:00Z ERROR com.example.PaymentService - Payment failed\n"
            "java.lang.NullPointerException: Cannot invoke method on null reference\n"
            "  at com.example.PaymentService.process(PaymentService.java:42)\n"
            "  at com.example.Handler.handle(Handler.java:18)\n"
        )
        errors = parse_log_text(log_text)
        exception_errors = [
            e for e in errors if e["error_type"] == "exception"
        ]
        assert len(exception_errors) >= 1
        assert "NullPointerException" in exception_errors[0]["message"]

    def test_extracts_timeout_error(self):
        log_text = (
            "2025-01-15T10:30:00Z WARN app.gateway: upstream request timed out after 30s\n"
        )
        errors = parse_log_text(log_text)
        timeout_errors = [e for e in errors if e["error_type"] == "timeout"]
        assert len(timeout_errors) >= 1

    def test_extracts_http_500_error(self):
        log_text = (
            "2025-01-15T10:30:00Z ERROR nginx: HTTP/1.1 500 Internal Server Error\n"
        )
        errors = parse_log_text(log_text)
        http_errors = [e for e in errors if e["error_type"] == "http_error"]
        assert len(http_errors) >= 1
        assert "500" in http_errors[0]["message"]

    def test_extracts_timestamp(self):
        log_text = "2025-01-15T10:30:00Z ERROR app: ConnectionError: db unreachable\n"
        errors = parse_log_text(log_text)
        assert len(errors) >= 1
        assert errors[0]["timestamp"].startswith("2025-01-15")

    def test_extracts_stack_trace(self):
        log_text = (
            "ValueError: invalid literal for int()\n"
            "  File \"/app/handler.py\", line 10, in parse\n"
            "  File \"/app/utils.py\", line 5, in convert\n"
        )
        errors = parse_log_text(log_text)
        assert len(errors) >= 1
        # Check that stack trace lines were captured
        exception_errors = [
            e for e in errors if e["error_type"] == "exception"
        ]
        assert len(exception_errors) >= 1
        assert len(exception_errors[0]["stack_trace"]) >= 1


class TestParseLogsHandlesVariousFormats:
    """Test parsing of different log formats."""

    def test_handles_go_panic(self):
        log_text = (
            "panic: runtime error: index out of range [5] with length 3\n"
            "goroutine 1 [running]:\n"
        )
        errors = parse_log_text(log_text)
        assert len(errors) >= 1
        assert any("panic" in e["pattern_name"] or "panic" in e["message"].lower() for e in errors)

    def test_handles_connection_refused(self):
        log_text = "2025-01-15T10:30:00Z ERROR: connection refused to redis:6379\n"
        errors = parse_log_text(log_text)
        conn_errors = [
            e for e in errors if e["error_type"] == "connection_error"
        ]
        assert len(conn_errors) >= 1

    def test_handles_oom_kill(self):
        log_text = "2025-01-15T10:30:00Z FATAL: OOMKilled container payment-api\n"
        errors = parse_log_text(log_text)
        resource_errors = [
            e for e in errors if e["error_type"] == "resource_exhaustion"
        ]
        assert len(resource_errors) >= 1

    def test_handles_deadline_exceeded(self):
        log_text = "2025-01-15T10:30:00Z ERROR: context deadline exceeded\n"
        errors = parse_log_text(log_text)
        timeout_errors = [e for e in errors if e["error_type"] == "timeout"]
        assert len(timeout_errors) >= 1

    def test_handles_http_status_code_format(self):
        log_text = "2025-01-15T10:30:00Z ERROR: request failed status_code=503\n"
        errors = parse_log_text(log_text)
        http_errors = [e for e in errors if e["error_type"] == "http_error"]
        assert len(http_errors) >= 1

    def test_empty_log_returns_no_errors(self):
        errors = parse_log_text("")
        assert errors == []

    def test_clean_log_returns_no_errors(self):
        log_text = (
            "2025-01-15T10:30:00Z INFO app: Server started on port 8080\n"
            "2025-01-15T10:30:01Z INFO app: Health check passed\n"
            "2025-01-15T10:30:02Z DEBUG app: Processing request /api/v1/users\n"
        )
        errors = parse_log_text(log_text)
        assert errors == []


class TestParseLogsDeduplication:
    """Verify that duplicate errors are deduplicated."""

    def test_same_error_repeated_is_deduplicated(self):
        log_text = (
            "2025-01-15T10:30:00Z ERROR: ConnectionError: Connection refused to db:5432\n"
            "2025-01-15T10:30:01Z ERROR: ConnectionError: Connection refused to db:5432\n"
            "2025-01-15T10:30:02Z ERROR: ConnectionError: Connection refused to db:5432\n"
        )
        errors = parse_log_text(log_text)
        # Same error type + message should be deduplicated
        connection_errors = [
            e for e in errors if "ConnectionError" in e["message"]
        ]
        assert len(connection_errors) == 1

    def test_different_errors_are_not_deduplicated(self):
        log_text = (
            "ConnectionError: Connection refused to db:5432\n"
            "TimeoutError: Request timed out after 30s\n"
        )
        errors = parse_log_text(log_text)
        assert len(errors) >= 2

    def test_mixed_log_with_repeated_errors(self):
        log_text = (
            "2025-01-15T10:30:00Z INFO: Starting request\n"
            "2025-01-15T10:30:01Z ERROR: ConnectionError: db unreachable\n"
            "2025-01-15T10:30:02Z INFO: Retrying request\n"
            "2025-01-15T10:30:03Z ERROR: ConnectionError: db unreachable\n"
            "2025-01-15T10:30:04Z INFO: Giving up after 2 retries\n"
        )
        errors = parse_log_text(log_text)
        # Only 1 unique error entry expected after dedup
        assert len(errors) == 1
