#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# test_full_flow.sh -- End-to-end integration test for the SRE Incident
#                      Responder agent.
#
# This script exercises the complete incident response pipeline:
#
#   1. Run the unit / component test suite (pytest).
#   2. Simulate a production incident via the simulate_incident.py helper.
#   3. Verify that the expected artefacts were produced:
#      a) A GitLab issue was created for the incident.
#      b) A root-cause analysis (RCA) comment was posted on the issue.
#      c) A merge request (MR) with a proposed fix was opened.
#   4. Print a colour-coded summary of pass / fail results.
#
# Prerequisites:
#   - Python 3.10+ with project dependencies installed.
#   - pytest available on PATH.
#   - The webhook receiver must be running (default: localhost:8080).
#   - GITLAB_TOKEN and CI_PROJECT_ID must be set for live verification.
#
# Optional environment variables:
#   WEBHOOK_URL       -- Override the default webhook URL.
#   INCIDENT_TYPE     -- Override the incident type (default: auth_crash).
#   SKIP_UNIT_TESTS   -- Set to "1" to skip the pytest step.
#   DRY_RUN           -- Set to "1" to skip live GitLab verification and
#                        only check local outputs.
#   WAIT_TIMEOUT      -- Seconds to wait for artefacts (default: 120).
#
# Usage:
#   ./test_full_flow.sh
#   SKIP_UNIT_TESTS=1 ./test_full_flow.sh
#   DRY_RUN=1 INCIDENT_TYPE=memory_leak ./test_full_flow.sh
#
# Exit codes:
#   0 -- All checks passed.
#   1 -- One or more checks failed.
# ---------------------------------------------------------------------------

set -uo pipefail

# ---------------------------------------------------------------------------
# Resolve project root (parent of the scripts/ directory)
# ---------------------------------------------------------------------------

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

WEBHOOK_URL="${WEBHOOK_URL:-http://localhost:8080/webhook}"
INCIDENT_TYPE="${INCIDENT_TYPE:-auth_crash}"
SKIP_UNIT_TESTS="${SKIP_UNIT_TESTS:-0}"
DRY_RUN="${DRY_RUN:-0}"
WAIT_TIMEOUT="${WAIT_TIMEOUT:-120}"
CI_PROJECT_ID="${CI_PROJECT_ID:-12345}"
GITLAB_API_URL="${GITLAB_API_URL:-https://gitlab.com/api/v4}"
AUTO_START_SERVER="${AUTO_START_SERVER:-1}"
SERVER_PID=""

# ---------------------------------------------------------------------------
# Colour helpers
# ---------------------------------------------------------------------------

RED="\033[0;31m"
GREEN="\033[0;32m"
YELLOW="\033[0;33m"
BLUE="\033[0;34m"
CYAN="\033[0;36m"
BOLD="\033[1m"
RESET="\033[0m"

pass()  { printf "  ${GREEN}[PASS]${RESET}  %s\n" "$*"; }
fail()  { printf "  ${RED}[FAIL]${RESET}  %s\n" "$*"; }
skip()  { printf "  ${YELLOW}[SKIP]${RESET}  %s\n" "$*"; }
info()  { printf "  ${BLUE}[INFO]${RESET}  %s\n" "$*"; }
header(){ printf "\n${BOLD}${CYAN}==> %s${RESET}\n" "$*"; }

# ---------------------------------------------------------------------------
# Result tracking
# ---------------------------------------------------------------------------

TOTAL=0
PASSED=0
FAILED=0
SKIPPED=0

record_pass() {
    (( TOTAL++ ))
    (( PASSED++ ))
    pass "$@"
}

record_fail() {
    (( TOTAL++ ))
    (( FAILED++ ))
    fail "$@"
}

record_skip() {
    (( TOTAL++ ))
    (( SKIPPED++ ))
    skip "$@"
}

# ---------------------------------------------------------------------------
# Server management
# ---------------------------------------------------------------------------

