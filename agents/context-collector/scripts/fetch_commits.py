"""Fetch recent commits with diffs from the GitLab API.

This script retrieves the most recent commits on a given branch from a GitLab
project, including full diff statistics and patch content for each commit. It is
designed to be called by the Context Collector agent as part of the incident
investigation workflow.

Environment variables:
    CI_API_V4_URL   -- Base URL of the GitLab API v4 (e.g., https://gitlab.com/api/v4).
    CI_PROJECT_ID   -- Numeric ID of the GitLab project.
    GITLAB_TOKEN    -- Personal access token or CI job token with ``read_api`` scope.

Usage:
    python fetch_commits.py --since "2024-01-15T10:00:00Z" --count 10 --branch main
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

DEFAULT_COMMIT_COUNT = 10
DEFAULT_BRANCH = "main"
DEFAULT_LOOKBACK_HOURS = 24
REQUEST_TIMEOUT_SECONDS = 30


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


# ---------------------------------------------------------------------------
# GitLab API interaction
# ---------------------------------------------------------------------------


def fetch_commits(
    api_url: str,
    project_id: str,
    token: str,
    *,
    since: str | None = None,
    count: int = DEFAULT_COMMIT_COUNT,
    branch: str = DEFAULT_BRANCH,
) -> list[dict[str, Any]]:
    """Fetch recent commits from the GitLab API.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        token: Authentication token.
        since: ISO 8601 timestamp; only commits after this time are returned.
        count: Maximum number of commits to retrieve.
        branch: Git ref (branch or tag) to list commits from.

    Returns:
        A list of commit dictionaries, each augmented with a ``diff`` key
        containing the commit's patch content.

    Raises:
        requests.HTTPError: On non-2xx responses from the GitLab API.
    """
    if since is None:
        since = _default_since_time()

    headers = _build_headers(token)
    commits_url = f"{api_url}/projects/{project_id}/repository/commits"

    params: dict[str, Any] = {
        "ref_name": branch,
        "since": since,
        "per_page": min(count, 100),
        "with_stats": True,
    }

    logger.info(
        "Fetching up to %d commits on branch '%s' since %s",
        count,
        branch,
        since,
    )

    response = requests.get(
        commits_url,
        headers=headers,
        params=params,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()

    commits: list[dict[str, Any]] = response.json()[:count]
    logger.info("Retrieved %d commits.", len(commits))

    # Enrich each commit with its diff
    enriched: list[dict[str, Any]] = []
    for commit in commits:
        sha = commit.get("id", "")
        diff = _fetch_commit_diff(api_url, project_id, token, sha)
        enriched.append(
            {
                "sha": sha,
                "short_id": commit.get("short_id", ""),
                "title": commit.get("title", ""),
                "message": commit.get("message", ""),
                "author_name": commit.get("author_name", ""),
                "author_email": commit.get("author_email", ""),
                "created_at": commit.get("created_at", ""),
                "stats": commit.get("stats", {}),
                "web_url": commit.get("web_url", ""),
                "diff": diff,
            }
        )

    return enriched


def _fetch_commit_diff(
    api_url: str,
    project_id: str,
    token: str,
    sha: str,
) -> list[dict[str, Any]]:
    """Fetch the diff for a single commit.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        token: Authentication token.
        sha: Full commit SHA.

    Returns:
        A list of diff entry dictionaries, each containing ``old_path``,
        ``new_path``, ``new_file``, ``renamed_file``, ``deleted_file``,
        and ``diff`` (the patch text).
    """
    headers = _build_headers(token)
    diff_url = f"{api_url}/projects/{project_id}/repository/commits/{sha}/diff"

    logger.debug("Fetching diff for commit %s", sha[:8])

    try:
        response = requests.get(
            diff_url,
            headers=headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        logger.warning("Failed to fetch diff for commit %s: %s", sha[:8], exc)
        return []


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
        description="Fetch recent GitLab commits with diffs for incident investigation.",
    )
    parser.add_argument(
        "--since",
        dest="since_time",
        default=None,
        help=(
            "ISO 8601 timestamp; only commits after this time are returned. "
            f"Defaults to {DEFAULT_LOOKBACK_HOURS} hours ago."
        ),
    )
    parser.add_argument(
        "--count",
        type=int,
        default=DEFAULT_COMMIT_COUNT,
        help=f"Maximum number of commits to retrieve (default: {DEFAULT_COMMIT_COUNT}).",
    )
    parser.add_argument(
        "--branch",
        default=DEFAULT_BRANCH,
        help=f"Branch to fetch commits from (default: {DEFAULT_BRANCH}).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug-level logging.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Run the commit fetcher and print results as JSON to stdout.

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
        commits = fetch_commits(
            api_url,
            project_id,
            token,
            since=args.since_time,
            count=args.count,
            branch=args.branch,
        )
        output = {
            "commits": commits,
            "metadata": {
                "count": len(commits),
                "branch": args.branch,
                "since": args.since_time or _default_since_time(),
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
            "commits": [],
            "metadata": {
                "count": 0,
                "branch": args.branch,
                "since": args.since_time or _default_since_time(),
            },
        }
        json.dump(error_output, sys.stdout, indent=2)
        sys.stdout.write("\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
