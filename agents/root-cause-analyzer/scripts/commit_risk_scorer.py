"""Score commits by risk of having caused a production incident.

This script evaluates each commit in a context bundle against four risk
factors -- temporal proximity, code-error correlation, known risky patterns,
and high-risk file paths -- and produces a 0-100 risk score per commit. It is
designed to be called by the Root Cause Analyzer agent during incident
investigation.

Usage:
    python commit_risk_scorer.py --commits commits.json --error-logs logs.json \
        --incident-time "2024-01-15T10:30:00Z"
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

# Maximum points per scoring factor.
MAX_TEMPORAL_SCORE = 40
MAX_CORRELATION_SCORE = 30
MAX_RISK_PATTERN_SCORE = 15
MAX_RISKY_FILE_SCORE = 15

# Risky code patterns keyed by category.  Each entry maps a category name to a
# dict containing a human-readable ``label``, a ``weight`` (0.0-1.0 fraction
# of MAX_RISK_PATTERN_SCORE), and a list of regex ``patterns`` applied to the
# raw diff text.
RISKY_PATTERNS: dict[str, dict[str, Any]] = {
    "database": {
        "label": "Database changes",
        "weight": 1.0,
        "patterns": [
            r"(?i)\bALTER\s+TABLE\b",
            r"(?i)\bDROP\s+TABLE\b",
            r"(?i)\bCREATE\s+(UNIQUE\s+)?INDEX\b",
            r"(?i)\bMIGRAT(E|ION)\b",
            r"(?i)\bconnection[_\s]?pool\b",
            r"(?i)\btransaction\b.*\b(commit|rollback)\b",
            r"(?i)\bschema\b.*\b(change|update|alter)\b",
        ],
    },
    "caching": {
        "label": "Caching logic",
        "weight": 0.85,
        "patterns": [
            r"(?i)\bcache[_\s]?(invalidat|bust|clear|flush|expir|ttl)\b",
            r"(?i)\bredis\b.*\b(set|del|expire|flushdb)\b",
            r"(?i)\bmemcache[d]?\b",
            r"(?i)\bcache[_\s]?key\b",
            r"(?i)\bttl\s*=",
        ],
    },
    "auth": {
        "label": "Authentication/authorization",
        "weight": 0.93,
        "patterns": [
            r"(?i)\b(auth|authn|authz|authenticat|authoriz)\b",
            r"(?i)\btoken\b.*\b(generat|validat|refresh|revok|expir)\b",
            r"(?i)\bsession\b.*\b(creat|destroy|invalidat)\b",
            r"(?i)\bpermission\b.*\b(check|grant|revok|deny)\b",
            r"(?i)\bjwt\b",
            r"(?i)\boauth\b",
            r"(?i)\bpassword\b.*\b(hash|salt|verify|reset)\b",
        ],
    },
    "api": {
        "label": "API contract changes",
        "weight": 0.8,
        "patterns": [
            r"(?i)\bendpoint\b.*\b(add|remov|chang|deprecat)\b",
            r"(?i)\broute\b.*\b(add|remov|chang)\b",
            r"(?i)\bserializ(e|er|ation)\b",
            r"(?i)\bdeserializ(e|er|ation)\b",
            r"(?i)\bschema\b.*\b(request|response|payload)\b",
            r"(?i)\bbreaking[_\s]?change\b",
            r"(?i)\bapi[_\s]?version\b",
        ],
    },
}

# File path prefixes that are historically associated with higher incident
# risk.  Each entry maps a directory prefix to a risk weight (0.0-1.0
# fraction of MAX_RISKY_FILE_SCORE).
RISKY_FILES: list[tuple[str, float]] = [
    ("models/", 1.0),
    ("database/", 1.0),
    ("migrations/", 1.0),
    ("schema/", 1.0),
    ("db/", 1.0),
    ("auth/", 0.8),
    ("middleware/", 0.8),
    ("security/", 0.8),
    ("config/", 0.6),
    ("settings/", 0.6),
    (".env", 0.6),
    ("deploy/", 0.6),
    ("infrastructure/", 0.6),
    ("api/", 0.45),
    ("routes/", 0.45),
    ("controllers/", 0.45),
    ("handlers/", 0.45),
    ("services/", 0.25),
    ("utils/", 0.2),
    ("lib/", 0.2),
    ("helpers/", 0.2),
]


# ---------------------------------------------------------------------------
# Scoring functions
# ---------------------------------------------------------------------------


def _parse_timestamp(ts: str) -> datetime:
    """Parse an ISO 8601 timestamp into a timezone-aware datetime.

    Args:
        ts: ISO 8601 formatted timestamp string.

    Returns:
        Timezone-aware ``datetime`` in UTC.
    """
    # Handle both "Z" suffix and "+00:00" offset styles.
    cleaned = ts.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(cleaned)
    except ValueError:
        # Fallback for Python < 3.11 that may choke on some ISO formats.
        for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(ts.rstrip("Z"), fmt.rstrip("%z"))
                return dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        logger.warning("Unable to parse timestamp '%s'; defaulting to epoch.", ts)
        return datetime(1970, 1, 1, tzinfo=timezone.utc)


def score_temporal_proximity(
    commit_time: str,
    incident_time: str,
) -> int:
    """Score a commit based on how close in time it is to the incident.

    Commits closer to the incident receive higher scores.

    Args:
        commit_time: ISO 8601 timestamp of the commit.
        incident_time: ISO 8601 timestamp of the incident.

    Returns:
        Integer score in the range [0, MAX_TEMPORAL_SCORE].
    """
    commit_dt = _parse_timestamp(commit_time)
    incident_dt = _parse_timestamp(incident_time)

    delta_hours = abs((incident_dt - commit_dt).total_seconds()) / 3600.0

    if delta_hours <= 1.0:
        return MAX_TEMPORAL_SCORE  # 40
    if delta_hours <= 3.0:
        return int(MAX_TEMPORAL_SCORE * 0.75)  # 30
    if delta_hours <= 6.0:
        return int(MAX_TEMPORAL_SCORE * 0.5)  # 20
    if delta_hours <= 12.0:
        return int(MAX_TEMPORAL_SCORE * 0.25)  # 10
    if delta_hours <= 24.0:
        return int(MAX_TEMPORAL_SCORE * 0.1)  # 4
    return 0


def score_code_error_correlation(
    commit: dict[str, Any],
    error_logs: list[dict[str, Any]],
) -> int:
    """Score a commit based on how strongly its changes correlate with errors.

    Correlation is determined by matching files changed in the commit against
    file paths referenced in error log entries (e.g., stack traces).

    Args:
        commit: Commit object containing a ``diff`` list with ``new_path``
            and ``old_path`` entries.
        error_logs: List of error log objects, each containing a ``log`` or
            ``text`` field with the raw log content.

    Returns:
        Integer score in the range [0, MAX_CORRELATION_SCORE].
    """
    changed_files: set[str] = set()
    for diff_entry in commit.get("diff", []):
        for key in ("new_path", "old_path"):
            path = diff_entry.get(key, "")
            if path:
                changed_files.add(path)

    if not changed_files:
        return 0

    log_text = _combine_log_text(error_logs)
    if not log_text:
        return 0

    # Count how many changed files appear in the error logs.
    direct_matches = 0
    module_matches = 0
    for filepath in changed_files:
        # Direct file path match in stack trace.
        if filepath in log_text:
            direct_matches += 1
            continue
        # Basename match (e.g., "user_service.py" appearing in log).
        basename = filepath.rsplit("/", 1)[-1] if "/" in filepath else filepath
        if basename and basename in log_text:
            direct_matches += 1
            continue
        # Module-level match (directory appears in log).
        directory = filepath.rsplit("/", 1)[0] if "/" in filepath else ""
        if directory and directory in log_text:
            module_matches += 1

    if direct_matches >= 3:
        return MAX_CORRELATION_SCORE  # 30
    if direct_matches >= 2:
        return int(MAX_CORRELATION_SCORE * 0.83)  # 25
    if direct_matches >= 1:
        return int(MAX_CORRELATION_SCORE * 0.67)  # 20
    if module_matches >= 2:
        return int(MAX_CORRELATION_SCORE * 0.5)  # 15
    if module_matches >= 1:
        return int(MAX_CORRELATION_SCORE * 0.33)  # 10
    return 0


def score_risk_patterns(commit: dict[str, Any]) -> tuple[int, list[str]]:
    """Score a commit based on the presence of known risky code patterns.

    Scans the commit's diff text for regex patterns associated with database
    changes, caching modifications, authentication changes, and API contract
    alterations.

    Args:
        commit: Commit object containing a ``diff`` list.

    Returns:
        A tuple of (score, matched_categories) where score is in the range
        [0, MAX_RISK_PATTERN_SCORE] and matched_categories is a list of
        human-readable category labels that matched.
    """
    diff_text = _combine_diff_text(commit)
    if not diff_text:
        return 0, []

    matched_categories: list[str] = []
    highest_weight = 0.0

    for _category_key, category in RISKY_PATTERNS.items():
        for pattern in category["patterns"]:
            if re.search(pattern, diff_text):
                matched_categories.append(category["label"])
                highest_weight = max(highest_weight, category["weight"])
                break  # One match per category is enough.

    if not matched_categories:
        return 0, []

    # Use the highest matching category weight.
    score = int(MAX_RISK_PATTERN_SCORE * highest_weight)
    return min(score, MAX_RISK_PATTERN_SCORE), matched_categories


def score_risky_files(commit: dict[str, Any]) -> int:
    """Score a commit based on whether it touches historically risky file paths.

    Args:
        commit: Commit object containing a ``diff`` list with path entries.

    Returns:
        Integer score in the range [0, MAX_RISKY_FILE_SCORE].
    """
    changed_files: list[str] = []
    for diff_entry in commit.get("diff", []):
        for key in ("new_path", "old_path"):
            path = diff_entry.get(key, "")
            if path:
                changed_files.append(path)

    if not changed_files:
        return 0

    highest_weight = 0.0
    for filepath in changed_files:
        normalized = filepath.lstrip("/")
        for prefix, weight in RISKY_FILES:
            if normalized.startswith(prefix) or f"/{prefix}" in normalized:
                highest_weight = max(highest_weight, weight)

    return int(MAX_RISKY_FILE_SCORE * highest_weight)


def score_commit(
    commit: dict[str, Any],
    error_logs: list[dict[str, Any]],
    incident_time: str,
) -> dict[str, Any]:
    """Compute the full risk score for a single commit.

    Combines temporal proximity, code-error correlation, risk pattern matching,
    and risky file path analysis into a single 0-100 score.

    Args:
        commit: Commit object from the context bundle.
        error_logs: List of error log entries.
        incident_time: ISO 8601 timestamp of the incident.

    Returns:
        Dictionary containing the original commit data augmented with scoring
        fields: ``risk_score``, ``factor_scores``, ``risk_flags``, and
        ``matched_patterns``.
    """
    temporal = score_temporal_proximity(
        commit.get("created_at", ""),
        incident_time,
    )
    correlation = score_code_error_correlation(commit, error_logs)
    risk_pattern, matched_categories = score_risk_patterns(commit)
    risky_file = score_risky_files(commit)

    total = temporal + correlation + risk_pattern + risky_file

    # Build risk flags for quick identification.
    risk_flags: list[str] = []
    if temporal >= 30:
        risk_flags.append("recent_commit")
    if correlation >= 20:
        risk_flags.append("error_correlation")
    if risk_pattern >= 10:
        risk_flags.append("risky_pattern")
    if risky_file >= 10:
        risk_flags.append("risky_file_path")

    return {
        **commit,
        "risk_score": min(total, 100),
        "factor_scores": {
            "temporal_proximity": temporal,
            "code_error_correlation": correlation,
            "risk_patterns": risk_pattern,
            "risky_files": risky_file,
        },
        "risk_flags": risk_flags,
        "matched_patterns": matched_categories,
    }


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------


def _combine_diff_text(commit: dict[str, Any]) -> str:
    """Concatenate all diff patches from a commit into a single string.

    Args:
        commit: Commit object containing a ``diff`` list.

    Returns:
        Combined diff text.
    """
    parts: list[str] = []
    for diff_entry in commit.get("diff", []):
        patch = diff_entry.get("diff", "")
        if patch:
            parts.append(patch)
    return "\n".join(parts)


def _combine_log_text(error_logs: list[dict[str, Any]]) -> str:
    """Concatenate all error log entries into a single searchable string.

    Args:
        error_logs: List of error log objects.

    Returns:
        Combined log text.
    """
    parts: list[str] = []
    for entry in error_logs:
        text = entry.get("log", "") or entry.get("text", "")
        if text:
            parts.append(text)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Main scoring pipeline
# ---------------------------------------------------------------------------


def score_all_commits(
    commits: list[dict[str, Any]],
    error_logs: list[dict[str, Any]],
    incident_time: str,
) -> dict[str, Any]:
    """Score all commits and return ranked results.

    Args:
        commits: List of commit objects from the context bundle.
        error_logs: List of error log entries.
        incident_time: ISO 8601 timestamp of the incident.

    Returns:
        Dictionary with ``scored_commits`` (sorted by risk descending) and
        ``top_suspect`` (highest-scoring commit).
    """
    scored: list[dict[str, Any]] = []
    for commit in commits:
        try:
            result = score_commit(commit, error_logs, incident_time)
            scored.append(result)
        except Exception:
            logger.exception(
                "Failed to score commit %s; skipping.",
                commit.get("sha", "unknown")[:8],
            )
            continue

    # Sort by risk score descending.
    scored.sort(key=lambda c: c.get("risk_score", 0), reverse=True)

    top_suspect: dict[str, Any] = {}
    if scored:
        top = scored[0]
        top_suspect = {
            "sha": top.get("sha", ""),
            "short_id": top.get("short_id", ""),
            "author": top.get("author_name", ""),
            "title": top.get("title", ""),
            "risk_score": top.get("risk_score", 0),
            "factor_scores": top.get("factor_scores", {}),
            "risk_flags": top.get("risk_flags", []),
            "matched_patterns": top.get("matched_patterns", []),
        }

    return {
        "scored_commits": scored,
        "top_suspect": top_suspect,
        "metadata": {
            "total_commits": len(commits),
            "scored_commits": len(scored),
            "incident_time": incident_time,
        },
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
        description="Score commits by risk of having caused a production incident.",
    )
    parser.add_argument(
        "--commits",
        required=True,
        help="Path to a JSON file containing the commits array.",
    )
    parser.add_argument(
        "--error-logs",
        required=True,
        dest="error_logs",
        help="Path to a JSON file containing the error logs array.",
    )
    parser.add_argument(
        "--incident-time",
        required=True,
        dest="incident_time",
        help="ISO 8601 timestamp of the incident.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug-level logging.",
    )
    return parser.parse_args(argv)


def _load_json_file(path: str) -> Any:
    """Load and parse a JSON file.

    Args:
        path: File system path to a JSON file.

    Returns:
        Parsed JSON content.

    Raises:
        SystemExit: If the file cannot be read or parsed.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("Failed to load JSON from '%s': %s", path, exc)
        sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    """Run the commit risk scorer and print results as JSON to stdout.

    Args:
        argv: Optional argument list for testing. Defaults to ``sys.argv[1:]``.
    """
    args = _parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )

    commits_data = _load_json_file(args.commits)
    error_logs_data = _load_json_file(args.error_logs)

    # Accept both raw arrays and objects with a nested key.
    if isinstance(commits_data, dict):
        commits = commits_data.get("commits", [])
    else:
        commits = commits_data

    if isinstance(error_logs_data, dict):
        error_logs = error_logs_data.get("job_logs", error_logs_data.get("error_logs", []))
    else:
        error_logs = error_logs_data

    results = score_all_commits(commits, error_logs, args.incident_time)
    json.dump(results, sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