start_server() {
    if [[ "$AUTO_START_SERVER" != "1" ]]; then
        return
    fi

    if [[ "$DRY_RUN" == "1" ]]; then
        return
    fi

    # Only start if the webhook URL points to localhost
    if [[ ! "$WEBHOOK_URL" =~ localhost|127\.0\.0\.1 ]]; then
        info "Webhook URL is not localhost -- assuming external server is running."
        return
    fi

    local server_script="${PROJECT_ROOT}/server.py"
    if [[ ! -f "$server_script" ]]; then
        info "server.py not found -- skipping auto-start."
        return
    fi

    # Extract port from the webhook URL (default 8080)
    local port
    port=$(echo "$WEBHOOK_URL" | grep -oP ':\K[0-9]+(?=/)')
    port="${port:-8080}"

    # Check if something is already listening on the port
    if command -v lsof &>/dev/null && lsof -i :"$port" &>/dev/null; then
        info "Port ${port} already in use -- assuming server is running."
        return
    fi

    info "Starting webhook server on port ${port} ..."
    SERVER_PORT="$port" python3 "$server_script" &
    SERVER_PID=$!

    # Wait for server to be ready
    local retries=0
    while (( retries < 20 )); do
        if curl --silent --fail "http://localhost:${port}/health" &>/dev/null; then
            info "Server ready (PID ${SERVER_PID})."
            return
        fi
        sleep 0.5
        (( retries++ ))
    done
    fail "Server did not become ready within 10 seconds."
}

stop_server() {
    if [[ -n "$SERVER_PID" ]] && kill -0 "$SERVER_PID" 2>/dev/null; then
        info "Stopping webhook server (PID ${SERVER_PID})."
        kill "$SERVER_PID" 2>/dev/null || true
        wait "$SERVER_PID" 2>/dev/null || true
        SERVER_PID=""
    fi
}

# Ensure server is stopped on exit
trap stop_server EXIT

# ---------------------------------------------------------------------------
# Step 1: Unit tests
# ---------------------------------------------------------------------------

run_unit_tests() {
    header "Step 1: Running unit tests (pytest)"

    if [[ "$SKIP_UNIT_TESTS" == "1" ]]; then
        record_skip "Unit tests (SKIP_UNIT_TESTS=1)"
        return
    fi

    if ! command -v pytest &>/dev/null; then
        record_fail "pytest not found on PATH -- install with: pip install pytest"
        return
    fi

    local test_output
    local test_exit_code

    info "Running: pytest ${PROJECT_ROOT} -v --tb=short -q"
    test_output=$(pytest "${PROJECT_ROOT}" -v --tb=short -q 2>&1) || true
    test_exit_code=${PIPESTATUS[0]:-$?}

    if [[ $test_exit_code -eq 0 ]]; then
        record_pass "Unit tests passed."
    elif [[ $test_exit_code -eq 5 ]]; then
        # pytest exit code 5 means "no tests collected" -- not a failure.
        record_skip "No tests collected (pytest exit code 5)."
        info "Add tests under ${PROJECT_ROOT}/tests/ to enable this step."
    else
        record_fail "Unit tests failed (exit code ${test_exit_code})."
        # Show the last 30 lines of output for quick diagnosis.
        echo ""
        echo "$test_output" | tail -30
        echo ""
    fi
}

# ---------------------------------------------------------------------------
# Step 2: Simulate incident
# ---------------------------------------------------------------------------

