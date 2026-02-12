"""Fetch CI job logs from recent GitLab pipeline runs.

This script retrieves raw log output from CI/CD jobs associated with recent
pipelines. It can filter jobs by name to focus on logs related to a specific
service, and extract log lines within a given time window.

Environment variables:
    CI_API_V4_URL   -- Base URL of the GitLab API v4 (e.g., https://gitlab.com/api/v4).
    CI_PROJECT_ID   -- Numeric ID of the GitLab project.
    GITLAB_TOKEN    -- Personal access token or CI job token with ``read_api`` scope.

Usage:
    python fetch_logs.py --service payment-api --since "2024-01-15T10:00:00Z"
    python fetch_logs.py --pipeline-ids 12345 12346 --service user-auth
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

DEFAULT_PIPELINE_COUNT = 5
DEFAULT_LOOKBACK_HOURS = 24
REQUEST_TIMEOUT_SECONDS = 30
MAX_LOG_BYTES = 1_000_000  # 1 MB cap per job log to avoid memory issues


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------


def _get_env(name: str, required: bool = True) -> str:
    """Return the value of an environment variable.

    Args:
        name: Name of the environment variable.
        required: If ``True``, raise ``SystemExit`` when the variable is unset.

    Returns:
        The value of the variable, or an empty string if not required and unset.

    Raises:
        SystemExit: If the variable is required but not set.
    """
    value = os.environ.get(name, "")
    if required and not value:
        logger.error("Required environment variable %s is not set.", name)
        sys.exit(1)
    return value


def _build_headers(token: str) -> dict[str, str]:
    """Build HTTP headers for GitLab API requests.

    Args:
        token: GitLab personal access token or CI job token.

    Returns:
        Dictionary of HTTP headers.
    """
    return {
        "PRIVATE-TOKEN": token,
        "Accept": "application/json",
    }


def _default_since_time() -> str:
    """Return an ISO 8601 timestamp for the default lookback window.

    Returns:
        ISO 8601 formatted string for *DEFAULT_LOOKBACK_HOURS* ago (UTC).
    """
    dt = datetime.now(timezone.utc) - timedelta(hours=DEFAULT_LOOKBACK_HOURS)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _job_matches_service(job_name: str, service: str | None) -> bool:
    """Check whether a CI job name is related to the given service.

    Uses a loose matching strategy: the service name (or parts separated by
    hyphens) must appear in the job name. If no service is specified, all
    jobs match.

    Args:
        job_name: The name of the CI job.
        service: The affected service name, or ``None`` to match all.

    Returns:
        ``True`` if the job is related to the service.
    """
    if not service:
        return True

    job_lower = job_name.lower()
    service_lower = service.lower()

    # Direct substring match
    if service_lower in job_lower:
        return True

    # Match individual parts of a hyphenated service name (e.g., "payment-api"
    # matches job "deploy-payment" or "payment-integration-test")
    parts = service_lower.split("-")
    if any(part in job_lower for part in parts if len(part) > 2):
        return True

    return False


def _filter_log_lines_by_time(
    log_text: str,
    since_time: str | None,
    until_time: str | None,
) -> str:
    """Filter log lines to those within the given time window.

    Attempts to parse ISO 8601 timestamps at the beginning of each log line.
    Lines without a recognisable timestamp are kept if they appear between
    two in-range timestamped lines (context preservation).

    Args:
        log_text: Raw log text.
        since_time: ISO 8601 lower bound (inclusive). ``None`` means no lower bound.
        until_time: ISO 8601 upper bound (inclusive). ``None`` means no upper bound.

    Returns:
        Filtered log text containing only lines within the time window.
    """
    if not since_time and not until_time:
        return log_text

    # Pre-compile a pattern that matches common ISO 8601 prefixes in log lines
    ts_pattern = re.compile(
        r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})"
    )

    since_dt: datetime | None = None
    until_dt: datetime | None = None

    if since_time:
        try:
            since_dt = datetime.fromisoformat(since_time.replace("Z", "+00:00"))
        except ValueError:
            logger.warning("Could not parse since_time '%s'; skipping time filter.", since_time)
            return log_text

    if until_time:
        try:
            until_dt = datetime.fromisoformat(until_time.replace("Z", "+00:00"))
        except ValueError:
            logger.warning("Could not parse until_time '%s'; skipping time filter.", until_time)
            return log_text

    filtered_lines: list[str] = []
    in_range = False

    for line in log_text.splitlines():
        match = ts_pattern.match(line)
        if match:
            try:
                line_dt = datetime.fromisoformat(
                    match.group(1).replace(" ", "T")
                )
                # Assume UTC if no timezone info
                if line_dt.tzinfo is None:
                    line_dt = line_dt.replace(tzinfo=timezone.utc)

                if since_dt and line_dt < since_dt:
                    in_range = False
                    continue
                if until_dt and line_dt > until_dt:
                    in_range = False
                    continue
                in_range = True
            except ValueError:
                pass  # Keep line if timestamp parsing fails
        # Lines without timestamps are included if we are currently in range
        if in_range or not ts_pattern.match(line):
            filtered_lines.append(line)

    return "\n".join(filtered_lines)


# ---------------------------------------------------------------------------
# GitLab API interaction
# ---------------------------------------------------------------------------


def fetch_recent_pipeline_ids(
    api_url: str,
    project_id: str,
    token: str,
    *,
    count: int = DEFAULT_PIPELINE_COUNT,
) -> list[int]:
    """Fetch IDs of the most recent pipelines.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        token: Authentication token.
        count: Number of recent pipelines to return.

    Returns:
        List of pipeline IDs, most recent first.
    """
    headers = _build_headers(token)
    url = f"{api_url}/projects/{project_id}/pipelines"
    params: dict[str, Any] = {
        "per_page": count,
        "order_by": "id",
        "sort": "desc",
    }

    logger.info("Fetching %d most recent pipelines.", count)

    response = requests.get(url, headers=headers, params=params, timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()

    pipelines: list[dict[str, Any]] = response.json()
    pipeline_ids = [p["id"] for p in pipelines]
    logger.info("Found %d pipelines: %s", len(pipeline_ids), pipeline_ids)
    return pipeline_ids


def fetch_jobs_for_pipeline(
    api_url: str,
    project_id: str,
    token: str,
    pipeline_id: int,
) -> list[dict[str, Any]]:
    """Fetch all jobs for a given pipeline.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        token: Authentication token.
        pipeline_id: ID of the pipeline.

    Returns:
        List of job dictionaries.
    """
    headers = _build_headers(token)
    url = f"{api_url}/projects/{project_id}/pipelines/{pipeline_id}/jobs"
    params: dict[str, Any] = {"per_page": 100}

    response = requests.get(url, headers=headers, params=params, timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.json()


def fetch_job_log(
    api_url: str,
    project_id: str,
    token: str,
    job_id: int,
) -> str:
    """Fetch the raw log trace for a single CI job.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        token: Authentication token.
        job_id: ID of the job.

    Returns:
        Raw log text, truncated to *MAX_LOG_BYTES*.
    """
    headers = {
        "PRIVATE-TOKEN": token,
    }
    url = f"{api_url}/projects/{project_id}/jobs/{job_id}/trace"

    logger.debug("Fetching log for job %d", job_id)

    response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()

    log_text = response.text
    if len(log_text) > MAX_LOG_BYTES:
        logger.warning(
            "Job %d log truncated from %d to %d bytes.",
            job_id,
            len(log_text),
            MAX_LOG_BYTES,
        )
        log_text = log_text[:MAX_LOG_BYTES]

    return log_text


def fetch_logs(
    api_url: str,
    project_id: str,
    token: str,
    *,
    pipeline_ids: list[int] | None = None,
    service: str | None = None,
    since_time: str | None = None,
    until_time: str | None = None,
    pipeline_count: int = DEFAULT_PIPELINE_COUNT,
) -> list[dict[str, Any]]:
    """Fetch job logs from recent pipelines.

    If *pipeline_ids* is empty or ``None``, the most recent pipelines are
    discovered automatically. Jobs are filtered by *service* name when
    provided, and log lines are filtered to the given time window.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        token: Authentication token.
        pipeline_ids: Explicit list of pipeline IDs to fetch logs from.
        service: Affected service name for job filtering.
        since_time: ISO 8601 lower bound for log line filtering.
        until_time: ISO 8601 upper bound for log line filtering.
        pipeline_count: Number of pipelines to discover when *pipeline_ids* is empty.

    Returns:
        A list of job log dictionaries with keys ``job_id``, ``job_name``,
        ``pipeline_id``, ``status``, ``stage``, ``started_at``,
        ``finished_at``, and ``log`` (the raw or filtered log text).
    """
    if not pipeline_ids:
        pipeline_ids = fetch_recent_pipeline_ids(
            api_url, project_id, token, count=pipeline_count,
        )

    job_logs: list[dict[str, Any]] = []

    for pid in pipeline_ids:
        logger.info("Processing pipeline %d", pid)

        try:
            jobs = fetch_jobs_for_pipeline(api_url, project_id, token, pid)
        except requests.HTTPError as exc:
            logger.warning("Failed to fetch jobs for pipeline %d: %s", pid, exc)
            continue

        for job in jobs:
            job_name = job.get("name", "")
            job_id = job.get("id")
            job_status = job.get("status", "")

            # Skip jobs that have not produced logs
            if job_status in ("created", "pending", "manual", "skipped"):
                continue

            # Filter by service if specified
            if not _job_matches_service(job_name, service):
                continue

            try:
                raw_log = fetch_job_log(api_url, project_id, token, job_id)
            except requests.HTTPError as exc:
                logger.warning(
                    "Failed to fetch log for job %d (%s): %s",
                    job_id,
                    job_name,
                    exc,
                )
                continue

            # Apply time-window filter
            filtered_log = _filter_log_lines_by_time(raw_log, since_time, until_time)

            job_logs.append(
                {
                    "job_id": job_id,
                    "job_name": job_name,
                    "pipeline_id": pid,
                    "stage": job.get("stage", ""),
                    "status": job_status,
                    "started_at": job.get("started_at", ""),
                    "finished_at": job.get("finished_at", ""),
                    "log": filtered_log,
                }
            )

    logger.info("Collected logs from %d jobs across %d pipelines.", len(job_logs), len(pipeline_ids))
    return job_logs


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments.

    Args:
        argv: Argument list. Defaults to ``sys.argv[1:]``.

    Returns:
        Parsed arguments namespace.
    """
    parser = argparse.ArgumentParser(
        description="Fetch CI job logs from recent GitLab pipeline runs.",
    )
    parser.add_argument(
        "--pipeline-ids",
        nargs="*",
        type=int,
        default=None,
        help="Explicit pipeline IDs to fetch logs from. Discovers recent pipelines if omitted.",
    )
    parser.add_argument(
        "--service",
        default=None,
        help="Filter jobs by service name (loose substring match).",
    )
    parser.add_argument(
        "--since",
        dest="since_time",
        default=None,
        help="ISO 8601 lower bound for log line filtering.",
    )
    parser.add_argument(
        "--until",
        dest="until_time",
        default=None,
        help="ISO 8601 upper bound for log line filtering.",
    )
    parser.add_argument(
        "--pipeline-count",
        type=int,
        default=DEFAULT_PIPELINE_COUNT,
        help=f"Number of recent pipelines to discover (default: {DEFAULT_PIPELINE_COUNT}).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug-level logging.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Run the log fetcher and print results as JSON to stdout.

    Args:
        argv: Optional argument list for testing. Defaults to ``sys.argv[1:]``.
    """
    args = _parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )

    api_url = _get_env("CI_API_V4_URL")
    project_id = _get_env("CI_PROJECT_ID")
    token = _get_env("GITLAB_TOKEN")

    try:
        job_logs = fetch_logs(
            api_url,
            project_id,
            token,
            pipeline_ids=args.pipeline_ids,
            service=args.service,
            since_time=args.since_time,
            until_time=args.until_time,
            pipeline_count=args.pipeline_count,
        )
        output = {
            "job_logs": job_logs,
            "metadata": {
                "count": len(job_logs),
                "service_filter": args.service,
                "since": args.since_time,
                "until": args.until_time,
                "fetched_at": datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            },
        }
        json.dump(output, sys.stdout, indent=2)
        sys.stdout.write("\n")
    except requests.HTTPError as exc:
        logger.error("GitLab API request failed: %s", exc)
        error_output = {
            "error": str(exc),
            "job_logs": [],
            "metadata": {
                "count": 0,
                "service_filter": args.service,
            },
        }
        json.dump(error_output, sys.stdout, indent=2)
        sys.stdout.write("\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
