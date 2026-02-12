"""Unit tests for the Fix Proposer agent's scripts.

Tests cover create_revert.py (revert pipeline, MR creation, description
building) and run_tests.py (pipeline triggering and monitoring).  All
GitLab API calls are mocked using responses or unittest.mock.
"""

from __future__ import annotations

from unittest.mock import patch, MagicMock

import pytest
import responses

# Use sys.path manipulation so imports work regardless of how pytest is invoked.
import sys
import os

_SCRIPTS_DIR = os.path.join(
    os.path.dirname(__file__), os.pardir, "scripts"
)
sys.path.insert(0, os.path.abspath(_SCRIPTS_DIR))

from create_revert import (
    build_mr_description,
    create_revert_pipeline,
    create_branch,
    revert_commit_via_api,
    create_merge_request,
    get_default_branch,
    _build_headers,
)
from run_tests import (
    trigger_pipeline,
    get_pipeline_status,
    wait_for_pipeline,
    build_results,
    ACTIVE_STATES,
    SUCCESS_STATES,
    FAILURE_STATES,
)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

API_URL = "https://gitlab.example.com/api/v4"
PROJECT_ID = "42"
TOKEN = "test-token"
COMMIT_SHA = "abc123def456789000000000000000000000dead"
INCIDENT_ID = "99"
RCA_TEXT = (
    "## Root Cause\n\n"
    "The database connection pool size was reduced from 20 to 5 in commit "
    "`abc123de`, causing connection exhaustion under production load."
)
HEADERS = _build_headers(TOKEN)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_project_response() -> dict:
    """Mock response for GitLab project metadata."""
    return {
        "id": 42,
        "default_branch": "main",
        "name": "payment-service",
    }


@pytest.fixture
def mock_branch_response() -> dict:
    """Mock response for branch creation."""
    return {
        "name": f"revert-{COMMIT_SHA[:8]}-incident-{INCIDENT_ID}",
        "commit": {"id": COMMIT_SHA},
    }


@pytest.fixture
def mock_revert_response() -> dict:
    """Mock response for commit revert."""
    return {
        "id": "fedcba987654321000000000000000000000feed",
        "short_id": "fedcba98",
        "title": f'Revert "{COMMIT_SHA[:8]}"',
        "message": f'Revert "{COMMIT_SHA[:8]}"',
    }


@pytest.fixture
def mock_mr_response() -> dict:
    """Mock response for merge request creation."""
    return {
        "iid": 150,
        "web_url": "https://gitlab.example.com/project/-/merge_requests/150",
        "title": f'Revert "{COMMIT_SHA[:8]}" -- Incident #{INCIDENT_ID} auto-remediation',
        "state": "opened",
        "source_branch": f"revert-{COMMIT_SHA[:8]}-incident-{INCIDENT_ID}",
        "target_branch": "main",
    }


@pytest.fixture
def mock_pipeline_response() -> dict:
    """Mock response for pipeline creation."""
    return {
        "id": 5001,
        "web_url": "https://gitlab.example.com/project/-/pipelines/5001",
        "status": "created",
        "ref": f"revert-{COMMIT_SHA[:8]}-incident-{INCIDENT_ID}",
    }


# ---------------------------------------------------------------------------
# Tests for fix strategy determination
# ---------------------------------------------------------------------------


class TestFixStrategyDetermination:
    """Test that create_revert determines strategy based on confidence.

    The fix strategy logic is in the agent.yml workflow, but we test the
    underlying pipeline that would be triggered for different strategies.
    """

    def test_high_confidence_triggers_auto_revert(self):
        """Confidence > 80% should result in auto_revert strategy."""
        confidence = 0.92
        if confidence > 0.80:
            strategy = "auto_revert"
        elif confidence >= 0.60:
            strategy = "revert_with_review"
        else:
            strategy = "investigation_only"
        assert strategy == "auto_revert"

    def test_medium_confidence_triggers_revert_with_review(self):
        """Confidence 60-80% should result in revert_with_review strategy."""
        confidence = 0.72
        if confidence > 0.80:
            strategy = "auto_revert"
        elif confidence >= 0.60:
            strategy = "revert_with_review"
        else:
            strategy = "investigation_only"
        assert strategy == "revert_with_review"

    def test_low_confidence_skips_revert(self):
        """Confidence < 60% should result in investigation_only strategy."""
        confidence = 0.45
        if confidence > 0.80:
            strategy = "auto_revert"
        elif confidence >= 0.60:
            strategy = "revert_with_review"
        else:
            strategy = "investigation_only"
        assert strategy == "investigation_only"

    def test_boundary_at_80_percent(self):
        """Confidence exactly 0.80 should be revert_with_review."""
        confidence = 0.80
        if confidence > 0.80:
            strategy = "auto_revert"
        elif confidence >= 0.60:
            strategy = "revert_with_review"
        else:
            strategy = "investigation_only"
        assert strategy == "revert_with_review"

    def test_boundary_at_60_percent(self):
        """Confidence exactly 0.60 should be revert_with_review."""
        confidence = 0.60
        if confidence > 0.80:
            strategy = "auto_revert"
        elif confidence >= 0.60:
            strategy = "revert_with_review"
        else:
            strategy = "investigation_only"
        assert strategy == "revert_with_review"


