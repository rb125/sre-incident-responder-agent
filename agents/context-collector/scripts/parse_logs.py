"""Parse raw log text and extract structured error entries.

This script takes raw CI job log output (or any server/application log text)
and extracts structured error entries including exceptions, stack traces,
timeout messages, and HTTP error codes. It is used by the Context Collector
agent to distil large log volumes into a concise list of error signals for
the Root Cause Analyzer.

Usage:
    python parse_logs.py --file /path/to/logfile.txt
    python parse_logs.py --stdin < logfile.txt
    echo '{"log": "..."}' | python parse_logs.py --json-stdin
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import asdict, dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

# Maximum number of stack trace lines to capture per error entry.
MAX_STACKTRACE_LINES = 50


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class ErrorEntry:
    """A single structured error extracted from log text.

    Attributes:
        timestamp: ISO 8601 timestamp of the log line, if present.
        level: Log level (ERROR, FATAL, CRITICAL, WARN, etc.).
        message: The primary error message.
        error_type: Categorised error type (exception, timeout, http_error, etc.).
        pattern_name: Name of the regex pattern that matched.
        stack_trace: Stack trace lines following the error, if any.
        source_line: The original log line number (1-based) where the error was found.
        raw_line: The original log line text.
    """

    timestamp: str = ""
    level: str = ""
    message: str = ""
    error_type: str = ""
    pattern_name: str = ""
    stack_trace: list[str] = field(default_factory=list)
    source_line: int = 0
    raw_line: str = ""


# ---------------------------------------------------------------------------
# Regex patterns for common error formats
# ---------------------------------------------------------------------------

# Pattern: ISO 8601 or common timestamp prefix
_TIMESTAMP_RE = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
)

# Pattern: Log level keywords
_LOG_LEVEL_RE = re.compile(
    r"\b(?P<level>FATAL|CRITICAL|ERROR|WARN(?:ING)?|SEVERE)\b",
    re.IGNORECASE,
)

# Each entry: (pattern_name, error_type, compiled_regex)
_ERROR_PATTERNS: list[tuple[str, str, re.Pattern[str]]] = [
    # -- Python exceptions ----------------------------------------------------
    (
        "python_exception",
        "exception",
        re.compile(
            r"(?P<exception_class>\w+(?:\.\w+)*(?:Error|Exception|Failure))\s*:\s*(?P<message>.+)",
        ),
    ),
    # -- Python traceback header -----------------------------------------------
    (
        "python_traceback",
        "exception",
        re.compile(r"Traceback \(most recent call last\)"),
    ),
    # -- Java / JVM exceptions -------------------------------------------------
    (
        "java_exception",
        "exception",
        re.compile(
            r"(?P<exception_class>[\w$.]+(?:Exception|Error|Throwable))\s*:\s*(?P<message>.+)",
        ),
    ),
    # -- Go panics -------------------------------------------------------------
    (
        "go_panic",
        "exception",
        re.compile(r"panic:\s*(?P<message>.+)"),
    ),
    # -- Go runtime errors -----------------------------------------------------
    (
        "go_fatal",
        "exception",
        re.compile(r"fatal error:\s*(?P<message>.+)"),
    ),
    # -- HTTP 4xx/5xx errors ---------------------------------------------------
    (
        "http_error",
        "http_error",
        re.compile(
            r"(?:HTTP|http)[/ ]?\d?\.?\d?\s+(?P<status_code>[45]\d{2})\b.*?(?P<message>.{0,200})",
        ),
    ),
    (
        "http_status_code",
        "http_error",
        re.compile(
            r"\bstatus[_\s]?(?:code)?[=: ]+(?P<status_code>[45]\d{2})\b",
            re.IGNORECASE,
        ),
    ),
    # -- Timeouts --------------------------------------------------------------
    (
        "timeout_generic",
        "timeout",
        re.compile(
            r"(?P<message>(?:connection |request |read |write |gateway |upstream )?time[d\s_-]*out\b.{0,200})",
            re.IGNORECASE,
        ),
    ),
    (
        "timeout_deadline",
        "timeout",
        re.compile(
            r"(?P<message>deadline exceeded\b.{0,200})",
            re.IGNORECASE,
        ),
    ),
    # -- Connection errors -----------------------------------------------------
    (
        "connection_refused",
        "connection_error",
        re.compile(
            r"(?P<message>connection refused\b.{0,200})",
            re.IGNORECASE,
        ),
    ),
    (
        "connection_reset",
        "connection_error",
        re.compile(
            r"(?P<message>connection reset\b.{0,200})",
            re.IGNORECASE,
        ),
    ),
    (
        "econnrefused",
        "connection_error",
        re.compile(
            r"(?P<message>ECONNREFUSED\b.{0,200})",
        ),
    ),
    # -- Out of memory ---------------------------------------------------------
    (
        "oom",
        "resource_exhaustion",
        re.compile(
            r"(?P<message>(?:out of memory|OOMKilled|oom-kill|Cannot allocate memory)\b.{0,200})",
            re.IGNORECASE,
        ),
    ),
    # -- Segmentation faults / signals -----------------------------------------
    (
        "segfault",
        "crash",
        re.compile(
            r"(?P<message>(?:segmentation fault|SIGSEGV|SIGABRT|SIGKILL|core dumped)\b.{0,200})",
            re.IGNORECASE,
        ),
    ),
    # -- Kubernetes / container errors -----------------------------------------
    (
        "k8s_crashloop",
        "container_error",
        re.compile(
            r"(?P<message>CrashLoopBackOff\b.{0,200})",
        ),
    ),
    (
        "k8s_imagepull",
        "container_error",
        re.compile(
            r"(?P<message>(?:ImagePullBackOff|ErrImagePull)\b.{0,200})",
        ),
    ),
    # -- Database errors -------------------------------------------------------
    (
        "db_connection",
        "database_error",
        re.compile(
            r"(?P<message>(?:could not connect to (?:database|server)|database is locked|too many connections)\b.{0,200})",
            re.IGNORECASE,
        ),
    ),
    # -- Generic ERROR/FATAL lines (low priority, matches last) ----------------
    (
        "generic_error",
        "generic",
        re.compile(
            r"\b(?:ERROR|FATAL|CRITICAL)\b[:\s]+(?P<message>.{1,300})",
            re.IGNORECASE,
        ),
    ),
]

# Lines that look like stack trace continuations
_STACKTRACE_CONTINUATION_RE = re.compile(
    r"^\s+(?:at |File |from |Caused by:|\.{3} \d+ more|"
    r"goroutine \d+|runtime\.|in |#\d+\s)"
)


# ---------------------------------------------------------------------------
# Parsing logic
# ---------------------------------------------------------------------------


def _extract_timestamp(line: str) -> str:
    """Extract an ISO 8601 timestamp from the beginning of a log line.

    Args:
        line: A single log line.

    Returns:
        The timestamp string, or empty string if none found.
    """
    match = _TIMESTAMP_RE.match(line)
    return match.group("timestamp") if match else ""


def _extract_level(line: str) -> str:
    """Extract the log level keyword from a log line.

    Args:
        line: A single log line.

    Returns:
        The normalised log level string (upper-cased), or empty string.
    """
    match = _LOG_LEVEL_RE.search(line)
    if match:
        level = match.group("level").upper()
        if level == "WARNING":
            return "WARN"
        return level
    return ""


def _collect_stack_trace(lines: list[str], start_index: int) -> list[str]:
    """Collect stack trace lines following an error line.

    Scans forward from *start_index + 1*, collecting lines that look like
    stack trace continuations (indented, starting with ``at``, ``File``,
    ``Caused by:``, etc.).

    Args:
        lines: All log lines.
        start_index: Index of the error line that triggered collection.

    Returns:
        List of stack trace lines (without leading/trailing whitespace).
    """
    trace: list[str] = []
    idx = start_index + 1

    while idx < len(lines) and len(trace) < MAX_STACKTRACE_LINES:
        line = lines[idx]
        if _STACKTRACE_CONTINUATION_RE.match(line):
            trace.append(line.rstrip())
            idx += 1
        else:
            break

    return trace


def parse_log_text(log_text: str) -> list[dict[str, Any]]:
    """Parse raw log text and extract structured error entries.

    Iterates over every line, testing each against the library of error
    patterns. When a match is found, the error is captured along with any
    following stack trace lines. Duplicate messages (same message and
    error_type) are counted but not repeated.

    Args:
        log_text: Raw log text (multi-line string).

    Returns:
        A list of error entry dictionaries suitable for JSON serialisation.
    """
    lines = log_text.splitlines()
    entries: list[ErrorEntry] = []
    seen_signatures: set[str] = set()
    skip_until: int = -1

    for idx, line in enumerate(lines):
        # Skip lines that were already consumed as part of a stack trace
        if idx <= skip_until:
            continue

        # Skip empty lines
        stripped = line.strip()
        if not stripped:
            continue

        for pattern_name, error_type, regex in _ERROR_PATTERNS:
            match = regex.search(line)
            if not match:
                continue

            # Build the error message from named groups
            message_parts: list[str] = []
            groups = match.groupdict()
            if "exception_class" in groups:
                message_parts.append(groups["exception_class"])
            if "status_code" in groups:
                message_parts.append(f"HTTP {groups['status_code']}")
            if "message" in groups and groups["message"]:
                message_parts.append(groups["message"].strip())

            message = ": ".join(message_parts) if message_parts else stripped

            # De-duplicate by (error_type, normalised message)
            sig = f"{error_type}:{message[:120]}"
            if sig in seen_signatures:
                break
            seen_signatures.add(sig)

            timestamp = _extract_timestamp(line)
            level = _extract_level(line) or ("ERROR" if error_type != "timeout" else "WARN")

            # Collect any following stack trace
            stack_trace = _collect_stack_trace(lines, idx)
            if stack_trace:
                skip_until = idx + len(stack_trace)

            entry = ErrorEntry(
                timestamp=timestamp,
                level=level,
                message=message,
                error_type=error_type,
                pattern_name=pattern_name,
                stack_trace=stack_trace,
                source_line=idx + 1,
                raw_line=stripped,
            )
            entries.append(entry)
            break  # Only first matching pattern per line

    logger.info("Extracted %d error entries from %d log lines.", len(entries), len(lines))
    return [asdict(e) for e in entries]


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
            "Parse raw log text and extract structured error entries. "
            "Identifies exceptions, stack traces, timeouts, HTTP errors, "
            "and other common failure patterns."
        ),
    )
    input_group = parser.add_mutually_exclusive_group(required=True)
    input_group.add_argument(
        "--file",
        dest="log_file",
        help="Path to a plain-text log file to parse.",
    )
    input_group.add_argument(
        "--stdin",
        action="store_true",
        help="Read raw log text from standard input.",
    )
    input_group.add_argument(
        "--json-stdin",
        action="store_true",
        help=(
            'Read a JSON object from stdin with a "log" key containing '
            "the raw log text to parse."
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug-level logging.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Run the log parser and print structured errors as JSON to stdout.

    Args:
        argv: Optional argument list for testing. Defaults to ``sys.argv[1:]``.
    """
    args = _parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )

    # Load the log text from the specified source
    log_text: str = ""

    if args.log_file:
        try:
            with open(args.log_file, "r", encoding="utf-8", errors="replace") as fh:
                log_text = fh.read()
        except OSError as exc:
            logger.error("Failed to read log file '%s': %s", args.log_file, exc)
            sys.exit(1)
    elif args.json_stdin:
        try:
            payload = json.load(sys.stdin)
            log_text = payload.get("log", "")
            if not log_text:
                logger.error('JSON payload missing "log" key or log is empty.')
                sys.exit(1)
        except json.JSONDecodeError as exc:
            logger.error("Invalid JSON on stdin: %s", exc)
            sys.exit(1)
    elif args.stdin:
        log_text = sys.stdin.read()

    if not log_text.strip():
        logger.warning("Log input is empty; nothing to parse.")
        output: dict[str, Any] = {
            "errors": [],
            "metadata": {"total_errors": 0, "total_lines": 0},
        }
        json.dump(output, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return

    errors = parse_log_text(log_text)

    # Build summary counts by error type
    type_counts: dict[str, int] = {}
    for err in errors:
        etype = err.get("error_type", "unknown")
        type_counts[etype] = type_counts.get(etype, 0) + 1

    output = {
        "errors": errors,
        "metadata": {
            "total_errors": len(errors),
            "total_lines": len(log_text.splitlines()),
            "error_type_counts": type_counts,
        },
    }

    json.dump(output, sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
