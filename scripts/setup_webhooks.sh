#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# setup_webhooks.sh -- Register GitLab webhooks for the SRE Incident Responder
#
# This script creates (or updates) a webhook on a GitLab project so that
# pipeline events and custom alert notifications are forwarded to the
# Incident Responder agent's webhook receiver.
#
# Required environment variables:
#   GITLAB_TOKEN    -- Personal access token or project token with
#                      "api" scope (maintainer role or above).
#   CI_PROJECT_ID   -- Numeric ID of the target GitLab project.
#
# Optional environment variables:
#   GITLAB_API_URL  -- Base URL of the GitLab API v4.
#                      Default: https://gitlab.com/api/v4
#   WEBHOOK_URL     -- The endpoint URL where the agent receives webhooks.
#                      Default: http://localhost:8080/webhook
#   WEBHOOK_SECRET  -- Secret token included in webhook deliveries for
#                      request verification.  Highly recommended for
#                      production use.
#
# Usage:
#   export GITLAB_TOKEN="glpat-xxxxx"
#   export CI_PROJECT_ID="12345"
#   ./setup_webhooks.sh
#
#   # With custom endpoint and secret:
#   WEBHOOK_URL=https://responder.example.com/webhook \
#   WEBHOOK_SECRET=mysecret \
#   ./setup_webhooks.sh
#
# Exit codes:
#   0 -- Webhook created/updated successfully.
#   1 -- Missing prerequisites or API error.
# ---------------------------------------------------------------------------

set -euo pipefail

# ---------------------------------------------------------------------------
# Configuration & defaults
# ---------------------------------------------------------------------------

GITLAB_API_URL="${GITLAB_API_URL:-https://gitlab.com/api/v4}"
WEBHOOK_URL="${WEBHOOK_URL:-http://localhost:8080/webhook}"
WEBHOOK_SECRET="${WEBHOOK_SECRET:-}"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

log_info()  { printf "\033[0;34m[INFO]\033[0m  %s\n" "$*"; }
log_ok()    { printf "\033[0;32m[OK]\033[0m    %s\n" "$*"; }
log_warn()  { printf "\033[0;33m[WARN]\033[0m  %s\n" "$*"; }
log_error() { printf "\033[0;31m[ERROR]\033[0m %s\n" "$*" >&2; }

