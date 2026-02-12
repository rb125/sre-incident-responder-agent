"""Correlate error log entries with commit diffs.

This script builds a correlation matrix linking error log entries to specific
code changes in commits.  It matches files referenced in stack traces with
files changed in commits, maps error types (timeout, null reference, connection
refused, etc.) to corresponding code patterns in the diffs, and outputs a
scored correlation for each commit-error pair.  It is designed to be called by
the Root Cause Analyzer agent during incident investigation.

Usage:
    python error_correlator.py --commits commits.json --error-logs logs.json
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from typing import Any

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

# Regex patterns for extracting file references from log text.  Covers common
# stack trace formats for Python, Java, Go, Ruby, JavaScript/Node, and generic
# Unix paths.
FILE_REFERENCE_PATTERNS: list[re.Pattern[str]] = [
    # Python: File "/path/to/module.py", line 42
    re.compile(r'File\s+"([^"]+\.py)"', re.IGNORECASE),
    # Java/Kotlin: at com.example.Class(File.java:42)
    re.compile(r"at\s+[\w$.]+\((\w+\.(?:java|kt|scala)):(\d+)\)"),
    # Go: /path/to/file.go:42
    re.compile(r"([\w/.-]+\.go):(\d+)"),
    # JavaScript/TypeScript: at Object.<anonymous> (/path/to/file.js:42:10)
    re.compile(r"\((/[^\s)]+\.(?:js|ts|jsx|tsx)):(\d+):\d+\)"),
    # Ruby: from /path/to/file.rb:42:in `method'
    re.compile(r"from\s+([\w/.-]+\.rb):(\d+)"),
    # Generic Unix-style path with extension.
    re.compile(r"((?:/[\w.-]+)+\.(?:py|js|ts|go|java|rb|rs|c|cpp|h|yml|yaml|json))"),
]

# Error type keywords and the code patterns they correlate with.  Each entry
# maps an error type label to a dict of ``log_patterns`` (regexes matched
# against log text) and ``code_patterns`` (regexes matched against diff text).
ERROR_TYPE_MAPPING: dict[str, dict[str, list[str]]] = {
    "timeout": {
        "log_patterns": [
            r"(?i)\btimeout\b",
            r"(?i)\btimed?\s*out\b",
            r"(?i)\bdeadline\s+exceeded\b",
            r"(?i)\bconnection\s+timed?\s*out\b",
            r"(?i)\bgateway\s+timeout\b",
            r"(?i)\b504\b",
        ],
        "code_patterns": [
            r"(?i)\btimeout\s*[=:]",
            r"(?i)\bconnect_timeout\b",
            r"(?i)\bread_timeout\b",
            r"(?i)\bsocket\.settimeout\b",
            r"(?i)\bctx\.WithTimeout\b",
            r"(?i)\bsetTimeout\b",
            r"(?i)\bretry\b.*\b(count|max|limit)\b",
        ],
    },
    "null_reference": {
        "log_patterns": [
            r"(?i)\bNullPointerException\b",
            r"(?i)\bAttributeError:\s*'?None",
            r"(?i)\bTypeError:\s*Cannot read propert",
            r"(?i)\bTypeError:\s*'?NoneType",
            r"(?i)\bundefined is not an object\b",
            r"(?i)\bnil pointer dereference\b",
            r"(?i)\bNoMethodError.*nil:NilClass\b",
        ],
        "code_patterns": [
            r"(?i)\bif\s+\w+\s+is\s+None\b",
            r"\bif\s+\w+\s*!=\s*nil\b",
            r"\bif\s*\(\s*\w+\s*[!=]==?\s*null\b",
            r"(?i)\b\.get\s*\(",
            r"\?\.",  # Optional chaining
            r"(?i)\bOptional\b",
        ],
    },
    "connection_error": {
        "log_patterns": [
            r"(?i)\bconnection\s+refused\b",
            r"(?i)\bconnection\s+reset\b",
            r"(?i)\bECONNREFUSED\b",
            r"(?i)\bECONNRESET\b",
            r"(?i)\bbroken\s+pipe\b",
            r"(?i)\bno\s+route\s+to\s+host\b",
            r"(?i)\bhost\s+unreachable\b",
        ],
        "code_patterns": [
            r"(?i)\bconnection[_\s]?pool\b",
            r"(?i)\bmax[_\s]?connections\b",
            r"(?i)\bpool[_\s]?size\b",
            r"(?i)\b(host|hostname|endpoint|url)\s*[=:]",
            r"(?i)\bport\s*[=:]",
            r"(?i)\bdial\s*\(",
            r"(?i)\bcreateConnection\b",
        ],
    },
    "authentication_error": {
        "log_patterns": [
            r"(?i)\b401\b.*\bunauthorized\b",
            r"(?i)\b403\b.*\bforbidden\b",
            r"(?i)\binvalid\s+(token|credential|api[_\s]?key)\b",
            r"(?i)\bauthentication\s+failed\b",
            r"(?i)\baccess\s+denied\b",
            r"(?i)\bpermission\s+denied\b",
        ],
        "code_patterns": [
            r"(?i)\b(auth|token|credential|api[_\s]?key|secret)\b",
            r"(?i)\bBearer\b",
            r"(?i)\bAuthorization\b",
            r"(?i)\bjwt\b",
            r"(?i)\boauth\b",
        ],
    },
    "database_error": {
        "log_patterns": [
            r"(?i)\bOperationalError\b",
            r"(?i)\bIntegrityError\b",
            r"(?i)\bProgrammingError\b",
            r"(?i)\bdeadlock\b",
            r"(?i)\block\s+timeout\b",
            r"(?i)\btoo\s+many\s+connections\b",
            r"(?i)\bduplicate\s+(key|entry)\b",
            r"(?i)\bforeign\s+key\s+constraint\b",
        ],
        "code_patterns": [
            r"(?i)\bSELECT\b.*\bFROM\b",
            r"(?i)\bINSERT\s+INTO\b",
            r"(?i)\bUPDATE\b.*\bSET\b",
            r"(?i)\bDELETE\s+FROM\b",
            r"(?i)\bALTER\s+TABLE\b",
            r"(?i)\btransaction\b",
            r"(?i)\b(execute|query|cursor)\b",
        ],
    },
    "memory_error": {
        "log_patterns": [
            r"(?i)\bOutOfMemoryError\b",
            r"(?i)\bMemoryError\b",
            r"(?i)\bOOM\s*Kill",
            r"(?i)\bheap\s+space\b",
            r"(?i)\bmemory\s+limit\s+exceeded\b",
            r"(?i)\bkilled\s+process\b.*\bmemory\b",
        ],
        "code_patterns": [
            r"(?i)\bmemory[_\s]?limit\b",
            r"(?i)\bbuffer[_\s]?size\b",
            r"(?i)\bcache[_\s]?size\b",
            r"(?i)\bmax[_\s]?heap\b",
            r"(?i)\b-Xmx\b",
        ],
    },
}


# ---------------------------------------------------------------------------
# File reference extraction
# ---------------------------------------------------------------------------


def extract_file_references(log_text: str) -> list[str]:
    """Extract file path references from a log text string.

    Scans for stack trace patterns across multiple languages and returns a
    deduplicated list of file paths found in the log.

    Args:
        log_text: Raw log text that may contain stack traces.

    Returns:
        Deduplicated list of file paths found in the log.
    """
    files: list[str] = []
    seen: set[str] = set()

    for pattern in FILE_REFERENCE_PATTERNS:
        for match in pattern.finditer(log_text):
            filepath = match.group(1)
            # Normalize: strip leading slash for comparison purposes.
            normalized = filepath.lstrip("/")
            if normalized and normalized not in seen:
                seen.add(normalized)
                files.append(normalized)

    return files


def detect_error_types(log_text: str) -> list[str]:
    """Detect error types present in a log text string.

    Args:
        log_text: Raw log text.

    Returns:
        List of error type labels detected (e.g., ``["timeout", "null_reference"]``).
    """
    detected: list[str] = []
    for error_type, mapping in ERROR_TYPE_MAPPING.items():
        for pattern_str in mapping["log_patterns"]:
            if re.search(pattern_str, log_text):
                detected.append(error_type)
                break  # One match per type is sufficient.
    return detected


# ---------------------------------------------------------------------------
# Correlation logic
# ---------------------------------------------------------------------------


def _get_changed_files(commit: dict[str, Any]) -> list[str]:
    """Extract the list of changed file paths from a commit's diff.

    Args:
        commit: Commit object with a ``diff`` list.

    Returns:
        Deduplicated list of file paths changed in the commit.
    """
    files: list[str] = []
    seen: set[str] = set()
    for diff_entry in commit.get("diff", []):
        for key in ("new_path", "old_path"):
            path = diff_entry.get(key, "")
            if path:
                normalized = path.lstrip("/")
                if normalized and normalized not in seen:
                    seen.add(normalized)
                    files.append(normalized)
    return files


def _get_diff_text(commit: dict[str, Any]) -> str:
    """Concatenate all diff patches from a commit.

    Args:
        commit: Commit object with a ``diff`` list.

    Returns:
        Combined diff text.
    """
    parts: list[str] = []
    for diff_entry in commit.get("diff", []):
        patch = diff_entry.get("diff", "")
        if patch:
            parts.append(patch)
    return "\n".join(parts)


def correlate_commit_with_error(
    commit: dict[str, Any],
    error_entry: dict[str, Any],
    error_index: int,
) -> dict[str, Any]:
    """Compute a correlation score between a single commit and error entry.

    The correlation is based on three signals:
    1. **File match**: Files in the error stack trace that are also changed
       in the commit.
    2. **Error type match**: The error type detected in the log corresponds
       to code patterns present in the commit diff.
    3. **Keyword match**: Shared significant tokens between the error text
       and the commit message or diff.

    Args:
        commit: Commit object with diff content.
        error_entry: Error log entry with ``log`` or ``text`` field.
        error_index: Positional index of the error entry in the logs array.

    Returns:
        Dictionary with ``commit_sha``, ``error_index``, ``score`` (0-100),
        and ``evidence`` (list of human-readable evidence strings).
    """
    log_text = error_entry.get("log", "") or error_entry.get("text", "")
    commit_sha = commit.get("sha", "unknown")
    changed_files = _get_changed_files(commit)
    diff_text = _get_diff_text(commit)

    score = 0.0
    evidence: list[str] = []

    # ----- Signal 1: File path matching (0-50) -----
    error_files = extract_file_references(log_text)
    file_matches: list[str] = []

    for error_file in error_files:
        for changed_file in changed_files:
            # Direct match.
            if error_file == changed_file:
                file_matches.append(f"direct:{error_file}")
                continue
            # Basename match.
            error_basename = error_file.rsplit("/", 1)[-1]
            changed_basename = changed_file.rsplit("/", 1)[-1]
            if error_basename == changed_basename:
                file_matches.append(f"basename:{error_basename}")
                continue
            # Directory-level match.
            error_dir = error_file.rsplit("/", 1)[0] if "/" in error_file else ""
            changed_dir = changed_file.rsplit("/", 1)[0] if "/" in changed_file else ""
            if error_dir and changed_dir and error_dir == changed_dir:
                file_matches.append(f"directory:{error_dir}")

    if file_matches:
        direct_count = sum(1 for m in file_matches if m.startswith("direct:"))
        basename_count = sum(1 for m in file_matches if m.startswith("basename:"))
        dir_count = sum(1 for m in file_matches if m.startswith("directory:"))

        file_score = min(direct_count * 20 + basename_count * 12 + dir_count * 5, 50)
        score += file_score
        evidence.append(
            f"File matches: {direct_count} direct, {basename_count} basename, "
            f"{dir_count} directory"
        )

    # ----- Signal 2: Error type to code pattern matching (0-35) -----
    error_types = detect_error_types(log_text)
    type_matches: list[str] = []

    if error_types and diff_text:
        for error_type in error_types:
            mapping = ERROR_TYPE_MAPPING.get(error_type, {})
            code_patterns = mapping.get("code_patterns", [])
            for pattern_str in code_patterns:
                if re.search(pattern_str, diff_text):
                    type_matches.append(error_type)
                    break

    if type_matches:
        type_score = min(len(type_matches) * 15, 35)
        score += type_score
        evidence.append(f"Error type matches: {', '.join(type_matches)}")

    # ----- Signal 3: Keyword overlap (0-15) -----
    commit_message = commit.get("message", "") or commit.get("title", "")
    combined_commit_text = f"{commit_message} {diff_text}"

    keyword_matches = _count_keyword_overlap(log_text, combined_commit_text)
    if keyword_matches > 0:
        keyword_score = min(keyword_matches * 3, 15)
        score += keyword_score
        evidence.append(f"Keyword overlap: {keyword_matches} shared terms")

    return {
        "commit_sha": commit_sha,
        "error_index": error_index,
        "score": min(int(score), 100),
        "evidence": evidence,
        "file_matches": file_matches,
        "error_types_detected": error_types,
        "error_types_matched": type_matches,
    }


def _count_keyword_overlap(log_text: str, commit_text: str) -> int:
    """Count significant keyword overlap between log text and commit text.

    Extracts alphanumeric tokens of 4+ characters from both texts and counts
    how many appear in both.  Common stop words and programming language
    keywords are excluded.

    Args:
        log_text: Error log text.
        commit_text: Combined commit message and diff text.

    Returns:
        Number of overlapping significant keywords.
    """
    stop_words = {
        "this", "that", "with", "from", "have", "been", "will", "would",
        "could", "should", "their", "there", "they", "them", "then", "than",
        "what", "when", "where", "which", "while", "also", "just", "only",
        "into", "over", "such", "each", "some", "other", "more", "most",
        "none", "true", "false", "null", "void", "self", "return", "import",
        "class", "function", "const", "string", "number", "boolean", "object",
        "array", "list", "dict", "type", "name", "value", "error", "line",
        "file", "path", "test", "data",
    }

    def extract_tokens(text: str) -> set[str]:
        tokens = set(re.findall(r"\b[a-zA-Z_]\w{3,}\b", text.lower()))
        return tokens - stop_words

    log_tokens = extract_tokens(log_text)
    commit_tokens = extract_tokens(commit_text)

    return len(log_tokens & commit_tokens)


# ---------------------------------------------------------------------------
# Main correlation pipeline
# ---------------------------------------------------------------------------


def correlate_all(
    commits: list[dict[str, Any]],
    error_logs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a full correlation matrix between commits and error log entries.

    Args:
        commits: List of commit objects from the context bundle.
        error_logs: List of error log entries.

    Returns:
        Dictionary with ``correlation_matrix`` (all non-zero correlations
        sorted by score descending), ``strongest_correlations`` (top 10),
        and ``metadata``.
    """
    matrix: list[dict[str, Any]] = []

    for commit in commits:
        for idx, error_entry in enumerate(error_logs):
            try:
                correlation = correlate_commit_with_error(commit, error_entry, idx)
                if correlation["score"] > 0:
                    matrix.append(correlation)
            except Exception:
                logger.exception(
                    "Failed to correlate commit %s with error %d; skipping.",
                    commit.get("sha", "unknown")[:8],
                    idx,
                )
                continue

    # Sort by score descending.
    matrix.sort(key=lambda c: c.get("score", 0), reverse=True)

    # Identify the top correlations.
    strongest = matrix[:10] if matrix else []

    return {
        "correlation_matrix": matrix,
        "strongest_correlations": strongest,
        "metadata": {
            "total_commits": len(commits),
            "total_errors": len(error_logs),
            "total_correlations": len(matrix),
            "max_score": matrix[0]["score"] if matrix else 0,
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
        description="Correlate error log entries with commit diffs for incident investigation.",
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
    """Run the error correlator and print results as JSON to stdout.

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

    results = correlate_all(commits, error_logs)
    json.dump(results, sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