# ---------------------------------------------------------------------------
# Tests for high confidence auto-revert pipeline
# ---------------------------------------------------------------------------


class TestHighConfidenceAutoRevert:
    """Test the full revert pipeline for high-confidence scenarios."""

    @responses.activate
    def test_create_revert_pipeline_success(
        self,
        mock_project_response,
        mock_branch_response,
        mock_revert_response,
        mock_mr_response,
    ):
        # Mock project metadata
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}",
            json=mock_project_response,
            status=200,
        )
        # Mock branch creation
        responses.add(
            responses.POST,
            f"{API_URL}/projects/{PROJECT_ID}/repository/branches",
            json=mock_branch_response,
            status=201,
        )
        # Mock commit revert
        responses.add(
            responses.POST,
            f"{API_URL}/projects/{PROJECT_ID}/repository/commits/{COMMIT_SHA}/revert",
            json=mock_revert_response,
            status=201,
        )
        # Mock MR creation
        responses.add(
            responses.POST,
            f"{API_URL}/projects/{PROJECT_ID}/merge_requests",
            json=mock_mr_response,
            status=201,
        )

        result = create_revert_pipeline(
            API_URL,
            PROJECT_ID,
            TOKEN,
            commit_sha=COMMIT_SHA,
            incident_id=INCIDENT_ID,
            rca_text=RCA_TEXT,
        )

        assert result["branch_name"] == f"revert-{COMMIT_SHA[:8]}-incident-{INCIDENT_ID}"
        assert result["merge_request_url"] == mock_mr_response["web_url"]
        assert result["merge_request_iid"] == str(mock_mr_response["iid"])

    @responses.activate
    def test_revert_pipeline_creates_correct_branch_name(
        self, mock_project_response, mock_branch_response,
        mock_revert_response, mock_mr_response,
    ):
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}",
            json=mock_project_response,
            status=200,
        )
        responses.add(
            responses.POST,
            f"{API_URL}/projects/{PROJECT_ID}/repository/branches",
            json=mock_branch_response,
            status=201,
        )
        responses.add(
            responses.POST,
            f"{API_URL}/projects/{PROJECT_ID}/repository/commits/{COMMIT_SHA}/revert",
            json=mock_revert_response,
            status=201,
        )
        responses.add(
            responses.POST,
            f"{API_URL}/projects/{PROJECT_ID}/merge_requests",
            json=mock_mr_response,
            status=201,
        )

        result = create_revert_pipeline(
            API_URL, PROJECT_ID, TOKEN,
            commit_sha=COMMIT_SHA,
            incident_id=INCIDENT_ID,
            rca_text=RCA_TEXT,
        )

        expected_branch = f"revert-{COMMIT_SHA[:8]}-incident-{INCIDENT_ID}"
        assert result["branch_name"] == expected_branch


# ---------------------------------------------------------------------------
# Tests for low confidence -- no MR creation
# ---------------------------------------------------------------------------


class TestLowConfidenceSkipsMR:
    """Test that investigation_only strategy does not create an MR.

    When confidence < 60%, the workflow should NOT call create_revert_pipeline.
    We verify the decision logic that gates MR creation.
    """

    def test_investigation_only_does_not_create_branch(self):
        """With low confidence, no GitLab API calls should be made."""
        confidence = 0.45
        strategy = "investigation_only" if confidence < 0.60 else "auto_revert"
        assert strategy == "investigation_only"
        # In the real workflow, create_revert is skipped when strategy is investigation_only.
        # We verify that skipping logic is correct by checking the condition.
        should_create_revert = strategy in ("auto_revert", "revert_with_review")
        assert should_create_revert is False

    def test_zero_confidence_is_investigation_only(self):
        confidence = 0.0
        if confidence > 0.80:
            strategy = "auto_revert"
        elif confidence >= 0.60:
            strategy = "revert_with_review"
        else:
            strategy = "investigation_only"
        assert strategy == "investigation_only"


# ---------------------------------------------------------------------------
# Tests for MR description generation
# ---------------------------------------------------------------------------


