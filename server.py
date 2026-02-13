#!/usr/bin/env python3
"""Webhook receiver server for the SRE Incident Responder agent.

Listens for incoming alert payloads on ``/webhook`` and orchestrates the
full incident response pipeline:

  1. Validate the alert (severity, required fields, duplicates).
  2. Create a GitLab incident issue.
  3. Collect context (recent commits, CI job logs).
  4. Run root-cause analysis (commit risk scoring + error correlation).
  5. Post the RCA report as a comment on the incident issue.
  6. If confidence is high enough, create a revert merge request.

Environment variables:
    CI_API_V4_URL   -- GitLab API v4 base URL (default: https://gitlab.com/api/v4).
    CI_PROJECT_ID   -- Numeric GitLab project ID.
    GITLAB_TOKEN    -- Personal access token with ``api`` scope.
    SERVER_PORT     -- Port to listen on (default: 8080).

Usage:
    python server.py
    SERVER_PORT=9090 python server.py
"""

from __future__ import annotations

import json
import logging
import os
import sys
import textwrap
import threading
from datetime import datetime, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import Any

import requests

# ---------------------------------------------------------------------------
# Add agent script directories to sys.path so we can import them directly.
# ---------------------------------------------------------------------------

_ROOT = os.path.dirname(os.path.abspath(__file__))

sys.path.insert(0, os.path.join(_ROOT, "agents", "alert-orchestrator", "tests"))
sys.path.insert(0, os.path.join(_ROOT, "agents", "context-collector", "scripts"))
sys.path.insert(0, os.path.join(_ROOT, "agents", "root-cause-analyzer", "scripts"))
sys.path.insert(0, os.path.join(_ROOT, "agents", "fix-proposer", "scripts"))

from test_alert_validation import validate_alert_payload, detect_duplicate  # noqa: E402
from fetch_commits import fetch_commits  # noqa: E402
from fetch_logs import fetch_logs  # noqa: E402
from parse_logs import parse_log_text  # noqa: E402
from commit_risk_scorer import score_all_commits  # noqa: E402
from error_correlator import correlate_all  # noqa: E402
from create_revert import create_revert_pipeline  # noqa: E402
from llm_analyzer import analyze_with_llm, build_enhanced_rca_report  # noqa: E402
from llm_hotfix import suggest_hotfix, format_hotfix_comment  # noqa: E402

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("sre-server")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

API_URL = os.environ.get("CI_API_V4_URL", "https://gitlab.com/api/v4")
PROJECT_ID = os.environ.get("CI_PROJECT_ID", "")
TOKEN = os.environ.get("GITLAB_TOKEN", "")
SERVER_PORT = int(os.environ.get("SERVER_PORT", "8080"))
REQUEST_TIMEOUT = 30


# ---------------------------------------------------------------------------
# GitLab helpers
# ---------------------------------------------------------------------------

