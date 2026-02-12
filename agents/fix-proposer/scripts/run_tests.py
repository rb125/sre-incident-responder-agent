"""Trigger a CI pipeline on a branch and monitor it until completion.

This script creates a new pipeline on the specified branch via the GitLab
Pipelines API, then polls for completion with a configurable timeout. It
returns structured results including overall status, individual job outcomes,
failure details, and total duration.

Environment variables:
    CI_API_V4_URL   -- Base URL of the GitLab API v4 (e.g., https://gitlab.com/api/v4).
    CI_PROJECT_ID   -- Numeric ID of the GitLab project.
    GITLAB_TOKEN    -- Personal access token or CI job token with ``api`` scope.

Usage:
    python run_tests.py --branch revert-abc123-incident-42
    python run_tests.py --branch revert-abc123-incident-42 --timeout 600 --poll-interval 15
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from typing import Any

import requests

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 30
DEFAULT_PIPELINE_TIMEOUT_SECONDS = 600
DEFAULT_POLL_INTERVAL_SECONDS = 10

# Pipeline states that indicate the pipeline is still running.
ACTIVE_STATES = frozenset({
    "created",
    "waiting_for_resource",
    "preparing",
    "pending",
    "running",
    "scheduled",
})

# Pipeline states that indicate terminal success.
SUCCESS_STATES = frozenset({"success"})

# Pipeline states that indicate terminal failure.
FAILURE_STATES = frozenset({
    "failed",
    "canceled",
    "skipped",
})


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
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


# ---------------------------------------------------------------------------
# GitLab API operations
# ---------------------------------------------------------------------------


def trigger_pipeline(
    api_url: str,
    project_id: str,
    headers: dict[str, str],
    *,
    branch_name: str,
) -> dict[str, Any]:
    """Trigger a new CI pipeline on the specified branch.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        headers: HTTP headers including authentication.
        branch_name: The branch to run the pipeline on.

    Returns:
        GitLab pipeline object from the API response.

    Raises:
        requests.HTTPError: On non-2xx responses from the GitLab API.
    """
    url = f"{api_url}/projects/{project_id}/pipeline"
    body = {"ref": branch_name}

    logger.info("Triggering pipeline on branch '%s'", branch_name)

    response = requests.post(
        url,
        headers=headers,
        json=body,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )

    if not response.ok:
        logger.error(
            "Failed to trigger pipeline (HTTP %d): %s",
            response.status_code,
            response.text[:500],
        )
        response.raise_for_status()

    pipeline = response.json()
    logger.info(
        "Pipeline triggered: ID %s, URL %s",
        pipeline.get("id", "unknown"),
        pipeline.get("web_url", "unknown"),
    )
    return pipeline


def get_pipeline_status(
    api_url: str,
    project_id: str,
    headers: dict[str, str],
    *,
    pipeline_id: int,
) -> dict[str, Any]:
    """Fetch the current status of a pipeline.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        headers: HTTP headers including authentication.
        pipeline_id: ID of the pipeline to query.

    Returns:
        GitLab pipeline object with current status.

    Raises:
        requests.HTTPError: On non-2xx responses from the GitLab API.
    """
    url = f"{api_url}/projects/{project_id}/pipelines/{pipeline_id}"

    response = requests.get(
        url,
        headers=headers,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def get_pipeline_jobs(
    api_url: str,
    project_id: str,
    headers: dict[str, str],
    *,
    pipeline_id: int,
) -> list[dict[str, Any]]:
    """Fetch all jobs belonging to a pipeline.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        headers: HTTP headers including authentication.
        pipeline_id: ID of the pipeline whose jobs to retrieve.

    Returns:
        List of GitLab job objects.

    Raises:
        requests.HTTPError: On non-2xx responses from the GitLab API.
    """
    url = f"{api_url}/projects/{project_id}/pipelines/{pipeline_id}/jobs"
    params: dict[str, Any] = {"per_page": 100}

    response = requests.get(
        url,
        headers=headers,
        params=params,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def get_failed_jobs(
    api_url: str,
    project_id: str,
    headers: dict[str, str],
    *,
    pipeline_id: int,
) -> list[dict[str, Any]]:
    """Retrieve details for all failed jobs in a pipeline.

    For each failed job, fetches the job trace (log output) and builds a
    structured failure record.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        headers: HTTP headers including authentication.
        pipeline_id: ID of the pipeline to inspect.

    Returns:
        List of failure detail dictionaries, each containing ``name``,
        ``stage``, ``status``, ``duration``, ``failure_reason``, ``web_url``,
        and ``trace_tail`` (last 2000 characters of the job log).
    """
    jobs = get_pipeline_jobs(api_url, project_id, headers, pipeline_id=pipeline_id)

    failed: list[dict[str, Any]] = []
    for job in jobs:
        if job.get("status") != "failed":
            continue

        job_id = job.get("id")
        trace_tail = ""
        if job_id:
            trace_tail = _fetch_job_trace_tail(
                api_url, project_id, headers, job_id=job_id,
            )

        failed.append({
            "name": job.get("name", "unknown"),
            "stage": job.get("stage", "unknown"),
            "status": job.get("status", "failed"),
            "duration": job.get("duration"),
            "failure_reason": job.get("failure_reason", "unknown_failure"),
            "web_url": job.get("web_url", ""),
            "trace_tail": trace_tail,
        })

    return failed


def _fetch_job_trace_tail(
    api_url: str,
    project_id: str,
    headers: dict[str, str],
    *,
    job_id: int,
    tail_chars: int = 2000,
) -> str:
    """Fetch the tail of a job's trace log.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        headers: HTTP headers including authentication.
        job_id: ID of the job whose trace to fetch.
        tail_chars: Number of characters to return from the end of the trace.

    Returns:
        The last ``tail_chars`` characters of the job log, or an empty string
        on failure.
    """
    url = f"{api_url}/projects/{project_id}/jobs/{job_id}/trace"

    try:
        response = requests.get(
            url,
            headers=headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        trace = response.text
        if len(trace) > tail_chars:
            return trace[-tail_chars:]
        return trace
    except requests.RequestException as exc:
        logger.warning("Failed to fetch trace for job %s: %s", job_id, exc)
        return ""


# ---------------------------------------------------------------------------
# Pipeline monitoring
# ---------------------------------------------------------------------------


def wait_for_pipeline(
    api_url: str,
    project_id: str,
    headers: dict[str, str],
    *,
    pipeline_id: int,
    timeout_seconds: int = DEFAULT_PIPELINE_TIMEOUT_SECONDS,
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS,
) -> dict[str, Any]:
    """Poll a pipeline until it reaches a terminal state or times out.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        headers: HTTP headers including authentication.
        pipeline_id: ID of the pipeline to monitor.
        timeout_seconds: Maximum seconds to wait before declaring timeout.
        poll_interval_seconds: Seconds between status checks.

    Returns:
        The final pipeline object from the GitLab API once a terminal state
        is reached, or the last observed state on timeout.
    """
    logger.info(
        "Waiting for pipeline %d (timeout=%ds, interval=%ds)",
        pipeline_id,
        timeout_seconds,
        poll_interval_seconds,
    )

    start_time = time.monotonic()
    last_status = "unknown"

    while True:
        elapsed = time.monotonic() - start_time
        if elapsed >= timeout_seconds:
            logger.warning(
                "Pipeline %d timed out after %ds (last status: %s)",
                pipeline_id,
                int(elapsed),
                last_status,
            )
            return {
                "id": pipeline_id,
                "status": last_status,
                "timed_out": True,
            }

        try:
            pipeline = get_pipeline_status(
                api_url, project_id, headers, pipeline_id=pipeline_id,
            )
        except requests.RequestException as exc:
            logger.warning(
                "Failed to fetch pipeline status (will retry): %s", exc,
            )
            time.sleep(poll_interval_seconds)
            continue

        current_status = pipeline.get("status", "unknown")
        if current_status != last_status:
            logger.info(
                "Pipeline %d status: %s (%.0fs elapsed)",
                pipeline_id,
                current_status,
                elapsed,
            )
            last_status = current_status

        if current_status in SUCCESS_STATES or current_status in FAILURE_STATES:
            pipeline["timed_out"] = False
            return pipeline

        time.sleep(poll_interval_seconds)


# ---------------------------------------------------------------------------
# Result builder
# ---------------------------------------------------------------------------


def build_results(
    api_url: str,
    project_id: str,
    headers: dict[str, str],
    *,
    pipeline: dict[str, Any],
) -> dict[str, Any]:
    """Build structured results from a completed pipeline.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        headers: HTTP headers including authentication.
        pipeline: The final pipeline object (from ``wait_for_pipeline``).

    Returns:
        Dictionary with ``status``, ``pipeline_url``, ``duration_seconds``,
        ``jobs``, and ``failed_jobs``.
    """
    pipeline_id = pipeline.get("id", 0)
    raw_status = pipeline.get("status", "unknown")
    timed_out = pipeline.get("timed_out", False)

    # Map GitLab status to our simplified enum.
    if timed_out:
        status = "timeout"
    elif raw_status in SUCCESS_STATES:
        status = "passed"
    elif raw_status in FAILURE_STATES:
        status = "failed"
    else:
        status = "error"

    # Fetch job details.
    jobs: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    try:
        all_jobs = get_pipeline_jobs(
            api_url, project_id, headers, pipeline_id=pipeline_id,
        )
        jobs = [
            {
                "name": j.get("name", "unknown"),
                "stage": j.get("stage", "unknown"),
                "status": j.get("status", "unknown"),
                "duration": j.get("duration"),
                "web_url": j.get("web_url", ""),
            }
            for j in all_jobs
        ]

        if status == "failed":
            failed = get_failed_jobs(
                api_url, project_id, headers, pipeline_id=pipeline_id,
            )
    except requests.RequestException as exc:
        logger.warning("Failed to fetch job details: %s", exc)

    return {
        "status": status,
        "pipeline_url": pipeline.get("web_url", ""),
        "pipeline_id": pipeline_id,
        "duration_seconds": pipeline.get("duration") or 0,
        "jobs": jobs,
        "failed_jobs": failed,
        "metadata": {
            "gitlab_status": raw_status,
            "timed_out": timed_out,
            "total_jobs": len(jobs),
            "failed_job_count": len(failed),
        },
    }


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------


def run_test_pipeline(
    api_url: str,
    project_id: str,
    token: str,
    *,
    branch_name: str,
    timeout_seconds: int = DEFAULT_PIPELINE_TIMEOUT_SECONDS,
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS,
) -> dict[str, Any]:
    """Trigger a CI pipeline, wait for completion, and return results.

    This is the top-level orchestration function that combines triggering,
    polling, and result building.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        token: GitLab authentication token.
        branch_name: Branch to run the pipeline on.
        timeout_seconds: Maximum seconds to wait for pipeline completion.
        poll_interval_seconds: Seconds between pipeline status checks.

    Returns:
        Structured results dictionary with status, jobs, and failure details.

    Raises:
        requests.HTTPError: If pipeline creation fails.
    """
    headers = _build_headers(token)

    # 1. Trigger the pipeline.
    pipeline = trigger_pipeline(
        api_url, project_id, headers, branch_name=branch_name,
    )
    pipeline_id = pipeline.get("id")
    if not pipeline_id:
        logger.error("Pipeline creation returned no ID: %s", pipeline)
        return {
            "status": "error",
            "pipeline_url": "",
            "pipeline_id": 0,
            "duration_seconds": 0,
            "jobs": [],
            "failed_jobs": [],
            "metadata": {
                "gitlab_status": "unknown",
                "timed_out": False,
                "total_jobs": 0,
                "failed_job_count": 0,
                "error": "Pipeline creation returned no ID.",
            },
        }

    # 2. Wait for the pipeline to finish.
    final_pipeline = wait_for_pipeline(
        api_url,
        project_id,
        headers,
        pipeline_id=pipeline_id,
        timeout_seconds=timeout_seconds,
        poll_interval_seconds=poll_interval_seconds,
    )

    # 3. Build and return structured results.
    return build_results(api_url, project_id, headers, pipeline=final_pipeline)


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
        description=(
            "Trigger a CI pipeline on a branch and monitor it until "
            "completion."
        ),
    )
    parser.add_argument(
        "--branch",
        required=True,
        dest="branch_name",
        help="Branch to trigger the pipeline on.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_PIPELINE_TIMEOUT_SECONDS,
        dest="timeout_seconds",
        help=(
            "Maximum seconds to wait for the pipeline to complete "
            f"(default: {DEFAULT_PIPELINE_TIMEOUT_SECONDS})."
        ),
    )
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=DEFAULT_POLL_INTERVAL_SECONDS,
        dest="poll_interval_seconds",
        help=(
            "Seconds between pipeline status checks "
            f"(default: {DEFAULT_POLL_INTERVAL_SECONDS})."
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug-level logging.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Run the test pipeline and print results as JSON to stdout.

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
        result = run_test_pipeline(
            api_url,
            project_id,
            token,
            branch_name=args.branch_name,
            timeout_seconds=args.timeout_seconds,
            poll_interval_seconds=args.poll_interval_seconds,
        )
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")

        # Exit with non-zero if the pipeline did not pass.
        if result.get("status") != "passed":
            sys.exit(1)

    except requests.HTTPError as exc:
        logger.error("Pipeline execution failed: %s", exc)
        error_output = {
            "status": "error",
            "error": str(exc),
            "pipeline_url": "",
            "pipeline_id": 0,
            "duration_seconds": 0,
            "jobs": [],
            "failed_jobs": [],
        }
        json.dump(error_output, sys.stdout, indent=2)
        sys.stdout.write("\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