simulate_incident() {
    header "Step 2: Simulating '${INCIDENT_TYPE}' incident"

    local simulator="${SCRIPT_DIR}/simulate_incident.py"

    if [[ ! -f "$simulator" ]]; then
        record_fail "simulate_incident.py not found at ${simulator}."
        return 1
    fi

    # First, verify the script can produce a valid JSON payload.
    local payload
    payload=$(WEBHOOK_URL="" python3 "$simulator" --type "$INCIDENT_TYPE" --project-id "$CI_PROJECT_ID" 2>/dev/null)

    if [[ -z "$payload" ]]; then
        record_fail "simulate_incident.py produced empty output."
        return 1
    fi

    # Validate JSON structure.
    if command -v jq &>/dev/null; then
        if ! echo "$payload" | jq empty 2>/dev/null; then
            record_fail "simulate_incident.py produced invalid JSON."
            return 1
        fi

        local payload_type
        payload_type=$(echo "$payload" | jq -r '.type')
        if [[ "$payload_type" != "$INCIDENT_TYPE" ]]; then
            record_fail "Payload type mismatch: expected '${INCIDENT_TYPE}', got '${payload_type}'."
            return 1
        fi
    fi

    record_pass "Incident payload generated successfully (type=${INCIDENT_TYPE})."

    # If not a dry run, POST the payload to the webhook receiver.
    if [[ "$DRY_RUN" == "1" ]]; then
        record_skip "Webhook delivery skipped (DRY_RUN=1)."
        return 0
    fi

    info "Sending payload to ${WEBHOOK_URL} ..."
    local http_code
    http_code=$(curl --silent --output /dev/null --write-out "%{http_code}" \
        --max-time 15 \
        --header "Content-Type: application/json" \
        --header "X-Incident-Simulator: test-full-flow" \
        --data "$payload" \
        "$WEBHOOK_URL" 2>/dev/null) || http_code="000"

    if [[ "$http_code" =~ ^2[0-9][0-9]$ ]]; then
        record_pass "Webhook accepted (HTTP ${http_code})."
    elif [[ "$http_code" == "000" ]]; then
        record_fail "Could not connect to ${WEBHOOK_URL} -- is the receiver running?"
        return 1
    else
        record_fail "Webhook rejected (HTTP ${http_code})."
        return 1
    fi
}

# ---------------------------------------------------------------------------
# Step 3: Verify artefacts
# ---------------------------------------------------------------------------

wait_for_condition() {
    # wait_for_condition <description> <check_function> [timeout_seconds]
    local description="$1"
    local check_fn="$2"
    local timeout="${3:-$WAIT_TIMEOUT}"
    local interval=5
    local elapsed=0

    info "Waiting up to ${timeout}s for: ${description}"

    while (( elapsed < timeout )); do
        if $check_fn 2>/dev/null; then
            return 0
        fi
        sleep "$interval"
        (( elapsed += interval ))
        printf "    ... %ds / %ds\r" "$elapsed" "$timeout"
    done
    echo ""  # Clear the progress line.
    return 1
}

check_issue_created() {
    # Check if a recent issue with the incident label exists.
    local response
    response=$(curl --silent --fail \
        --header "PRIVATE-TOKEN: ${GITLAB_TOKEN:-}" \
        "${GITLAB_API_URL}/projects/${CI_PROJECT_ID}/issues?labels=incident&state=opened&per_page=5&order_by=created_at&sort=desc" \
        2>/dev/null) || return 1

    if command -v jq &>/dev/null; then
        local count
        count=$(echo "$response" | jq 'length')
        [[ "$count" -gt 0 ]]
    else
        echo "$response" | grep -q '"iid"'
    fi
}

check_rca_posted() {
    # Check if the most recent incident issue has a note containing "Root Cause"
    # or "root cause" or "RCA".
    local issues_response
    issues_response=$(curl --silent --fail \
        --header "PRIVATE-TOKEN: ${GITLAB_TOKEN:-}" \
        "${GITLAB_API_URL}/projects/${CI_PROJECT_ID}/issues?labels=incident&state=opened&per_page=1&order_by=created_at&sort=desc" \
        2>/dev/null) || return 1

    local issue_iid
    if command -v jq &>/dev/null; then
        issue_iid=$(echo "$issues_response" | jq -r '.[0].iid // empty')
    else
        issue_iid=$(echo "$issues_response" | grep -o '"iid":[0-9]*' | head -n1 | grep -o '[0-9]*')
    fi

    [[ -n "$issue_iid" ]] || return 1

    local notes_response
    notes_response=$(curl --silent --fail \
        --header "PRIVATE-TOKEN: ${GITLAB_TOKEN:-}" \
        "${GITLAB_API_URL}/projects/${CI_PROJECT_ID}/issues/${issue_iid}/notes?per_page=50&order_by=created_at&sort=desc" \
        2>/dev/null) || return 1

    echo "$notes_response" | grep -iq "root.cause\|RCA\|root_cause"
}