usage() {
    cat <<'USAGE'
Usage: setup_webhooks.sh

Register a GitLab webhook for the SRE Incident Responder agent.

Required environment variables:
  GITLAB_TOKEN    Personal access token with "api" scope.
  CI_PROJECT_ID   Numeric ID of the target GitLab project.

Optional environment variables:
  GITLAB_API_URL  GitLab API base URL   (default: https://gitlab.com/api/v4)
  WEBHOOK_URL     Webhook receiver URL  (default: http://localhost:8080/webhook)
  WEBHOOK_SECRET  Secret for payload verification (recommended for production).

Examples:
  export GITLAB_TOKEN="glpat-xxxxx"
  export CI_PROJECT_ID="12345"
  ./setup_webhooks.sh

  WEBHOOK_URL=https://responder.example.com/webhook ./setup_webhooks.sh
USAGE
}

# ---------------------------------------------------------------------------
# Pre-flight checks
# ---------------------------------------------------------------------------

preflight() {
    local missing=0

    if [[ -z "${GITLAB_TOKEN:-}" ]]; then
        log_error "GITLAB_TOKEN is not set."
        missing=1
    fi

    if [[ -z "${CI_PROJECT_ID:-}" ]]; then
        log_error "CI_PROJECT_ID is not set."
        missing=1
    fi

    if ! command -v curl &>/dev/null; then
        log_error "'curl' is required but not found in PATH."
        missing=1
    fi

    if ! command -v jq &>/dev/null; then
        log_warn "'jq' is not installed -- JSON responses will not be pretty-printed."
    fi

    if [[ "$missing" -ne 0 ]]; then
        echo ""
        usage
        exit 1
    fi
}

# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------

gitlab_api() {
    # gitlab_api <METHOD> <endpoint> [extra curl args...]
    local method="$1"; shift
    local endpoint="$1"; shift
    local url="${GITLAB_API_URL}/projects/${CI_PROJECT_ID}${endpoint}"

    curl --silent --show-error --fail-with-body \
        --request "$method" \
        --header "PRIVATE-TOKEN: ${GITLAB_TOKEN}" \
        --header "Content-Type: application/json" \
        "$@" \
        "$url"
}

pretty_json() {
    if command -v jq &>/dev/null; then
        jq .
    else
        cat
    fi
}

# ---------------------------------------------------------------------------
# List existing webhooks
# ---------------------------------------------------------------------------

find_existing_webhook() {
    # Returns the ID of an existing webhook matching WEBHOOK_URL, or empty.
    local response
    response=$(gitlab_api GET "/hooks" 2>/dev/null) || {
        log_warn "Could not list existing webhooks -- will attempt to create a new one."
        echo ""
        return 0
    }

    if command -v jq &>/dev/null; then
        echo "$response" | jq -r --arg url "$WEBHOOK_URL" \
            '.[] | select(.url == $url) | .id' | head -n1
    else
        # Fallback: naive grep -- works for simple cases.
        echo "$response" | grep -o "\"id\":[0-9]*" | head -n1 | grep -o "[0-9]*"
    fi
}

# ---------------------------------------------------------------------------
# Create or update webhook
# ---------------------------------------------------------------------------

build_webhook_payload() {
    local payload
    payload=$(cat <<JSON
{
  "url": "${WEBHOOK_URL}",
  "push_events": false,
  "merge_requests_events": true,
  "pipeline_events": true,
  "deployment_events": true,
  "note_events": false,
  "tag_push_events": false,
  "confidential_issues_events": false,
  "issues_events": true,
  "job_events": true,
  "enable_ssl_verification": true
}
JSON
    )

    # Add the secret token if provided.
    if [[ -n "$WEBHOOK_SECRET" ]]; then
        if command -v jq &>/dev/null; then
            payload=$(echo "$payload" | jq --arg token "$WEBHOOK_SECRET" '. + {token: $token}')
        else
            # Inject before the closing brace.
            payload="${payload%\}}, \"token\": \"${WEBHOOK_SECRET}\"}"
        fi
    fi

    echo "$payload"
}

create_webhook() {
    local payload
    payload=$(build_webhook_payload)

    log_info "Creating new webhook for project ${CI_PROJECT_ID} ..."
    log_info "  Target URL: ${WEBHOOK_URL}"

    local response
    response=$(gitlab_api POST "/hooks" --data "$payload") || {
        log_error "Failed to create webhook.  API response:"
        echo "$response" | pretty_json >&2
        return 1
    }

    local hook_id
    if command -v jq &>/dev/null; then
        hook_id=$(echo "$response" | jq -r '.id')
    else
        hook_id=$(echo "$response" | grep -o '"id":[0-9]*' | head -n1 | grep -o '[0-9]*')
    fi

    log_ok "Webhook created successfully (id=${hook_id})."
    echo "$response" | pretty_json
}

update_webhook() {
    local hook_id="$1"
    local payload
    payload=$(build_webhook_payload)

    log_info "Updating existing webhook ${hook_id} for project ${CI_PROJECT_ID} ..."
    log_info "  Target URL: ${WEBHOOK_URL}"

    local response
    response=$(gitlab_api PUT "/hooks/${hook_id}" --data "$payload") || {
        log_error "Failed to update webhook.  API response:"
        echo "$response" | pretty_json >&2
        return 1
    }

    log_ok "Webhook updated successfully (id=${hook_id})."
    echo "$response" | pretty_json
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

main() {
    log_info "SRE Incident Responder -- Webhook Setup"
    log_info "========================================"
    log_info "GitLab API URL : ${GITLAB_API_URL}"
    log_info "Project ID     : ${CI_PROJECT_ID}"
    log_info "Webhook URL    : ${WEBHOOK_URL}"
    if [[ -n "$WEBHOOK_SECRET" ]]; then
        log_info "Webhook Secret : (set)"
    else
        log_warn "Webhook Secret : (not set -- consider setting WEBHOOK_SECRET for production)"
    fi
    echo ""

    preflight

    # Check whether a webhook for this URL already exists.
    local existing_id
    existing_id=$(find_existing_webhook)

    if [[ -n "$existing_id" ]]; then
        log_info "Found existing webhook with id=${existing_id}."
        update_webhook "$existing_id"
    else
        create_webhook
    fi

    echo ""
    log_ok "Webhook setup complete."
    log_info "The following event types will be forwarded:"
    log_info "  - Pipeline events"
    log_info "  - Deployment events"
    log_info "  - Job events"
    log_info "  - Merge request events"
    log_info "  - Issue events"
}

main "$@"