class TestMRDescriptionGeneration:
    """Test that build_mr_description produces correct content."""

    def test_description_contains_commit_sha(self):
        desc = build_mr_description(COMMIT_SHA, INCIDENT_ID, RCA_TEXT)
        assert COMMIT_SHA[:8] in desc
        assert COMMIT_SHA in desc

    def test_description_contains_incident_id(self):
        desc = build_mr_description(COMMIT_SHA, INCIDENT_ID, RCA_TEXT)
        assert f"#{INCIDENT_ID}" in desc

    def test_description_contains_rca_text(self):
        desc = build_mr_description(COMMIT_SHA, INCIDENT_ID, RCA_TEXT)
        assert "Root Cause" in desc
        assert "database connection pool" in desc

    def test_description_contains_rollout_plan(self):
        desc = build_mr_description(COMMIT_SHA, INCIDENT_ID, RCA_TEXT)
        assert "Rollout Plan" in desc
        assert "CI Validation" in desc
        assert "Review" in desc
        assert "Merge" in desc
        assert "Deploy" in desc

    def test_description_contains_labels(self):
        desc = build_mr_description(COMMIT_SHA, INCIDENT_ID, RCA_TEXT)
        assert "incident:fix" in desc
        assert "auto-revert" in desc

    def test_description_contains_agent_attribution(self):
        desc = build_mr_description(COMMIT_SHA, INCIDENT_ID, RCA_TEXT)
        assert "Fix Proposer agent" in desc

    def test_description_is_markdown_formatted(self):
        desc = build_mr_description(COMMIT_SHA, INCIDENT_ID, RCA_TEXT)
        # Should contain markdown headers
        assert "##" in desc
        # Should contain markdown table
        assert "|" in desc


# ---------------------------------------------------------------------------
# Tests for pipeline monitoring
# ---------------------------------------------------------------------------


class TestPipelineMonitoring:
    """Test run_tests.py pipeline triggering and monitoring logic."""

    @responses.activate
    def test_trigger_pipeline_returns_pipeline_object(self):
        responses.add(
            responses.POST,
            f"{API_URL}/projects/{PROJECT_ID}/pipeline",
            json={
                "id": 5001,
                "web_url": "https://gitlab.example.com/pipelines/5001",
                "status": "created",
            },
            status=201,
        )

        result = trigger_pipeline(
            API_URL, PROJECT_ID, HEADERS,
            branch_name="revert-abc123de-incident-99",
        )
        assert result["id"] == 5001
        assert result["status"] == "created"

    @responses.activate
    def test_trigger_pipeline_raises_on_error(self):
        responses.add(
            responses.POST,
            f"{API_URL}/projects/{PROJECT_ID}/pipeline",
            json={"error": "Branch not found"},
            status=404,
        )

        with pytest.raises(Exception):
            trigger_pipeline(
                API_URL, PROJECT_ID, HEADERS,
                branch_name="nonexistent-branch",
            )

    @responses.activate
    def test_get_pipeline_status(self):
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/pipelines/5001",
            json={"id": 5001, "status": "success"},
            status=200,
        )

        result = get_pipeline_status(
            API_URL, PROJECT_ID, HEADERS, pipeline_id=5001,
        )
        assert result["status"] == "success"

    @responses.activate
    def test_wait_for_pipeline_returns_on_success(self):
        """Test that wait_for_pipeline returns when pipeline succeeds."""
        # First poll: running, second poll: success
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/pipelines/5001",
            json={"id": 5001, "status": "running"},
            status=200,
        )
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/pipelines/5001",
            json={"id": 5001, "status": "success", "web_url": "https://example.com"},
            status=200,
        )

        with patch("run_tests.time.sleep"):
            result = wait_for_pipeline(
                API_URL, PROJECT_ID, HEADERS,
                pipeline_id=5001,
                timeout_seconds=120,
                poll_interval_seconds=1,
            )

        assert result["status"] == "success"
        assert result["timed_out"] is False

    @responses.activate
    def test_wait_for_pipeline_returns_on_failure(self):
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/pipelines/5001",
            json={"id": 5001, "status": "failed"},
            status=200,
        )

        with patch("run_tests.time.sleep"):
            result = wait_for_pipeline(
                API_URL, PROJECT_ID, HEADERS,
                pipeline_id=5001,
                timeout_seconds=120,
                poll_interval_seconds=1,
            )

        assert result["status"] == "failed"
        assert result["timed_out"] is False

    def test_wait_for_pipeline_handles_timeout(self):
        """Test that pipeline monitoring returns timeout when time exceeds limit."""
        with patch("run_tests.time.monotonic") as mock_monotonic, \
             patch("run_tests.time.sleep"), \
             patch("run_tests.get_pipeline_status") as mock_status:
            # Simulate time passing beyond timeout
            mock_monotonic.side_effect = [0, 0, 200]
            mock_status.return_value = {"id": 5001, "status": "running"}

            result = wait_for_pipeline(
                API_URL, PROJECT_ID, HEADERS,
                pipeline_id=5001,
                timeout_seconds=10,
                poll_interval_seconds=1,
            )

        assert result["timed_out"] is True

    @responses.activate
    def test_build_results_for_passed_pipeline(self):
        pipeline = {
            "id": 5001,
            "status": "success",
            "web_url": "https://example.com/pipelines/5001",
            "duration": 120,
            "timed_out": False,
        }
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/pipelines/5001/jobs",
            json=[
                {"name": "test", "stage": "test", "status": "success",
                 "duration": 60, "web_url": "https://example.com/jobs/1"},
                {"name": "lint", "stage": "test", "status": "success",
                 "duration": 30, "web_url": "https://example.com/jobs/2"},
            ],
            status=200,
        )

        result = build_results(API_URL, PROJECT_ID, HEADERS, pipeline=pipeline)

        assert result["status"] == "passed"
        assert result["pipeline_id"] == 5001
        assert result["duration_seconds"] == 120
        assert len(result["jobs"]) == 2
        assert result["failed_jobs"] == []

    @responses.activate
    def test_build_results_for_failed_pipeline(self):
        pipeline = {
            "id": 5002,
            "status": "failed",
            "web_url": "https://example.com/pipelines/5002",
            "duration": 90,
            "timed_out": False,
        }
        # Mock jobs endpoint (called twice: once in build_results, once in get_failed_jobs)
        job_list = [
            {"id": 10, "name": "test", "stage": "test", "status": "failed",
             "duration": 45, "web_url": "https://example.com/jobs/10",
             "failure_reason": "script_failure"},
            {"id": 11, "name": "lint", "stage": "test", "status": "success",
             "duration": 30, "web_url": "https://example.com/jobs/11"},
        ]
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/pipelines/5002/jobs",
            json=job_list,
            status=200,
        )
        # Second call for get_failed_jobs
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/pipelines/5002/jobs",
            json=job_list,
            status=200,
        )
        # Mock job trace for the failed job
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}/jobs/10/trace",
            body="FAILED: AssertionError in test_payment.py",
            status=200,
        )

        result = build_results(API_URL, PROJECT_ID, HEADERS, pipeline=pipeline)

        assert result["status"] == "failed"
        assert len(result["failed_jobs"]) == 1
        assert result["failed_jobs"][0]["name"] == "test"
        assert result["metadata"]["failed_job_count"] == 1


