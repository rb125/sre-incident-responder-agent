#!/usr/bin/env python3
"""Simulate a production incident for demo and testing purposes.

This script generates realistic alert payloads that mimic what monitoring
systems (Prometheus Alertmanager, Datadog, PagerDuty, etc.) would send
when a production incident occurs.  It can either print the payload to
stdout for local inspection or POST it as a webhook to a running instance
of the SRE Incident Responder agent.

Supported incident types:
    database_timeout  -- Simulates a database connection pool exhaustion
                         causing cascading request timeouts.
    auth_crash        -- Simulates the authentication service crashing with
                         an unhandled exception after a bad deployment.
    memory_leak       -- Simulates a gradual memory leak in a worker
                         process that eventually triggers OOM kills.

Environment variables (optional overrides):
    WEBHOOK_URL     -- Default webhook URL when ``--webhook-url`` is not
                       supplied on the command line.
    CI_PROJECT_ID   -- Default GitLab project ID when ``--project-id`` is
                       not supplied.

Usage examples:
    # Print a database_timeout alert to stdout
    python simulate_incident.py --type database_timeout

    # Send an auth_crash alert to a local webhook receiver
    python simulate_incident.py --type auth_crash --webhook-url http://localhost:8080/webhook

    # Verbose mode with explicit project ID
    python simulate_incident.py --type memory_leak --project-id 42 --verbose
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any

# ---------------------------------------------------------------------------
# Optional dependency -- gracefully degrade if *requests* is missing so that
# the script can still be used in ``--dry-run`` / print-only mode.
# ---------------------------------------------------------------------------

try:
    import requests

    _HAS_REQUESTS = True
except ImportError:
    _HAS_REQUESTS = False

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logger = logging.getLogger("simulate_incident")

# ---------------------------------------------------------------------------
# Alert payload templates
# ---------------------------------------------------------------------------

_TIMESTAMP_FMT = "%Y-%m-%dT%H:%M:%SZ"


def _now_utc() -> str:
    """Return the current UTC time formatted as an ISO-8601 string."""
    return datetime.now(timezone.utc).strftime(_TIMESTAMP_FMT)


def _incident_id() -> str:
    """Generate a short, unique incident identifier."""
    return f"INC-{uuid.uuid4().hex[:8].upper()}"


def _build_database_timeout_payload(project_id: int) -> dict[str, Any]:
    """Build an alert payload simulating a database connection timeout.

    Scenario: The primary PostgreSQL database has exhausted its connection
    pool.  New queries are timing out after 30 seconds, causing HTTP 504
    responses across multiple downstream services.
    """
    return {
        "incident_id": _incident_id(),
        "project_id": project_id,
        "type": "database_timeout",
        "severity": "critical",
        "timestamp": _now_utc(),
        "source": "prometheus-alertmanager",
        "alert": {
            "name": "PostgresConnectionPoolExhausted",
            "status": "firing",
            "started_at": _now_utc(),
            "labels": {
                "alertname": "PostgresConnectionPoolExhausted",
                "service": "payment-api",
                "environment": "production",
                "region": "us-east-1",
                "db_instance": "pg-primary-01",
                "cluster": "prod-main",
            },
            "annotations": {
                "summary": "PostgreSQL connection pool exhausted on pg-primary-01",
                "description": (
                    "The connection pool for pg-primary-01 has been at 100% "
                    "utilization for the last 5 minutes.  Active connections: "
                    "200/200.  Queries are timing out after 30s.  Affected "
                    "services: payment-api, order-service, inventory-service."
                ),
                "runbook_url": "https://runbooks.internal/db/connection-pool-exhaustion",
                "dashboard_url": "https://grafana.internal/d/pg-connections",
            },
        },
        "metrics": {
            "error_rate_percent": 47.3,
            "p99_latency_ms": 30120,
            "active_connections": 200,
            "max_connections": 200,
            "waiting_queries": 87,
            "affected_endpoints": [
                "POST /api/v1/payments",
                "GET /api/v1/orders/{id}",
                "PUT /api/v1/inventory/reserve",
            ],
        },
        "recent_changes": [
            {
                "type": "deployment",
                "service": "payment-api",
                "version": "v2.14.0 -> v2.15.0",
                "deployed_at": _now_utc(),
                "deployed_by": "ci-bot",
                "commit_sha": "a1b2c3d4e5f6",
                "commit_message": "feat: add batch payment processing endpoint",
            },
            {
                "type": "config_change",
                "service": "payment-api",
                "description": "Increased worker thread count from 8 to 32",
                "changed_at": _now_utc(),
                "changed_by": "platform-team",
            },
        ],
    }


def _build_auth_crash_payload(project_id: int) -> dict[str, Any]:
    """Build an alert payload simulating an authentication service crash.

    Scenario: The auth service started crash-looping after a deployment
    introduced a nil-pointer dereference in the token validation path.
    All login attempts are failing with HTTP 500.
    """
    return {
        "incident_id": _incident_id(),
        "project_id": project_id,
        "type": "auth_crash",
        "severity": "critical",
        "timestamp": _now_utc(),
        "source": "datadog",
        "alert": {
            "name": "ServiceCrashLoop",
            "status": "firing",
            "started_at": _now_utc(),
            "labels": {
                "alertname": "ServiceCrashLoop",
                "service": "auth-service",
                "environment": "production",
                "region": "us-east-1",
                "namespace": "auth",
                "pod_restart_count": "12",
            },
            "annotations": {
                "summary": "auth-service is crash-looping in production",
                "description": (
                    "auth-service pods have restarted 12 times in the last "
                    "10 minutes.  Container exit code: 137 (SIGSEGV).  Last "
                    "log line before crash: 'panic: runtime error: invalid "
                    "memory address or nil pointer dereference'.  All /login "
                    "and /token/refresh endpoints returning HTTP 500."
                ),
                "runbook_url": "https://runbooks.internal/services/auth-service/crash-loop",
                "dashboard_url": "https://grafana.internal/d/auth-overview",
            },
        },
        "metrics": {
            "error_rate_percent": 100.0,
            "p99_latency_ms": 102,
            "pod_restarts_10m": 12,
            "healthy_pods": 0,
            "desired_pods": 3,
            "affected_endpoints": [
                "POST /api/v1/auth/login",
                "POST /api/v1/auth/token/refresh",
                "GET /api/v1/auth/userinfo",
            ],
        },
        "recent_changes": [
            {
                "type": "deployment",
                "service": "auth-service",
                "version": "v1.8.3 -> v1.9.0",
                "deployed_at": _now_utc(),
                "deployed_by": "ci-bot",
                "commit_sha": "f6e5d4c3b2a1",
                "commit_message": "refactor: migrate token validation to new JWT library",
            },
        ],
        "stack_trace": (
            "goroutine 1 [running]:\n"
            "main.validateToken(0x0, 0x0)\n"
            "\t/app/auth/token.go:142 +0x26\n"
            "main.handleLogin(0xc0001a2000)\n"
            "\t/app/auth/handlers.go:87 +0x1f4\n"
            "net/http.HandlerFunc.ServeHTTP(0x6f3c80, 0xc0001a2000)\n"
            "\t/usr/local/go/src/net/http/server.go:2136 +0x44\n"
        ),
    }


def _build_memory_leak_payload(project_id: int) -> dict[str, Any]:
    """Build an alert payload simulating a gradual memory leak.

    Scenario: A worker process has been slowly leaking memory over the past
    6 hours.  RSS has grown from 512 MB to 3.8 GB and the OOM killer is
    about to terminate the process.
    """
    return {
        "incident_id": _incident_id(),
        "project_id": project_id,
        "type": "memory_leak",
        "severity": "high",
        "timestamp": _now_utc(),
        "source": "prometheus-alertmanager",
        "alert": {
            "name": "HighMemoryUsage",
            "status": "firing",
            "started_at": _now_utc(),
            "labels": {
                "alertname": "HighMemoryUsage",
                "service": "data-pipeline-worker",
                "environment": "production",
                "region": "eu-west-1",
                "instance": "worker-07",
                "job": "batch-processor",
            },
            "annotations": {
                "summary": "data-pipeline-worker memory usage at 95% of limit",
                "description": (
                    "worker-07 RSS has grown from 512 MB to 3.8 GB over the "
                    "last 6 hours (limit: 4 GB).  Memory growth is linear at "
                    "~550 MB/hour, consistent with a leak.  The process will "
                    "be OOM-killed within approximately 20 minutes at the "
                    "current rate.  No other workers in the pool are affected."
                ),
                "runbook_url": "https://runbooks.internal/workers/memory-leak",
                "dashboard_url": "https://grafana.internal/d/worker-resources",
            },
        },
        "metrics": {
            "error_rate_percent": 2.1,
            "p99_latency_ms": 4520,
            "memory_rss_mb": 3814,
            "memory_limit_mb": 4096,
            "memory_usage_percent": 93.1,
            "memory_growth_rate_mb_per_hour": 548,
            "gc_pause_ms_avg": 320,
            "goroutines": 14782,
            "affected_endpoints": [],
        },
        "recent_changes": [
            {
                "type": "deployment",
                "service": "data-pipeline-worker",
                "version": "v3.2.1 -> v3.3.0",
                "deployed_at": _now_utc(),
                "deployed_by": "ci-bot",
                "commit_sha": "b2c3d4e5f6a7",
                "commit_message": "feat: add in-memory caching for transformed records",
            },
            {
                "type": "config_change",
                "service": "data-pipeline-worker",
                "description": "Enabled experimental batch-dedup feature flag",
                "changed_at": _now_utc(),
                "changed_by": "data-team",
            },
        ],
    }


# ---------------------------------------------------------------------------
# Payload builder dispatch
# ---------------------------------------------------------------------------

_INCIDENT_BUILDERS: dict[str, Any] = {
    "database_timeout": _build_database_timeout_payload,
    "auth_crash": _build_auth_crash_payload,
    "memory_leak": _build_memory_leak_payload,
}

SUPPORTED_INCIDENT_TYPES: list[str] = list(_INCIDENT_BUILDERS.keys())


def build_alert_payload(incident_type: str, project_id: int) -> dict[str, Any]:
    """Build an alert payload for the given *incident_type*.

    Parameters
    ----------
    incident_type:
        One of the keys in ``SUPPORTED_INCIDENT_TYPES``.
    project_id:
        The GitLab project ID to embed in the payload.

    Returns
    -------
    dict
        A fully-formed alert payload dictionary.

    Raises
    ------
    ValueError
        If *incident_type* is not recognised.
    """
    builder = _INCIDENT_BUILDERS.get(incident_type)
    if builder is None:
        raise ValueError(
            f"Unknown incident type {incident_type!r}. "
            f"Supported types: {', '.join(SUPPORTED_INCIDENT_TYPES)}"
        )
    return builder(project_id)


# ---------------------------------------------------------------------------
# Webhook delivery
# ---------------------------------------------------------------------------

_DEFAULT_TIMEOUT_SECONDS = 15


def send_webhook(
    url: str,
    payload: dict[str, Any],
    *,
    timeout: int = _DEFAULT_TIMEOUT_SECONDS,
) -> bool:
    """POST *payload* as JSON to the given webhook *url*.

    Parameters
    ----------
    url:
        The target webhook endpoint.
    payload:
        The JSON-serialisable alert dictionary.
    timeout:
        HTTP request timeout in seconds.

    Returns
    -------
    bool
        ``True`` if the server responded with a 2xx status code.
    """
    if not _HAS_REQUESTS:
        logger.error(
            "The 'requests' library is required to send webhooks.  "
            "Install it with: pip install requests"
        )
        return False

    headers = {
        "Content-Type": "application/json",
        "X-Incident-Simulator": "sre-incident-responder",
        "X-Incident-Type": payload.get("type", "unknown"),
    }

    try:
        logger.info("Sending webhook to %s ...", url)
        response = requests.post(url, json=payload, headers=headers, timeout=timeout)
        response.raise_for_status()
        logger.info(
            "Webhook delivered successfully (HTTP %d, %d bytes).",
            response.status_code,
            len(response.content),
        )
        return True
    except requests.ConnectionError:
        logger.error("Connection refused -- is the webhook receiver running at %s?", url)
    except requests.Timeout:
        logger.error("Request timed out after %ds while sending to %s.", timeout, url)
    except requests.HTTPError as exc:
        logger.error(
            "Server returned an error: HTTP %d -- %s",
            exc.response.status_code if exc.response is not None else 0,
            exc.response.text[:500] if exc.response is not None else "(no response body)",
        )
    except requests.RequestException as exc:
        logger.error("Unexpected request error: %s", exc)

    return False


# ---------------------------------------------------------------------------
# Dramatic console output for demos
# ---------------------------------------------------------------------------

_INCIDENT_DISPLAY: dict[str, dict[str, Any]] = {
    "database_timeout": {
        "service": "payment-api",
        "severity": "CRITICAL",
        "error_rate": "47.3%",
        "latency": "30,120ms (normal: 45ms)",
        "detail": "PostgreSQL connection pool exhausted -- 200/200 active connections",
        "suspect_summary": "Unindexed query on payments table",
        "rca_evidence": "New batch endpoint scans 2M rows without index",
    },
    "auth_crash": {
        "service": "auth-service",
        "severity": "CRITICAL",
        "error_rate": "100%",
        "latency": "N/A (crash-loop)",
        "detail": "Pods restarted 12x in 10 min -- nil pointer in token validation",
        "suspect_summary": "JWT library migration broke token parsing",
        "rca_evidence": "validateToken() dereferences nil Claims struct",
    },
    "memory_leak": {
        "service": "data-pipeline-worker",
        "severity": "HIGH",
        "error_rate": "2.1%",
        "latency": "4,520ms (normal: 180ms)",
        "detail": "RSS grown from 512 MB to 3.8 GB in 6 hours -- OOM imminent",
        "suspect_summary": "In-memory cache never evicts transformed records",
        "rca_evidence": "Cache grows linearly at ~550 MB/hr with no TTL or size limit",
    },
}


def _dramatic_output(incident_type: str, payload: dict[str, Any], webhook_url: str | None) -> None:
    """Print cinematic step-by-step output for demo purposes."""
    info = _INCIDENT_DISPLAY.get(incident_type)
    if info is None:
        return

    incident_id = payload.get("incident_id", "INC-UNKNOWN")

    print()
    print("=" * 64)
    print("  SRE INCIDENT RESPONDER AGENT -- LIVE DEMO")
    print("=" * 64)
    print()
    time.sleep(0.5)

    # --- Alert fires ---
    print(f"  ALERT FIRING  [{info['severity']}]")
    print(f"   Service:    {info['service']}")
    print(f"   Severity:   {info['severity']}")
    print(f"   Error Rate: {info['error_rate']}")
    print(f"   Latency:    {info['latency']}")
    print(f"   Detail:     {info['detail']}")
    print()
    time.sleep(1.5)

    # --- Webhook sent ---
    if webhook_url:
        print(f"  Webhook sent to SRE Agent ({webhook_url})...")
    else:
        print("  Payload generated (no webhook URL -- dry run)...")
    time.sleep(1)

    print()
    print("  Agent activated. Starting investigation...")
    time.sleep(0.8)

    steps = [
        ("Fetching last 10 commits with diffs", 0.6),
        ("Parsing CI pipeline logs", 0.5),
        ("Correlating error patterns with changed files", 0.5),
        ("Scoring commits by risk heuristics", 0.4),
        ("Running AI semantic analysis (Claude)", 1.2),
    ]
    for i, (step, delay) in enumerate(steps):
        connector = "└──" if i == len(steps) - 1 else "├──"
        print(f"   {connector} {step}...")
        time.sleep(delay)

    print()
    time.sleep(0.5)

    # --- Root cause ---
    print(f"  Root cause identified: {incident_id}")
    print(f"   Suspect:    {info['suspect_summary']}")
    print(f"   Evidence:   {info['rca_evidence']}")
    print(f"   Confidence: 89/100")
    print()
    time.sleep(1)

    # --- Fix proposals ---
    print("  RCA posted to GitLab issue")
    print("  Fix proposals created:")
    print("   1. Revert suspect commit (safe rollback)")
    print("   2. AI-suggested hotfix (targeted fix)")
    print()
    time.sleep(0.5)

    print("  Awaiting human approval -- one-click merge in GitLab MR")
    print()
    print("=" * 64)
    print("  INCIDENT RESPONSE COMPLETE")
    print("=" * 64)
    print()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    """Construct the argument parser."""
    parser = argparse.ArgumentParser(
        description="Simulate a production incident for the SRE Incident Responder agent.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  %(prog)s --type database_timeout\n"
            "  %(prog)s --type auth_crash --webhook-url http://localhost:8080/webhook\n"
            "  %(prog)s --type memory_leak --project-id 42 --verbose\n"
        ),
    )
    parser.add_argument(
        "--type",
        required=True,
        choices=SUPPORTED_INCIDENT_TYPES,
        dest="incident_type",
        help="Type of incident to simulate.",
    )
    parser.add_argument(
        "--webhook-url",
        default=os.environ.get("WEBHOOK_URL"),
        help=(
            "URL to POST the alert payload to.  If omitted, the payload is "
            "printed to stdout.  Can also be set via the WEBHOOK_URL env var."
        ),
    )
    parser.add_argument(
        "--project-id",
        type=int,
        default=int(os.environ.get("CI_PROJECT_ID", "12345")),
        help="GitLab project ID to embed in the payload (default: 12345 or CI_PROJECT_ID).",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        default=False,
        help="Enable verbose (DEBUG) log output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for the incident simulator.

    Parameters
    ----------
    argv:
        Command-line arguments (defaults to ``sys.argv[1:]``).

    Returns
    -------
    int
        Exit code -- 0 on success, non-zero on failure.
    """
    parser = _build_parser()
    args = parser.parse_args(argv)

    # Configure logging -------------------------------------------------
    log_level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    # Build the payload --------------------------------------------------
    try:
        payload = build_alert_payload(args.incident_type, args.project_id)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    logger.info(
        "Generated %s incident payload (id=%s, project=%d).",
        args.incident_type,
        payload.get("incident_id", "unknown"),
        args.project_id,
    )

    # Deliver or print ---------------------------------------------------
    if args.verbose:
        _dramatic_output(args.incident_type, payload, args.webhook_url)

    if args.webhook_url:
        success = send_webhook(args.webhook_url, payload)
        if not success:
            return 1
    else:
        # Pretty-print to stdout so it can be piped into other tools.
        if not args.verbose:
            print(json.dumps(payload, indent=2))

    return 0


if __name__ == "__main__":
    sys.exit(main())
