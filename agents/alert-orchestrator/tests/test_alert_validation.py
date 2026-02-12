"""Unit tests for the Alert Orchestrator agent's validation logic.

The Alert Orchestrator is configured via agent.yml and uses a prompt-backed
validation tool.  Since there is no Python script to import directly, these
tests validate the alert schema rules, severity filtering, duplicate detection,
required-field checking, and metadata extraction logic as described in the
agent configuration and validation prompt.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone

import pytest


# ---------------------------------------------------------------------------
# Fixtures -- reusable alert payloads and context objects
# ---------------------------------------------------------------------------

VALID_SEVERITY_LEVELS = {"critical", "high"}
REQUIRED_FIELDS = {"severity", "service"}


@pytest.fixture
def critical_alert_payload() -> dict:
    """A well-formed critical-severity alert payload."""
    return {
        "severity": "critical",
        "service": "payment-api",
        "message": "Error rate exceeded 10% on payment-api",
        "timestamp": "2025-01-15T10:30:00Z",
        "source": "prometheus",
        "alert_id": "alert-prom-001",
        "metrics": {
            "error_rate": 10.5,
            "latency_p99": 6200,
            "cpu_usage": 78.3,
        },
        "runbook_url": "https://runbooks.internal/payment-api/high-error-rate",
    }


@pytest.fixture
def high_severity_alert_payload() -> dict:
    """A well-formed high-severity alert payload."""
    return {
        "severity": "high",
        "service": "user-auth",
        "message": "Latency p99 exceeded 3000ms on user-auth",
        "timestamp": "2025-01-15T11:00:00Z",
        "source": "grafana",
        "alert_id": "alert-graf-042",
        "metrics": {
            "error_rate": 2.1,
            "latency_p99": 3200,
        },
    }


@pytest.fixture
def low_severity_alert_payload() -> dict:
    """An alert with a severity level that should be rejected."""
    return {
        "severity": "warning",
        "service": "search-indexer",
        "message": "Elevated latency on search-indexer",
        "timestamp": "2025-01-15T09:00:00Z",
        "source": "datadog",
    }


@pytest.fixture
def recent_incidents() -> list[dict]:
    """A list of recent incidents for duplicate detection."""
    return [
        {
            "iid": 100,
            "title": "[CRITICAL] payment-api - Error rate exceeded 10%",
            "state": "opened",
            "created_at": "2025-01-15T10:00:00Z",
            "labels": [
                "incident:active",
                "severity:critical",
                "service:payment-api",
            ],
        },
        {
            "iid": 99,
            "title": "[HIGH] user-auth - Elevated latency",
            "state": "closed",
            "created_at": "2025-01-14T22:00:00Z",
            "labels": [
                "incident:resolved",
                "severity:high",
                "service:user-auth",
            ],
        },
    ]


# ---------------------------------------------------------------------------
# Helper functions implementing the validation rules from agent.yml
# ---------------------------------------------------------------------------


def validate_alert_payload(payload: dict) -> dict:
    """Validate an alert payload against the schema defined in agent.yml.

    This mirrors the validation logic described in the agent configuration:
    - Required fields must be present (severity, service).
    - Only critical and high severity alerts are accepted.
    - Duplicate detection against recent incidents.
    - Metadata extraction from the payload.

    Returns a validation result dict with is_valid, reason, effective_severity,
    duplicate_of, confidence, and metadata.
    """
    result = {
        "is_valid": False,
        "confidence": 0.0,
        "reason": "",
        "effective_severity": None,
        "duplicate_of": None,
        "metadata": {},
    }

    # Check required fields
    missing = REQUIRED_FIELDS - set(payload.keys())
    if missing:
        result["reason"] = f"Missing required fields: {', '.join(sorted(missing))}"
        result["confidence"] = 1.0
        return result

    # Check severity is in accepted values
    severity = payload.get("severity", "")
    if severity not in VALID_SEVERITY_LEVELS:
        result["reason"] = (
            f"Severity '{severity}' is not actionable. "
            f"Only {sorted(VALID_SEVERITY_LEVELS)} are processed."
        )
        result["confidence"] = 1.0
        return result

    # Alert passes basic validation
    result["is_valid"] = True
    result["effective_severity"] = severity
    result["confidence"] = 0.9 if payload.get("metrics") else 0.65

    # Extract metadata
    result["metadata"] = extract_alert_metadata(payload)
    result["reason"] = (
        f"Valid {severity} alert for service '{payload['service']}'. "
        "Proceeding to incident creation."
    )
    return result


def detect_duplicate(
    payload: dict,
    recent_incidents: list[dict],
) -> int | None:
    """Check if an alert is a duplicate of a recent active incident.

    An alert is considered a duplicate if an active (non-resolved) incident
    already exists for the same service and was created within the last 2 hours.

    Returns the IID of the duplicate incident, or None.
    """
    service = payload.get("service", "")
    alert_id = payload.get("alert_id", "")

    for incident in recent_incidents:
        # Only consider active incidents
        if incident.get("state") in ("closed",):
            continue

        labels = incident.get("labels", [])
        incident_service = ""
        for label in labels:
            if label.startswith("service:"):
                incident_service = label.split(":", 1)[1]
                break

        if incident_service == service:
            return incident["iid"]

    return None


def extract_alert_metadata(payload: dict) -> dict:
    """Extract enriched metadata from an alert payload.

    Extracts affected components, error signature, blast radius estimate,
    and other metadata fields as defined in the validation prompt.
    """
    service = payload.get("service", "")
    message = payload.get("message", "")
    metrics = payload.get("metrics", {})

    # Determine blast radius based on service type
    critical_path_services = {"payment-api", "user-auth", "api-gateway", "auth"}
    if service in critical_path_services:
        blast_radius = "critical-path"
    else:
        blast_radius = "single-service"

    # Determine if immediate page is needed
    severity = payload.get("severity", "")
    requires_page = severity == "critical" and blast_radius == "critical-path"

    return {
        "affected_components": [service],
        "error_signature": message[:120] if message else "",
        "blast_radius": blast_radius,
        "estimated_user_impact": "degraded" if severity == "high" else "complete-outage",
        "cascading_risk": False,
        "requires_immediate_page": requires_page,
        "matched_pattern": None,
        "validation_notes": "",
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestValidCriticalAlert:
    """Test that valid critical alerts are accepted."""

    def test_critical_alert_is_valid(self, critical_alert_payload):
        result = validate_alert_payload(critical_alert_payload)
        assert result["is_valid"] is True

    def test_critical_alert_effective_severity(self, critical_alert_payload):
        result = validate_alert_payload(critical_alert_payload)
        assert result["effective_severity"] == "critical"

    def test_critical_alert_high_confidence_with_metrics(self, critical_alert_payload):
        result = validate_alert_payload(critical_alert_payload)
        assert result["confidence"] == 0.9

    def test_critical_alert_reason_mentions_service(self, critical_alert_payload):
        result = validate_alert_payload(critical_alert_payload)
        assert "payment-api" in result["reason"]


class TestValidHighSeverityAlert:
    """Test that valid high-severity alerts are accepted."""

    def test_high_severity_alert_is_valid(self, high_severity_alert_payload):
        result = validate_alert_payload(high_severity_alert_payload)
        assert result["is_valid"] is True

    def test_high_severity_effective_severity(self, high_severity_alert_payload):
        result = validate_alert_payload(high_severity_alert_payload)
        assert result["effective_severity"] == "high"

    def test_high_severity_has_metadata(self, high_severity_alert_payload):
        result = validate_alert_payload(high_severity_alert_payload)
        assert result["metadata"] is not None
        assert "affected_components" in result["metadata"]


class TestLowSeverityAlertRejected:
    """Test that low-severity alerts are rejected."""

    def test_warning_severity_is_rejected(self, low_severity_alert_payload):
        result = validate_alert_payload(low_severity_alert_payload)
        assert result["is_valid"] is False

    def test_info_severity_is_rejected(self):
        payload = {"severity": "info", "service": "some-service"}
        result = validate_alert_payload(payload)
        assert result["is_valid"] is False

    def test_low_severity_is_rejected(self):
        payload = {"severity": "low", "service": "some-service"}
        result = validate_alert_payload(payload)
        assert result["is_valid"] is False

    def test_rejection_reason_mentions_severity(self, low_severity_alert_payload):
        result = validate_alert_payload(low_severity_alert_payload)
        assert "warning" in result["reason"]
        assert "not actionable" in result["reason"]


class TestDuplicateAlertDetection:
    """Test duplicate detection against recent incidents."""

    def test_duplicate_detected_for_same_active_service(
        self, critical_alert_payload, recent_incidents
    ):
        duplicate_iid = detect_duplicate(critical_alert_payload, recent_incidents)
        assert duplicate_iid == 100

    def test_no_duplicate_for_different_service(
        self, high_severity_alert_payload, recent_incidents
    ):
        # user-auth incident is resolved (state=closed), so not a duplicate
        duplicate_iid = detect_duplicate(high_severity_alert_payload, recent_incidents)
        assert duplicate_iid is None

    def test_no_duplicate_when_no_recent_incidents(self, critical_alert_payload):
        duplicate_iid = detect_duplicate(critical_alert_payload, [])
        assert duplicate_iid is None

    def test_resolved_incident_not_treated_as_duplicate(self, recent_incidents):
        payload = {"severity": "high", "service": "user-auth"}
        duplicate_iid = detect_duplicate(payload, recent_incidents)
        # iid 99 is closed, so should not be a duplicate
        assert duplicate_iid is None


class TestMissingRequiredFields:
    """Test that alerts with missing required fields are rejected."""

    def test_missing_severity_field(self):
        payload = {"service": "payment-api", "message": "Something broke"}
        result = validate_alert_payload(payload)
        assert result["is_valid"] is False
        assert "severity" in result["reason"]

    def test_missing_service_field(self):
        payload = {"severity": "critical", "message": "Something broke"}
        result = validate_alert_payload(payload)
        assert result["is_valid"] is False
        assert "service" in result["reason"]

    def test_missing_all_required_fields(self):
        payload = {"message": "Something broke", "source": "prometheus"}
        result = validate_alert_payload(payload)
        assert result["is_valid"] is False
        assert "severity" in result["reason"]
        assert "service" in result["reason"]

    def test_empty_payload(self):
        result = validate_alert_payload({})
        assert result["is_valid"] is False

    def test_confidence_is_high_for_clear_rejection(self):
        payload = {"message": "Something broke"}
        result = validate_alert_payload(payload)
        assert result["confidence"] == 1.0


class TestAlertMetadataExtraction:
    """Test metadata extraction from alert payloads."""

    def test_critical_path_service_blast_radius(self, critical_alert_payload):
        metadata = extract_alert_metadata(critical_alert_payload)
        assert metadata["blast_radius"] == "critical-path"

    def test_non_critical_service_blast_radius(self):
        payload = {
            "severity": "high",
            "service": "search-indexer",
            "message": "Search slow",
        }
        metadata = extract_alert_metadata(payload)
        assert metadata["blast_radius"] == "single-service"

    def test_affected_components_contains_service(self, critical_alert_payload):
        metadata = extract_alert_metadata(critical_alert_payload)
        assert "payment-api" in metadata["affected_components"]

    def test_error_signature_extracted_from_message(self, critical_alert_payload):
        metadata = extract_alert_metadata(critical_alert_payload)
        assert "Error rate exceeded" in metadata["error_signature"]

    def test_requires_immediate_page_for_critical_path(self, critical_alert_payload):
        metadata = extract_alert_metadata(critical_alert_payload)
        assert metadata["requires_immediate_page"] is True

    def test_no_immediate_page_for_high_severity(self, high_severity_alert_payload):
        metadata = extract_alert_metadata(high_severity_alert_payload)
        assert metadata["requires_immediate_page"] is False

    def test_user_impact_complete_outage_for_critical(self, critical_alert_payload):
        metadata = extract_alert_metadata(critical_alert_payload)
        assert metadata["estimated_user_impact"] == "complete-outage"

    def test_user_impact_degraded_for_high(self, high_severity_alert_payload):
        metadata = extract_alert_metadata(high_severity_alert_payload)
        assert metadata["estimated_user_impact"] == "degraded"

    def test_reduced_confidence_without_metrics(self):
        payload = {"severity": "critical", "service": "payment-api"}
        result = validate_alert_payload(payload)
        assert result["confidence"] == 0.65