check_mr_created() {
    # Check if a recent MR with the incident label or branch naming convention exists.
    local response
    response=$(curl --silent --fail \
        --header "PRIVATE-TOKEN: ${GITLAB_TOKEN:-}" \
        "${GITLAB_API_URL}/projects/${CI_PROJECT_ID}/merge_requests?labels=incident&state=opened&per_page=5&order_by=created_at&sort=desc" \
        2>/dev/null) || return 1

    if command -v jq &>/dev/null; then
        local count
        count=$(echo "$response" | jq 'length')
        [[ "$count" -gt 0 ]]
    else
        echo "$response" | grep -q '"iid"'
    fi
}

verify_artefacts() {
    header "Step 3: Verifying expected artefacts"

    if [[ "$DRY_RUN" == "1" ]]; then
        record_skip "Issue creation check (DRY_RUN=1)."
        record_skip "RCA comment check (DRY_RUN=1)."
        record_skip "Merge request check (DRY_RUN=1)."
        return
    fi

    if [[ -z "${GITLAB_TOKEN:-}" ]]; then
        record_skip "Issue creation check (GITLAB_TOKEN not set)."
        record_skip "RCA comment check (GITLAB_TOKEN not set)."
        record_skip "Merge request check (GITLAB_TOKEN not set)."
        info "Set GITLAB_TOKEN and CI_PROJECT_ID for live artefact verification."
        return
    fi

    # 3a: Issue created
    if wait_for_condition "GitLab issue created" check_issue_created; then
        record_pass "Incident issue created in project ${CI_PROJECT_ID}."
    else
        record_fail "No incident issue found within ${WAIT_TIMEOUT}s."
    fi

    # 3b: RCA comment posted
    if wait_for_condition "RCA comment posted on issue" check_rca_posted; then
        record_pass "Root-cause analysis posted on incident issue."
    else
        record_fail "No RCA comment found on incident issue within ${WAIT_TIMEOUT}s."
    fi

    # 3c: MR created
    if wait_for_condition "Fix merge request created" check_mr_created; then
        record_pass "Fix merge request opened in project ${CI_PROJECT_ID}."
    else
        record_fail "No fix MR found within ${WAIT_TIMEOUT}s."
    fi
}

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

print_summary() {
    header "Test Summary"
    echo ""
    printf "  Total : ${BOLD}%d${RESET}\n" "$TOTAL"
    printf "  Passed: ${GREEN}%d${RESET}\n" "$PASSED"
    printf "  Failed: ${RED}%d${RESET}\n" "$FAILED"
    printf "  Skipped: ${YELLOW}%d${RESET}\n" "$SKIPPED"
    echo ""

    if [[ "$FAILED" -gt 0 ]]; then
        printf "  ${RED}${BOLD}RESULT: FAIL${RESET}\n"
        echo ""
        return 1
    elif [[ "$PASSED" -eq 0 ]]; then
        printf "  ${YELLOW}${BOLD}RESULT: NO CHECKS RAN${RESET}\n"
        echo ""
        return 0
    else
        printf "  ${GREEN}${BOLD}RESULT: PASS${RESET}\n"
        echo ""
        return 0
    fi
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

main() {
    printf "\n${BOLD}${CYAN}"
    printf "  ============================================================\n"
    printf "  SRE Incident Responder -- Full Integration Test\n"
    printf "  ============================================================${RESET}\n"
    echo ""
    info "Project root   : ${PROJECT_ROOT}"
    info "Webhook URL    : ${WEBHOOK_URL}"
    info "Incident type  : ${INCIDENT_TYPE}"
    info "Dry run        : ${DRY_RUN}"
    info "Wait timeout   : ${WAIT_TIMEOUT}s"
    info "Date           : $(date -u +'%Y-%m-%dT%H:%M:%SZ')"

    run_unit_tests
    start_server
    simulate_incident
    verify_artefacts

    print_summary
    exit $?
}

main "$@"
