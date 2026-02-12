"""Create a revert merge request for a suspect commit via the GitLab API.

This script creates a revert branch from the project's default branch, reverts
the suspect commit on that branch using the GitLab Commits API, and opens a
merge request with a structured description including the RCA summary, test
status placeholder, and rollout plan.  All operations use the GitLab REST API
-- no local git commands are executed.

Environment variables:
    CI_API_V4_URL   -- Base URL of the GitLab API v4 (e.g., https://gitlab.com/api/v4).
    CI_PROJECT_ID   -- Numeric ID of the GitLab project.
    GITLAB_TOKEN    -- Personal access token or CI job token with ``api`` scope.

Usage:
    python create_revert.py --commit-sha abc123def456 \
        --incident-id 42 \
        --rca-text "Root cause analysis report text..."
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import textwrap
from typing import Any

import requests

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 30
DEFAULT_TARGET_BRANCH = "main"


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


def _api_request(
    method: str,
    url: str,
    headers: dict[str, str],
    *,
    json_body: dict[str, Any] | None = None,
    description: str = "API request",
) -> dict[str, Any]:
    """Execute an HTTP request against the GitLab API and return the JSON response.

    Args:
        method: HTTP method (GET, POST, PUT, etc.).
        url: Full request URL.
        headers: HTTP headers including authentication.
        json_body: Optional JSON request body.
        description: Human-readable description for log messages.

    Returns:
        Parsed JSON response body.

    Raises:
        requests.HTTPError: On non-2xx responses from the GitLab API.
    """
    logger.debug("%s: %s %s", description, method, url)

    response = requests.request(
        method,
        url,
        headers=headers,
        json=json_body,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )

    if not response.ok:
        logger.error(
            "%s failed (HTTP %d): %s",
            description,
            response.status_code,
            response.text[:500],
        )
        response.raise_for_status()

    return response.json()


# ---------------------------------------------------------------------------
# GitLab API operations
# ---------------------------------------------------------------------------


def get_default_branch(
    api_url: str,
    project_id: str,
    headers: dict[str, str],
) -> str:
    """Retrieve the project's default branch name.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        headers: HTTP headers including authentication.

    Returns:
        The default branch name (e.g., ``main`` or ``master``).
    """
    url = f"{api_url}/projects/{project_id}"
    project = _api_request("GET", url, headers, description="Fetch project metadata")
    default_branch = project.get("default_branch", DEFAULT_TARGET_BRANCH)
    logger.info("Default branch: %s", default_branch)
    return default_branch


def create_branch(
    api_url: str,
    project_id: str,
    headers: dict[str, str],
    *,
    branch_name: str,
    ref: str,
) -> dict[str, Any]:
    """Create a new branch via the GitLab Branches API.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        headers: HTTP headers including authentication.
        branch_name: Name of the branch to create.
        ref: Source ref (branch name or SHA) to branch from.

    Returns:
        GitLab branch object from the API response.

    Raises:
        requests.HTTPError: On API failure (e.g., branch already exists).
    """
    url = f"{api_url}/projects/{project_id}/repository/branches"
    body = {
        "branch": branch_name,
        "ref": ref,
    }
    result = _api_request(
        "POST", url, headers,
        json_body=body,
        description=f"Create branch '{branch_name}' from '{ref}'",
    )
    logger.info("Branch created: %s", branch_name)
    return result


def revert_commit_via_api(
    api_url: str,
    project_id: str,
    headers: dict[str, str],
    *,
    commit_sha: str,
    branch_name: str,
) -> dict[str, Any]:
    """Revert a commit on a branch using the GitLab Commits API.

    This uses the ``POST /projects/:id/repository/commits/:sha/revert``
    endpoint to create a revert commit server-side without local git.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        headers: HTTP headers including authentication.
        commit_sha: Full SHA of the commit to revert.
        branch_name: Branch on which to create the revert commit.

    Returns:
        GitLab commit object for the newly created revert commit.

    Raises:
        requests.HTTPError: On API failure (e.g., merge conflict).
    """
    url = f"{api_url}/projects/{project_id}/repository/commits/{commit_sha}/revert"
    body = {
        "branch": branch_name,
    }
    result = _api_request(
        "POST", url, headers,
        json_body=body,
        description=f"Revert commit {commit_sha[:8]} on branch '{branch_name}'",
    )
    logger.info(
        "Commit %s reverted on branch %s (revert SHA: %s)",
        commit_sha[:8],
        branch_name,
        result.get("id", "unknown")[:8],
    )
    return result


def create_merge_request(
    api_url: str,
    project_id: str,
    headers: dict[str, str],
    *,
    source_branch: str,
    target_branch: str,
    title: str,
    description: str,
    labels: list[str] | None = None,
    remove_source_branch: bool = True,
) -> dict[str, Any]:
    """Create a merge request via the GitLab Merge Requests API.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        headers: HTTP headers including authentication.
        source_branch: Branch containing the revert commit.
        target_branch: Branch to merge into (typically the default branch).
        title: Merge request title.
        description: Merge request description in Markdown.
        labels: Optional list of labels to apply.
        remove_source_branch: Whether to delete the source branch after merge.

    Returns:
        GitLab merge request object from the API response.

    Raises:
        requests.HTTPError: On API failure.
    """
    url = f"{api_url}/projects/{project_id}/merge_requests"
    body: dict[str, Any] = {
        "source_branch": source_branch,
        "target_branch": target_branch,
        "title": title,
        "description": description,
        "remove_source_branch": remove_source_branch,
    }
    if labels:
        body["labels"] = ",".join(labels)

    result = _api_request(
        "POST", url, headers,
        json_body=body,
        description=f"Create MR: '{title}'",
    )
    logger.info(
        "Merge request created: %s (IID %s)",
        result.get("web_url", "unknown"),
        result.get("iid", "unknown"),
    )
    return result


# ---------------------------------------------------------------------------
# MR description builder
# ---------------------------------------------------------------------------


def build_mr_description(
    commit_sha: str,
    incident_id: str,
    rca_text: str,
) -> str:
    """Build the Markdown description for the revert merge request.

    Args:
        commit_sha: Full SHA of the suspect commit being reverted.
        incident_id: IID of the incident tracking issue.
        rca_text: Markdown-formatted RCA summary.

    Returns:
        Formatted Markdown string for the MR description body.
    """
    return textwrap.dedent(f"""\
        ## Revert of Suspect Commit

        | Parameter | Value |
        |-----------|-------|
        | **Reverted Commit** | `{commit_sha[:8]}` (`{commit_sha}`) |
        | **Incident** | #{incident_id} |
        | **Created By** | Fix Proposer agent v1.0.0 |

        ---

        ## Root Cause Analysis

        <details>
        <summary>Expand RCA Report</summary>

        {rca_text}

        </details>

        ---

        ## CI Validation

        Pipeline results will be posted to incident #{incident_id} once CI
        completes on this branch.

        ---

        ## Rollout Plan

        1. **CI Validation** -- Automated pipeline runs on this branch.
        2. **Review** -- On-call engineer reviews the revert diff and CI results.
        3. **Merge** -- Merge to default branch after approval.
        4. **Deploy** -- Standard deployment pipeline promotes the revert through
           staging and production environments.
        5. **Verify** -- Monitor service metrics for 15 minutes post-deploy to
           confirm the incident is resolved.
        6. **Follow-up** -- Schedule a post-incident review and plan a proper
           long-term fix if the reverted change carried intentional improvements.

        ---

        ## Related

        - Incident issue: #{incident_id}
        - Reverted commit: `{commit_sha}`

        /label ~"incident:fix" ~"auto-revert"
        /milestone %"Incident Response"
    """)


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------


def create_revert_pipeline(
    api_url: str,
    project_id: str,
    token: str,
    *,
    commit_sha: str,
    incident_id: str,
    rca_text: str,
) -> dict[str, Any]:
    """Execute the full revert pipeline: create branch, revert, open MR.

    Args:
        api_url: GitLab API v4 base URL.
        project_id: Numeric project ID.
        token: GitLab authentication token.
        commit_sha: Full SHA of the suspect commit to revert.
        incident_id: IID of the incident tracking issue.
        rca_text: Markdown-formatted RCA summary for the MR description.

    Returns:
        Dictionary containing ``branch_name``, ``merge_request_url``, and
        ``merge_request_iid``.

    Raises:
        requests.HTTPError: On any GitLab API failure.
    """
    headers = _build_headers(token)

    # 1. Determine the default branch.
    default_branch = get_default_branch(api_url, project_id, headers)

    # 2. Create the revert branch.
    branch_name = f"revert-{commit_sha[:8]}-incident-{incident_id}"
    create_branch(
        api_url,
        project_id,
        headers,
        branch_name=branch_name,
        ref=default_branch,
    )

    # 3. Revert the commit on the new branch.
    revert_commit_via_api(
        api_url,
        project_id,
        headers,
        commit_sha=commit_sha,
        branch_name=branch_name,
    )

    # 4. Build the MR description.
    mr_description = build_mr_description(commit_sha, incident_id, rca_text)

    # 5. Create the merge request.
    mr_title = (
        f"Revert \"{commit_sha[:8]}\" -- "
        f"Incident #{incident_id} auto-remediation"
    )
    mr = create_merge_request(
        api_url,
        project_id,
        headers,
        source_branch=branch_name,
        target_branch=default_branch,
        title=mr_title,
        description=mr_description,
        labels=["incident:fix", "auto-revert", f"incident:{incident_id}"],
    )

    return {
        "branch_name": branch_name,
        "merge_request_url": mr.get("web_url", ""),
        "merge_request_iid": str(mr.get("iid", "")),
    }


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
            "Create a revert branch and merge request for a suspect commit "
            "via the GitLab API."
        ),
    )
    parser.add_argument(
        "--commit-sha",
        required=True,
        dest="commit_sha",
        help="Full SHA of the commit to revert.",
    )
    parser.add_argument(
        "--incident-id",
        required=True,
        dest="incident_id",
        help="IID of the incident tracking issue.",
    )
    parser.add_argument(
        "--rca-text",
        required=True,
        dest="rca_text",
        help=(
            "Markdown-formatted RCA summary to embed in the MR description. "
            "Pass '-' to read from stdin."
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug-level logging.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Run the revert pipeline and print results as JSON to stdout.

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

    # Support reading RCA text from stdin.
    rca_text = args.rca_text
    if rca_text == "-":
        rca_text = sys.stdin.read()

    try:
        result = create_revert_pipeline(
            api_url,
            project_id,
            token,
            commit_sha=args.commit_sha,
            incident_id=args.incident_id,
            rca_text=rca_text,
        )
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
    except requests.HTTPError as exc:
        logger.error("Revert pipeline failed: %s", exc)
        error_output = {
            "error": str(exc),
            "branch_name": "",
            "merge_request_url": "",
            "merge_request_iid": "",
        }
        json.dump(error_output, sys.stdout, indent=2)
        sys.stdout.write("\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