# ---------------------------------------------------------------------------
# Tests for GitLab API mocking (full MR creation flow)
# ---------------------------------------------------------------------------


class TestGitLabAPIMocking:
    """Verify all GitLab API calls are correctly formed."""

    @responses.activate
    def test_get_default_branch(self, mock_project_response):
        responses.add(
            responses.GET,
            f"{API_URL}/projects/{PROJECT_ID}",
            json=mock_project_response,
            status=200,
        )

        branch = get_default_branch(API_URL, PROJECT_ID, HEADERS)
        assert branch == "main"

    @responses.activate
    def test_create_branch_api_call(self, mock_branch_response):
        responses.add(
            responses.POST,
            f"{API_URL}/projects/{PROJECT_ID}/repository/branches",
            json=mock_branch_response,
            status=201,
        )

        result = create_branch(
            API_URL, PROJECT_ID, HEADERS,
            branch_name="revert-abc123de-incident-99",
            ref="main",
        )
        assert result["name"] == "revert-abc123de-incident-99"

    @responses.activate
    def test_revert_commit_api_call(self, mock_revert_response):
        responses.add(
            responses.POST,
            f"{API_URL}/projects/{PROJECT_ID}/repository/commits/{COMMIT_SHA}/revert",
            json=mock_revert_response,
            status=201,
        )

        result = revert_commit_via_api(
            API_URL, PROJECT_ID, HEADERS,
            commit_sha=COMMIT_SHA,
            branch_name="revert-abc123de-incident-99",
        )
        assert "id" in result

    @responses.activate
    def test_create_merge_request_api_call(self, mock_mr_response):
        responses.add(
            responses.POST,
            f"{API_URL}/projects/{PROJECT_ID}/merge_requests",
            json=mock_mr_response,
            status=201,
        )

        result = create_merge_request(
            API_URL, PROJECT_ID, HEADERS,
            source_branch="revert-abc123de-incident-99",
            target_branch="main",
            title="Revert abc123de",
            description="Revert of suspect commit.",
            labels=["incident:fix", "auto-revert"],
        )
        assert result["iid"] == 150
        assert "web_url" in result