def _gitlab_headers() -> dict[str, str]:
    return {
        "PRIVATE-TOKEN": TOKEN,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def fetch_recent_incidents() -> list[dict[str, Any]]:
    """Fetch recent incident issues from GitLab for duplicate detection."""
    url = (
        f"{API_URL}/projects/{PROJECT_ID}/issues"
        f"?labels=incident:active,incident:investigating"
        f"&state=opened&per_page=20&order_by=created_at&sort=desc"
    )
    try:
        resp = requests.get(url, headers=_gitlab_headers(), timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        return resp.json()
    except requests.RequestException as exc:
        logger.warning("Failed to fetch recent incidents: %s", exc)
        return []


def create_incident_issue(
    severity: str,
    service: str,
    payload: dict[str, Any],
    validation: dict[str, Any],
) -> dict[str, Any]:
    """Create a GitLab issue to track the incident."""
    message = payload.get("alert", {}).get("annotations", {}).get("summary", "")
    if not message:
        message = payload.get("alert", {}).get("name", "Incident detected")
    timestamp = payload.get("timestamp", datetime.now(timezone.utc).isoformat())
    source = payload.get("source", "unknown")
    metrics = payload.get("metrics", {})

    title = f"[{severity.upper()}] {service} - {message[:80]}"
    description = textwrap.dedent(f"""\
        ## Incident Report

        | Field | Value |
        |-------|-------|
        | **Severity** | {severity.upper()} |
        | **Service** | {service} |
        | **Detected at** | {timestamp} |
        | **Source** | {source} |
        | **Incident ID** | {payload.get('incident_id', 'N/A')} |

        ### Alert Message
        {message}

        ### Metrics at Alert Time
        ```json
        {json.dumps(metrics, indent=2)}
        ```

        ---
        _This incident was created automatically by the SRE Incident Responder agent._
    """)

    url = f"{API_URL}/projects/{PROJECT_ID}/issues"
    body = {
        "title": title,
        "description": description,
        "labels": ",".join([
            "incident",
            "incident:active",
            f"severity:{severity}",
            f"service:{service}",
            "agent:alert-orchestrator",
        ]),
    }

    resp = requests.post(
        url, headers=_gitlab_headers(), json=body, timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    issue = resp.json()
    logger.info("Issue created: %s (IID %s)", issue.get("web_url"), issue.get("iid"))
    return issue


def post_issue_comment(issue_iid: int, body: str) -> None:
    """Post a comment (note) on a GitLab issue."""
    url = f"{API_URL}/projects/{PROJECT_ID}/issues/{issue_iid}/notes"
    resp = requests.post(
        url,
        headers=_gitlab_headers(),
        json={"body": body},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    logger.info("Comment posted on issue #%d", issue_iid)


# ---------------------------------------------------------------------------
# RCA report builder
# ---------------------------------------------------------------------------

def build_rca_report(
    scored: dict[str, Any],
    correlations: dict[str, Any],
    errors: list[dict[str, Any]],
) -> str:
    """Build a Markdown RCA report from scoring and correlation results."""
    top = scored.get("top_suspect", {})
    lines = [
        "## Root Cause Analysis Report",
        "",
        "### Top Suspect Commit",
        "",
    ]

    if top:
        lines += [
            f"| Field | Value |",
            f"|-------|-------|",
            f"| **SHA** | `{top.get('sha', top.get('short_id', 'N/A'))}` |",
            f"| **Title** | {top.get('title', 'N/A')} |",
            f"| **Author** | {top.get('author_name', 'N/A')} |",
            f"| **Risk Score** | {top.get('risk_score', 0)}/100 |",
            "",
        ]
        factor_scores = top.get("factor_scores", {})
        if factor_scores:
            lines += [
                "### Risk Factor Breakdown",
                "",
                "| Factor | Score |",
                "|--------|-------|",
                f"| Temporal Proximity | {factor_scores.get('temporal_proximity', 0)}/40 |",
                f"| Code-Error Correlation | {factor_scores.get('code_error_correlation', 0)}/30 |",
                f"| Risk Patterns | {factor_scores.get('risk_patterns', 0)}/15 |",
                f"| Risky Files | {factor_scores.get('risky_files', 0)}/15 |",
                "",
            ]
        risk_flags = top.get("risk_flags", [])
        if risk_flags:
            lines.append(f"**Risk Flags:** {', '.join(risk_flags)}")
            lines.append("")
    else:
        lines.append("_No suspect commits identified._")
        lines.append("")

    # Strongest correlations
    strongest = correlations.get("strongest_correlations", [])
    if strongest:
        lines += [
            "### Strongest Error-Code Correlations",
            "",
            "| Commit | Error | Score | Evidence |",
            "|--------|-------|-------|----------|",
        ]
        for c in strongest[:5]:
            evidence = "; ".join(c.get("evidence", [])[:2])
            lines.append(
                f"| `{c.get('commit_sha', '?')[:8]}` "
                f"| #{c.get('error_index', '?')} "
                f"| {c.get('score', 0)} "
                f"| {evidence} |"
            )
        lines.append("")

    # Error summary
    if errors:
        error_types: dict[str, int] = {}
        for e in errors:
            et = e.get("error_type", "unknown")
            error_types[et] = error_types.get(et, 0) + 1
        lines += [
            "### Detected Errors",
            "",
            "| Error Type | Count |",
            "|------------|-------|",
        ]
        for et, count in sorted(error_types.items(), key=lambda x: -x[1]):
            lines.append(f"| {et} | {count} |")
        lines.append("")

    meta = scored.get("metadata", {})
    lines += [
        "---",
        f"_RCA generated automatically by the SRE Incident Responder agent. "
        f"Analyzed {meta.get('total_commits', 0)} commits._",
    ]

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Incident pipeline
# ---------------------------------------------------------------------------

def run_incident_pipeline(payload: dict[str, Any]) -> dict[str, Any]:
    """Execute the full incident response pipeline for an alert payload.

    Returns a result dict with status information at each stage.
    """
    result: dict[str, Any] = {"stages": {}}

    # -- Stage 1: Validate ------------------------------------------------
    logger.info("Stage 1: Validating alert")

    # The simulate_incident payloads nest severity/service under top-level keys
    # but the alert orchestrator schema expects them at the top level. Normalise.
    normalised = dict(payload)
    if "alert" in payload:
        alert = payload["alert"]
        labels = alert.get("labels", {})
        if "service" not in normalised and "service" in labels:
            normalised["service"] = labels["service"]
        annotations = alert.get("annotations", {})
        if "message" not in normalised and "summary" in annotations:
            normalised["message"] = annotations["summary"]

    validation = validate_alert_payload(normalised)
    result["stages"]["validation"] = validation

    if not validation["is_valid"]:
        logger.warning("Alert rejected: %s", validation["reason"])
        result["status"] = "rejected"
        return result

    severity = validation["effective_severity"]
    service = normalised.get("service", "unknown")
    incident_time = normalised.get("timestamp", datetime.now(timezone.utc).isoformat())

    # Check duplicates
    recent = fetch_recent_incidents()
    dup = detect_duplicate(normalised, recent)
    if dup:
        logger.info("Duplicate of incident #%s, skipping", dup)
        result["status"] = "duplicate"
        result["duplicate_of"] = dup
        return result

    # -- Stage 2: Create issue --------------------------------------------
    logger.info("Stage 2: Creating incident issue")
    try:
        issue = create_incident_issue(severity, service, payload, validation)
        result["stages"]["issue"] = {
            "iid": issue.get("iid"),
            "web_url": issue.get("web_url"),
        }
    except requests.RequestException as exc:
        logger.error("Failed to create issue: %s", exc)
        result["status"] = "error"
        result["error"] = f"Issue creation failed: {exc}"
        return result

    issue_iid = issue["iid"]

    # -- Stage 3: Collect context -----------------------------------------
    logger.info("Stage 3: Collecting context (commits + logs)")
    commits: list[dict[str, Any]] = []
    job_logs: list[dict[str, Any]] = []
    parsed_errors: list[dict[str, Any]] = []

    try:
        commits = fetch_commits(
            API_URL, PROJECT_ID, TOKEN,
            since=None, count=10, branch="main",
        )
        logger.info("Fetched %d commits", len(commits))
    except Exception as exc:
        logger.warning("Failed to fetch commits: %s", exc)

    try:
        job_logs = fetch_logs(
            API_URL, PROJECT_ID, TOKEN,
            pipeline_ids=None,
            service=service,
            since_time=None,
            until_time=None,
            pipeline_count=5,
        )
        logger.info("Fetched %d job logs", len(job_logs))
    except Exception as exc:
        logger.warning("Failed to fetch logs: %s", exc)

    # Parse logs into structured error entries
    if job_logs:
        combined_log = "\n".join(log.get("log", "") for log in job_logs)
        parsed_errors = parse_log_text(combined_log)
        logger.info("Parsed %d error entries from logs", len(parsed_errors))

    # If we have no commits from GitLab, use recent_changes from the payload
    if not commits and payload.get("recent_changes"):
        logger.info("Using recent_changes from alert payload as commit context")
        for change in payload["recent_changes"]:
            if change.get("type") == "deployment":
                commits.append({
                    "sha": change.get("commit_sha", ""),
                    "short_id": change.get("commit_sha", "")[:8],
                    "title": change.get("commit_message", ""),
                    "message": change.get("commit_message", ""),
                    "author_name": change.get("deployed_by", "unknown"),
                    "author_email": "",
                    "created_at": change.get("deployed_at", incident_time),
                    "stats": {},
                    "web_url": "",
                    "diff": [],
                })

    # If no parsed errors from CI logs, synthesise from the alert payload
    if not parsed_errors:
        alert_desc = payload.get("alert", {}).get("annotations", {}).get("description", "")
        stack = payload.get("stack_trace", "")
        if alert_desc or stack:
            parsed_errors = parse_log_text(alert_desc + "\n" + stack)
            logger.info("Parsed %d errors from alert payload text", len(parsed_errors))

    result["stages"]["context"] = {
        "commits": len(commits),
        "job_logs": len(job_logs),
        "parsed_errors": len(parsed_errors),
    }

    # -- Stage 4: Root-cause analysis -------------------------------------
    logger.info("Stage 4: Running root-cause analysis")
    scored: dict[str, Any] = {"scored_commits": [], "top_suspect": {}, "metadata": {}}
    correlations: dict[str, Any] = {"correlation_matrix": [], "strongest_correlations": [], "metadata": {}}

    if commits:
        try:
            scored = score_all_commits(commits, parsed_errors, incident_time)
            logger.info(
                "Top suspect: %s (score=%s)",
                scored.get("top_suspect", {}).get("short_id", "none"),
                scored.get("top_suspect", {}).get("risk_score", 0),
            )
        except Exception as exc:
            logger.warning("Commit scoring failed: %s", exc)

        try:
            correlations = correlate_all(commits, parsed_errors)
        except Exception as exc:
            logger.warning("Error correlation failed: %s", exc)

    # -- Stage 4b: LLM semantic analysis (optional) -----------------------
    llm_analysis: dict[str, Any] | None = None
    if scored.get("scored_commits"):
        logger.info("Stage 4b: Running LLM semantic analysis")
        try:
            llm_analysis = analyze_with_llm(
                incident=payload,
                scored_commits=scored["scored_commits"],
                error_logs=parsed_errors,
                correlations=correlations,
            )
            if llm_analysis:
                logger.info(
                    "LLM analysis: suspect=%s, confidence=%.2f, action=%s",
                    llm_analysis.get("top_suspect_sha", "?"),
                    llm_analysis.get("confidence", 0),
                    llm_analysis.get("recommended_action", "?"),
                )
                # Apply the LLM risk score adjustment to the top suspect.
                adjustment = llm_analysis.get("risk_score_adjustment", 0)
                if adjustment and scored.get("top_suspect"):
                    old_score = scored["top_suspect"].get("risk_score", 0)
                    new_score = max(0, min(100, old_score + adjustment))
                    scored["top_suspect"]["risk_score"] = new_score
                    scored["top_suspect"]["llm_adjusted"] = True
                    logger.info(
                        "LLM adjusted risk score: %d -> %d (adjustment=%+d)",
                        old_score, new_score, adjustment,
                    )
        except Exception as exc:
            logger.warning("LLM analysis failed: %s", exc)

    result["stages"]["rca"] = {
        "top_suspect": scored.get("top_suspect", {}),
        "total_correlations": correlations.get("metadata", {}).get("total_correlations", 0),
        "llm_analysis": llm_analysis is not None,
    }

    # -- Stage 5: Post RCA comment ----------------------------------------
    logger.info("Stage 5: Posting RCA report to issue #%d", issue_iid)
    rca_report = build_rca_report(scored, correlations, parsed_errors)
    rca_report = build_enhanced_rca_report(rca_report, llm_analysis)
    try:
        post_issue_comment(issue_iid, rca_report)
    except requests.RequestException as exc:
        logger.warning("Failed to post RCA comment: %s", exc)

    # -- Stage 6: Propose fix (if confidence is high enough) --------------
    top_suspect = scored.get("top_suspect", {})
    risk_score = top_suspect.get("risk_score", 0)

    # -- Stage 6a: LLM hotfix suggestion (optional) -----------------------
    hotfix_suggestion: dict[str, Any] | None = None
    if risk_score > 60 and top_suspect.get("sha"):
        # Find the full commit object for the suspect.
        suspect_full = next(
            (c for c in scored.get("scored_commits", [])
             if c.get("sha") == top_suspect["sha"]),
            top_suspect,
        )
        logger.info("Stage 6a: Requesting LLM hotfix suggestion")
        try:
            hotfix_suggestion = suggest_hotfix(
                suspect_commit=suspect_full,
                error_logs=parsed_errors,
                rca_summary=rca_report,
                llm_analysis=llm_analysis,
            )
            if hotfix_suggestion:
                hotfix_comment = format_hotfix_comment(hotfix_suggestion)
                if hotfix_comment:
                    try:
                        post_issue_comment(issue_iid, hotfix_comment)
                    except requests.RequestException as exc:
                        logger.warning("Failed to post hotfix comment: %s", exc)
        except Exception as exc:
            logger.warning("LLM hotfix suggestion failed: %s", exc)

    # -- Stage 6b: Create revert MR ----------------------------------------
    if risk_score > 60 and top_suspect.get("sha"):
        logger.info("Stage 6b: Creating revert MR (risk score %d > 60)", risk_score)
        try:
            mr_result = create_revert_pipeline(
                API_URL, PROJECT_ID, TOKEN,
                commit_sha=top_suspect["sha"],
                incident_id=str(issue_iid),
                rca_text=rca_report,
            )
            result["stages"]["fix"] = mr_result
            result["stages"]["fix"]["hotfix_suggested"] = hotfix_suggestion is not None
            logger.info("Revert MR created: %s", mr_result.get("merge_request_url"))
        except requests.RequestException as exc:
            logger.warning("Failed to create revert MR: %s", exc)
            result["stages"]["fix"] = {"error": str(exc)}
    else:
        logger.info(
            "Stage 6: Skipping auto-revert (risk score %d <= 60 or no suspect commit)",
            risk_score,
        )
        result["stages"]["fix"] = {"action": "investigation_only", "risk_score": risk_score}

    result["status"] = "completed"
    return result


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class WebhookHandler(BaseHTTPRequestHandler):
    """Handle incoming webhook POST requests."""

    def do_POST(self):
        if self.path not in ("/webhook", "/incident-alert"):
            self._send_json(404, {"error": "Not found"})
            return

        content_length = int(self.headers.get("Content-Length", 0))
        if content_length == 0:
            self._send_json(400, {"error": "Empty request body"})
            return

        try:
            body = self.rfile.read(content_length)
            payload = json.loads(body)
        except (json.JSONDecodeError, ValueError) as exc:
            self._send_json(400, {"error": f"Invalid JSON: {exc}"})
            return

        logger.info(
            "Received webhook: type=%s, service=%s",
            payload.get("type", "unknown"),
            payload.get("service", payload.get("alert", {}).get("labels", {}).get("service", "unknown")),
        )

        # Acknowledge immediately, run pipeline in background
        self._send_json(202, {"status": "accepted", "message": "Incident pipeline started"})

        thread = threading.Thread(
            target=self._run_pipeline, args=(payload,), daemon=True,
        )
        thread.start()

    def do_GET(self):
        if self.path == "/health":
            self._send_json(200, {"status": "ok"})
        else:
            self._send_json(404, {"error": "Not found"})

    def _run_pipeline(self, payload: dict[str, Any]) -> None:
        try:
            result = run_incident_pipeline(payload)
            logger.info(
                "Pipeline completed: status=%s, stages=%s",
                result.get("status"),
                list(result.get("stages", {}).keys()),
            )
        except Exception:
            logger.exception("Pipeline failed with unhandled exception")

    def _send_json(self, status: int, data: dict[str, Any]) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        # Suppress default access log; we have our own logging.
        pass


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    if not PROJECT_ID:
        logger.error("CI_PROJECT_ID is not set.")
        sys.exit(1)
    if not TOKEN:
        logger.error("GITLAB_TOKEN is not set.")
        sys.exit(1)

    server = HTTPServer(("0.0.0.0", SERVER_PORT), WebhookHandler)
    logger.info("SRE Incident Responder listening on port %d", SERVER_PORT)
    logger.info("  POST /webhook          -- receive alert payloads")
    logger.info("  GET  /health           -- health check")
    logger.info("  GitLab API: %s", API_URL)
    logger.info("  Project ID: %s", PROJECT_ID)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down")
        server.server_close()


if __name__ == "__main__":
    main()
