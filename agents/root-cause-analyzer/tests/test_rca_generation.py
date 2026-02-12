"""Unit tests for the Root Cause Analyzer agent's scoring scripts.

Tests cover commit_risk_scorer.py (temporal proximity, code-error correlation,
risky pattern detection, and overall scoring) and error_correlator.py (file
matching in stack traces, error type correlation, and the overall correlation
pipeline).
"""

from __future__ import annotations

import pytest

# Use sys.path manipulation so imports work regardless of how pytest is invoked.
import sys
import os

_SCRIPTS_DIR = os.path.join(
    os.path.dirname(__file__), os.pardir, "scripts"
)
sys.path.insert(0, os.path.abspath(_SCRIPTS_DIR))

from commit_risk_scorer import (
    score_temporal_proximity,
    score_code_error_correlation,
    score_risk_patterns,
    score_risky_files,
    score_commit,
    score_all_commits,
    MAX_TEMPORAL_SCORE,
    MAX_CORRELATION_SCORE,
    MAX_RISK_PATTERN_SCORE,
    MAX_RISKY_FILE_SCORE,
)
from error_correlator import (
    extract_file_references,
    detect_error_types,
    correlate_commit_with_error,
    correlate_all,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def suspect_commit() -> dict:
    """A commit that touches risky files and contains risky patterns."""
    return {
        "sha": "abc123def456789000000000000000000000dead",
        "short_id": "abc123de",
        "title": "Fix database connection pool settings",
        "message": "Fix database connection pool settings\n\nReduced pool size.",
        "author_name": "Alice Engineer",
        "author_email": "alice@example.com",
        "created_at": "2025-01-15T10:15:00Z",
        "stats": {"additions": 12, "deletions": 3, "total": 15},
        "web_url": "https://gitlab.example.com/project/-/commit/abc123de",
        "diff": [
            {
                "old_path": "models/database/pool.py",
                "new_path": "models/database/pool.py",
                "new_file": False,
                "renamed_file": False,
                "deleted_file": False,
                "diff": (
                    "@@ -10,7 +10,7 @@ class DatabasePool:\n"
                    "-    connection_pool = ConnectionPool(max_size=20)\n"
                    "+    connection_pool = ConnectionPool(max_size=5)\n"
                    "     transaction.commit()\n"
                ),
            },
            {
                "old_path": "config/settings.py",
                "new_path": "config/settings.py",
                "new_file": False,
                "renamed_file": False,
                "deleted_file": False,
                "diff": (
                    "@@ -42,7 +42,7 @@\n"
                    "-DB_POOL_SIZE = 20\n"
                    "+DB_POOL_SIZE = 5\n"
                ),
            },
        ],
    }


@pytest.fixture
def benign_commit() -> dict:
    """A commit that touches only low-risk files."""
    return {
        "sha": "bbb222ccc333444000000000000000000000cafe",
        "short_id": "bbb222cc",
        "title": "Update README formatting",
        "message": "Update README formatting\n\nFixed typos.",
        "author_name": "Charlie Writer",
        "author_email": "charlie@example.com",
        "created_at": "2025-01-14T08:00:00Z",
        "stats": {"additions": 2, "deletions": 1, "total": 3},
        "web_url": "https://gitlab.example.com/project/-/commit/bbb222cc",
        "diff": [
            {
                "old_path": "docs/README.md",
                "new_path": "docs/README.md",
                "new_file": False,
                "renamed_file": False,
                "deleted_file": False,
                "diff": "@@ -1,3 +1,3 @@\n-# Old Title\n+# New Title\n",
            }
        ],
    }


@pytest.fixture
def error_logs_with_db_file() -> list[dict]:
    """Error logs that reference the database pool file."""
    return [
        {
            "log": (
                "2025-01-15T10:30:00Z ERROR: OperationalError: too many connections\n"
                "Traceback (most recent call last):\n"
                '  File "/app/models/database/pool.py", line 12, in get_connection\n'
                '  File "/app/services/payment/handler.py", line 42, in process\n'
                "OperationalError: could not connect to database\n"
            ),
        },
    ]


@pytest.fixture
def error_logs_without_correlation() -> list[dict]:
    """Error logs that do not reference any commit files."""
    return [
        {
            "log": (
                "2025-01-15T10:30:00Z ERROR: timeout waiting for response from external-api.com\n"
            ),
        },
    ]


INCIDENT_TIME = "2025-01-15T10:30:00Z"


# ---------------------------------------------------------------------------
# Tests for score_temporal_proximity
# ---------------------------------------------------------------------------


class TestTemporalProximityScoring:
    """Test commit_risk_scorer.score_temporal_proximity."""

    def test_commit_within_one_hour_gets_max_score(self):
        # Commit 15 minutes before incident
        commit_time = "2025-01-15T10:15:00Z"
        score = score_temporal_proximity(commit_time, INCIDENT_TIME)
        assert score == MAX_TEMPORAL_SCORE  # 40

    def test_commit_within_three_hours_gets_75_percent(self):
        commit_time = "2025-01-15T08:00:00Z"
        score = score_temporal_proximity(commit_time, INCIDENT_TIME)
        assert score == int(MAX_TEMPORAL_SCORE * 0.75)  # 30

    def test_commit_within_six_hours_gets_50_percent(self):
        commit_time = "2025-01-15T05:00:00Z"
        score = score_temporal_proximity(commit_time, INCIDENT_TIME)
        assert score == int(MAX_TEMPORAL_SCORE * 0.5)  # 20

    def test_commit_within_twelve_hours_gets_25_percent(self):
        commit_time = "2025-01-15T00:00:00Z"
        score = score_temporal_proximity(commit_time, INCIDENT_TIME)
        assert score == int(MAX_TEMPORAL_SCORE * 0.25)  # 10

    def test_commit_within_24_hours_gets_10_percent(self):
        commit_time = "2025-01-14T14:00:00Z"
        score = score_temporal_proximity(commit_time, INCIDENT_TIME)
        assert score == int(MAX_TEMPORAL_SCORE * 0.1)  # 4

    def test_commit_older_than_24_hours_gets_zero(self):
        commit_time = "2025-01-13T10:00:00Z"
        score = score_temporal_proximity(commit_time, INCIDENT_TIME)
        assert score == 0

    def test_score_is_always_non_negative(self):
        score = score_temporal_proximity("2020-01-01T00:00:00Z", INCIDENT_TIME)
        assert score >= 0


# ---------------------------------------------------------------------------
# Tests for score_code_error_correlation
# ---------------------------------------------------------------------------


class TestCodeErrorCorrelationScoring:
    """Test commit_risk_scorer.score_code_error_correlation."""

    def test_direct_file_match_scores_high(
        self, suspect_commit, error_logs_with_db_file
    ):
        score = score_code_error_correlation(suspect_commit, error_logs_with_db_file)
        assert score >= int(MAX_CORRELATION_SCORE * 0.67)  # At least 20

    def test_no_correlation_scores_zero(
        self, suspect_commit, error_logs_without_correlation
    ):
        score = score_code_error_correlation(
            suspect_commit, error_logs_without_correlation
        )
        assert score == 0

    def test_commit_with_no_diff_scores_zero(self, error_logs_with_db_file):
        commit_no_diff = {"diff": []}
        score = score_code_error_correlation(commit_no_diff, error_logs_with_db_file)
        assert score == 0

    def test_empty_error_logs_scores_zero(self, suspect_commit):
        score = score_code_error_correlation(suspect_commit, [])
        assert score == 0

    def test_multiple_file_matches_increase_score(self, error_logs_with_db_file):
        # Commit changing multiple files that appear in logs
        commit = {
            "diff": [
                {"new_path": "models/database/pool.py", "old_path": "models/database/pool.py"},
                {"new_path": "services/payment/handler.py", "old_path": "services/payment/handler.py"},
                {"new_path": "services/payment/utils.py", "old_path": "services/payment/utils.py"},
            ]
        }
        score = score_code_error_correlation(commit, error_logs_with_db_file)
        assert score >= int(MAX_CORRELATION_SCORE * 0.67)


# ---------------------------------------------------------------------------
# Tests for score_risk_patterns
# ---------------------------------------------------------------------------


class TestRiskyPatternScoring:
    """Test commit_risk_scorer.score_risk_patterns."""

    def test_database_pattern_detected(self, suspect_commit):
        score, categories = score_risk_patterns(suspect_commit)
        assert score > 0
        assert any("Database" in c for c in categories)

    def test_no_pattern_in_benign_commit(self, benign_commit):
        score, categories = score_risk_patterns(benign_commit)
        assert score == 0
        assert categories == []

    def test_auth_pattern_detected(self):
        commit = {
            "diff": [
                {
                    "diff": (
                        "+    token = jwt.encode(payload, secret)\n"
                        "+    oauth_client.refresh_token()\n"
                    ),
                }
            ]
        }
        score, categories = score_risk_patterns(commit)
        assert score > 0
        assert any("Authentication" in c or "authorization" in c.lower() for c in categories)

    def test_caching_pattern_detected(self):
        commit = {
            "diff": [
                {
                    "diff": "+    cache_invalidate(key)\n+    redis.flushdb()\n",
                }
            ]
        }
        score, categories = score_risk_patterns(commit)
        assert score > 0
        assert any("Caching" in c for c in categories)

    def test_score_capped_at_max(self):
        # Commit with patterns from multiple categories
        commit = {
            "diff": [
                {
                    "diff": (
                        "+    ALTER TABLE users ADD COLUMN email\n"
                        "+    token = jwt.encode(payload)\n"
                        "+    cache_invalidate(key)\n"
                        "+    endpoint_changed = True\n"
                        "+    breaking_change = True\n"
                    ),
                }
            ]
        }
        score, _ = score_risk_patterns(commit)
        assert score <= MAX_RISK_PATTERN_SCORE


# ---------------------------------------------------------------------------
# Tests for error_correlator -- file matching in stack traces
# ---------------------------------------------------------------------------


class TestErrorCorrelatorFileMatching:
    """Test error_correlator.extract_file_references and correlate functions."""

    def test_extracts_python_file_from_stacktrace(self):
        log_text = '  File "/app/services/payment/handler.py", line 42, in process\n'
        files = extract_file_references(log_text)
        assert any("handler.py" in f for f in files)

    def test_extracts_java_file_from_stacktrace(self):
        log_text = "  at com.example.PaymentService.process(PaymentService.java:42)\n"
        files = extract_file_references(log_text)
        assert any("PaymentService.java" in f for f in files)

    def test_extracts_go_file_from_stacktrace(self):
        log_text = "  /app/handlers/payment.go:42\n"
        files = extract_file_references(log_text)
        assert any("payment.go" in f for f in files)

    def test_file_match_produces_positive_correlation_score(self):
        commit = {
            "sha": "abc123",
            "message": "Fix handler",
            "diff": [
                {
                    "new_path": "services/payment/handler.py",
                    "old_path": "services/payment/handler.py",
                    "diff": "+    timeout = 30\n",
                }
            ],
        }
        error_entry = {
            "log": (
                '  File "/app/services/payment/handler.py", line 42, in process\n'
                "ConnectionError: connection refused\n"
            ),
        }
        result = correlate_commit_with_error(commit, error_entry, 0)
        assert result["score"] > 0
        assert len(result["file_matches"]) > 0

    def test_detect_error_types_finds_timeout(self):
        log_text = "2025-01-15T10:30:00Z ERROR: connection timed out after 30s\n"
        types = detect_error_types(log_text)
        assert "timeout" in types

    def test_detect_error_types_finds_connection_error(self):
        log_text = "2025-01-15T10:30:00Z ERROR: connection refused to db:5432\n"
        types = detect_error_types(log_text)
        assert "connection_error" in types

    def test_detect_error_types_finds_database_error(self):
        log_text = "2025-01-15T10:30:00Z ERROR: OperationalError: deadlock detected\n"
        types = detect_error_types(log_text)
        assert "database_error" in types


class TestErrorCorrelatorNoCorrelation:
    """Test that unrelated commits produce zero or very low correlation."""

    def test_no_file_overlap_gives_low_score(self):
        commit = {
            "sha": "xyz789",
            "message": "Update docs",
            "diff": [
                {
                    "new_path": "docs/README.md",
                    "old_path": "docs/README.md",
                    "diff": "-# Old Title\n+# New Title\n",
                }
            ],
        }
        error_entry = {
            "log": (
                '  File "/app/services/payment/handler.py", line 42, in process\n'
                "TimeoutError: request timed out\n"
            ),
        }
        result = correlate_commit_with_error(commit, error_entry, 0)
        # No file overlap, no error type code match for docs change
        assert result["score"] == 0 or result["file_matches"] == []

    def test_empty_error_log_gives_zero_score(self):
        commit = {
            "sha": "abc123",
            "message": "Fix handler",
            "diff": [
                {
                    "new_path": "services/handler.py",
                    "old_path": "services/handler.py",
                    "diff": "+    x = 1\n",
                }
            ],
        }
        error_entry = {"log": ""}
        result = correlate_commit_with_error(commit, error_entry, 0)
        assert result["score"] == 0

    def test_empty_commits_list_returns_no_correlations(self):
        error_logs = [{"log": "ERROR: something failed\n"}]
        result = correlate_all([], error_logs)
        assert result["correlation_matrix"] == []
        assert result["metadata"]["total_correlations"] == 0


# ---------------------------------------------------------------------------
# Tests for the overall scoring pipeline
# ---------------------------------------------------------------------------


class TestOverallScoringPipeline:
    """Test score_all_commits with sample incident data."""

    def test_suspect_commit_scores_higher_than_benign(
        self,
        suspect_commit,
        benign_commit,
        error_logs_with_db_file,
    ):
        results = score_all_commits(
            [suspect_commit, benign_commit],
            error_logs_with_db_file,
            INCIDENT_TIME,
        )
        scored = results["scored_commits"]
        assert len(scored) == 2
        # Suspect commit (recent, file match, risky patterns) should rank first
        assert scored[0]["sha"] == suspect_commit["sha"]
        assert scored[0]["risk_score"] > scored[1]["risk_score"]

    def test_top_suspect_is_populated(
        self, suspect_commit, error_logs_with_db_file
    ):
        results = score_all_commits(
            [suspect_commit], error_logs_with_db_file, INCIDENT_TIME
        )
        top = results["top_suspect"]
        assert top["sha"] == suspect_commit["sha"]
        assert top["risk_score"] > 0
        assert "factor_scores" in top

    def test_factor_scores_are_present(
        self, suspect_commit, error_logs_with_db_file
    ):
        results = score_all_commits(
            [suspect_commit], error_logs_with_db_file, INCIDENT_TIME
        )
        top = results["top_suspect"]
        factor_scores = top["factor_scores"]
        assert "temporal_proximity" in factor_scores
        assert "code_error_correlation" in factor_scores
        assert "risk_patterns" in factor_scores
        assert "risky_files" in factor_scores

    def test_risk_flags_include_recent_commit(
        self, suspect_commit, error_logs_with_db_file
    ):
        results = score_all_commits(
            [suspect_commit], error_logs_with_db_file, INCIDENT_TIME
        )
        top = results["top_suspect"]
        assert "recent_commit" in top["risk_flags"]

    def test_metadata_contains_counts(
        self, suspect_commit, benign_commit, error_logs_with_db_file
    ):
        results = score_all_commits(
            [suspect_commit, benign_commit],
            error_logs_with_db_file,
            INCIDENT_TIME,
        )
        meta = results["metadata"]
        assert meta["total_commits"] == 2
        assert meta["scored_commits"] == 2
        assert meta["incident_time"] == INCIDENT_TIME

    def test_empty_commits_returns_empty_results(self):
        results = score_all_commits([], [], INCIDENT_TIME)
        assert results["scored_commits"] == []
        assert results["top_suspect"] == {}

    def test_score_capped_at_100(self, error_logs_with_db_file):
        # Create a commit that would score high on all factors
        mega_commit = {
            "sha": "aaaa",
            "short_id": "aaaa",
            "title": "Huge risky change",
            "message": "ALTER TABLE, jwt, cache_invalidate, breaking_change",
            "author_name": "Test",
            "author_email": "test@test.com",
            "created_at": "2025-01-15T10:29:00Z",  # 1 min before incident
            "stats": {},
            "web_url": "",
            "diff": [
                {
                    "new_path": "models/database/pool.py",
                    "old_path": "models/database/pool.py",
                    "diff": (
                        "+ALTER TABLE users DROP COLUMN email\n"
                        "+token = jwt.encode(payload)\n"
                        "+cache_invalidate(key)\n"
                        "+connection_pool = Pool(max_size=1)\n"
                        "+transaction.commit()\n"
                    ),
                },
                {
                    "new_path": "services/payment/handler.py",
                    "old_path": "services/payment/handler.py",
                    "diff": "+    timeout = 1\n",
                },
            ],
        }
        results = score_all_commits(
            [mega_commit], error_logs_with_db_file, INCIDENT_TIME
        )
        assert results["scored_commits"][0]["risk_score"] <= 100
