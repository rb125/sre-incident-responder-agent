# Troubleshooting Guide

Diagnosis and resolution steps for common issues with the SRE Incident Responder agent.

---

## Table of Contents

- [Common Issues and Solutions](#common-issues-and-solutions)
- [Debugging Agent Communication](#debugging-agent-communication)
- [API Authentication Problems](#api-authentication-problems)
- [Webhook Configuration Issues](#webhook-configuration-issues)
- [Test Failures](#test-failures)
- [Performance Tuning](#performance-tuning)

---

## Common Issues and Solutions

### Agent pipeline stops after Alert Orchestrator

**Symptoms:** The incident issue is created, but no "Context Collection Started" comment appears.

**Possible causes:**

1. The `investigation_started` event is not being emitted.
2. The Context Collector agent is not configured to listen for the event.
3. The event payload is malformed.

**Diagnosis:**

- Check the Alert Orchestrator logs for errors in the `start_investigation` step.
- Verify the `trigger_investigation` tool configuration in `agents/alert-orchestrator/agent.yml`:
  ```yaml
  event_name: investigation_started
  ```
- Confirm the Context Collector's trigger matches:
  ```yaml
  triggers:
    - type: custom_event
      event_name: investigation_started
      source_agent: alert-orchestrator
  ```

**Fix:** Ensure the event names match exactly between the emitting and listening agents. Event names are case-sensitive.

---

### No RCA report posted to the issue

**Symptoms:** Context collection completes, but the Root Cause Analyzer does not post findings.

**Possible causes:**

1. The `context_collected` event payload is missing required fields.
2. The commit risk scorer script encountered an error.
3. The LLM prompt for hypothesis generation timed out.

**Diagnosis:**

- Check the incident issue for a "Root Cause Analysis Started" comment. If it is missing, the event was not received.
- If the "Started" comment exists but no report follows, check for timeout issues. The RCA workflow has a 300-second maximum execution time.
- Validate that the context bundle contains at least one commit:
  ```bash
  # Verify commits are present in a sample context bundle
  python3 -c "
  import json
  with open('examples/sample-incident-1/commits.json') as f:
      data = json.load(f)
  print(f'Commits found: {len(data)}')
  "
  ```

**Fix:**

- If commits are empty, check the Context Collector's `fetch_recent_commits` tool configuration and the branch name setting.
- If the scorer fails, run it manually to identify the error:
  ```bash
  python3 agents/root-cause-analyzer/scripts/commit_risk_scorer.py \
    --commits examples/sample-incident-1/commits.json \
    --error-logs examples/sample-incident-1/logs.txt \
    --incident-time "2025-01-15T10:30:00Z" \
    --verbose
  ```

---

### Revert MR not created despite high confidence

**Symptoms:** The RCA report shows a high-confidence suspect, but no merge request is opened.

**Possible causes:**

1. The confidence score in the `rca_completed` event does not match the threshold.
2. The `create_revert_mr` script cannot access the GitLab API.
3. The suspect commit SHA is invalid or does not exist on the target branch.

**Diagnosis:**

- Check the "Remediation Strategy Selected" comment on the issue. It shows the strategy and confidence percentage.
- If strategy is `investigation_only`, the confidence is below 60%. This is correct behavior.
- Check if the Fix Proposer received the event by looking for the strategy comment.

**Fix:**

- Verify the confidence value in the `top_suspect` object is a float between 0.0 and 1.0, not a percentage (e.g., `0.87`, not `87`).
- Check the `create_revert.py` script can reach the API:
  ```bash
  curl --header "PRIVATE-TOKEN: $GITLAB_TOKEN" \
    "$CI_API_V4_URL/projects/$CI_PROJECT_ID/repository/commits?per_page=1"
  ```

---

### Incident issue created with wrong labels

**Symptoms:** The incident issue is missing labels like `incident:active` or `severity:critical`.

**Possible causes:**

1. The labels do not exist in the GitLab project.
2. The template variable expansion failed.

**Fix:**

Create the required labels in the project if they do not exist:

1. Go to **Project > Manage > Labels**.
2. Create labels: `incident:active`, `incident:investigating`, `incident:resolved`, `severity:critical`, `severity:high`.
3. Optionally set colors for visual distinction.

---

## Debugging Agent Communication

### Enabling Debug Logging

Each agent configuration has a `log_level` setting. Change it from `info` to `debug` for detailed traces:

```yaml
# In agents/<agent-name>/agent.yml
settings:
  log_level: debug
```

With debug logging enabled, you will see:

- Full event payloads sent and received
- Tool input/output data
- LLM prompt content and responses
- Workflow step transitions and variable values

### Tracing Event Flow

To verify the complete event chain is working:

1. **Check each event in sequence.** Look for these comments on the incident issue:

   | Agent | Expected Comment |
   |-------|-----------------|
   | Alert Orchestrator | Issue created (the issue body itself) |
   | Context Collector | "Context Collection Started" then "Context Collection Complete" |
   | Root Cause Analyzer | "Root Cause Analysis Started" then the RCA report |
   | Fix Proposer | "Remediation Strategy Selected" then "Remediation Plan" |

2. **If a comment is missing,** the corresponding agent did not activate. Check the previous agent's event emission step.

3. **Timing.** The full pipeline should complete within 3-5 minutes. If any agent takes longer than its `max_execution_time_seconds`, it is killed:

   | Agent | Max Execution Time |
   |-------|--------------------|
   | Alert Orchestrator | 120 seconds |
   | Context Collector | 180 seconds |
   | Root Cause Analyzer | 300 seconds |
   | Fix Proposer | 1200 seconds |

### Verifying Event Payloads

If you suspect an event payload is malformed, check the required fields defined in each agent's trigger configuration:

```bash
# Extract required fields from an agent config
python3 -c "
import yaml
with open('agents/context-collector/agent.yml') as f:
    config = yaml.safe_load(f)
trigger = config['triggers'][0]
required = trigger.get('payload_schema', {}).get('required_fields', [])
for field in required:
    print(f\"  {field['name']} ({field['type']}): {field.get('description', '')}\"[:80])
"
```

---

## API Authentication Problems

### Token Validation

Test that your token is valid and has the correct permissions:

```bash
# Test basic authentication
curl --silent --header "PRIVATE-TOKEN: $GITLAB_TOKEN" \
  "https://gitlab.com/api/v4/user" | python3 -m json.tool

# Test project access
curl --silent --header "PRIVATE-TOKEN: $GITLAB_TOKEN" \
  "https://gitlab.com/api/v4/projects/$CI_PROJECT_ID" | python3 -m json.tool

# Test issue creation permission
curl --silent --request POST \
  --header "PRIVATE-TOKEN: $GITLAB_TOKEN" \
  --header "Content-Type: application/json" \
  --data '{"title": "Test issue (can be deleted)", "labels": "test"}' \
  "https://gitlab.com/api/v4/projects/$CI_PROJECT_ID/issues" | python3 -m json.tool
```

### Common Authentication Errors

| HTTP Status | Meaning | Fix |
|------------|---------|-----|
| 401 | Token is invalid or expired | Regenerate the token with `api` scope |
| 403 | Token lacks permission for this action | Ensure Maintainer or Owner role on the project |
| 404 | Project not found or not accessible | Verify `CI_PROJECT_ID` and token access to the project |
| 429 | Rate limit exceeded | Wait and retry. Consider using a project-level token for higher limits |

### Token Scope Requirements

The agent requires an API token with the `api` scope, which grants:

- Read and write access to issues, merge requests, pipelines, and commits
- Branch creation for revert MRs
- Pipeline triggering on revert branches

If you want to restrict permissions, a project access token with `api` scope limited to the specific project is recommended over a personal access token.

---

## Webhook Configuration Issues

### Webhook Not Receiving Events

**Diagnosis:**

1. Check the webhook status in GitLab:
   - Go to **Project > Settings > Webhooks**.
   - Find your webhook and click "Edit".
   - Scroll down to "Recent events" to see delivery history.

2. Check for delivery failures:
   - HTTP 4xx/5xx responses indicate the receiver is rejecting the webhook.
   - "Connection refused" indicates the receiver is not running.
   - "SSL verification failed" indicates an HTTPS certificate problem.

**Fix:**

- For local development, disable SSL verification in the webhook settings.
- Ensure the webhook URL is reachable from the GitLab server. If running locally, use a tunnel (e.g., ngrok).
- Verify the receiver is listening on the correct port:
  ```bash
  curl -v http://localhost:8080/webhook
  ```

### Webhook Secret Mismatch

**Symptoms:** Webhook deliveries show as "sent" in GitLab, but the agent rejects them with 401 or 403.

**Fix:**

Ensure the `WEBHOOK_SECRET` matches in both places:

1. The value set in GitLab webhook configuration (under "Secret token").
2. The environment variable on the agent side:
   ```bash
   echo $WEBHOOK_SECRET
   ```

### Re-registering the Webhook

If the webhook is in a bad state, delete and re-create it:

```bash
# List existing webhooks
curl --silent --header "PRIVATE-TOKEN: $GITLAB_TOKEN" \
  "https://gitlab.com/api/v4/projects/$CI_PROJECT_ID/hooks" | python3 -m json.tool

# Delete a specific webhook by ID
curl --silent --request DELETE \
  --header "PRIVATE-TOKEN: $GITLAB_TOKEN" \
  "https://gitlab.com/api/v4/projects/$CI_PROJECT_ID/hooks/WEBHOOK_ID"

# Re-create using the setup script
./scripts/setup_webhooks.sh
```

### Testing Webhook Delivery Manually

Send a test payload directly to the webhook endpoint:

```bash
curl --verbose \
  --header "Content-Type: application/json" \
  --header "X-Gitlab-Token: $WEBHOOK_SECRET" \
  --data '{
    "severity": "critical",
    "service": "test-service",
    "message": "Test alert from manual curl",
    "timestamp": "2025-01-15T10:30:00Z",
    "source": "manual-test"
  }' \
  "$WEBHOOK_URL"
```

---

## Test Failures

### Unit Test Failures

#### `pytest` not finding tests

**Symptom:** `pytest` reports "no tests collected" (exit code 5).

**Fix:** Ensure you are running pytest from the project root with the correct path:

```bash
# From the project root
pytest agents/ -v

# Or run tests for a specific agent
pytest agents/alert-orchestrator/tests/ -v
pytest agents/root-cause-analyzer/tests/ -v
pytest agents/context-collector/tests/ -v
pytest agents/fix-proposer/tests/ -v
```

#### Import errors in tests

**Symptom:** `ModuleNotFoundError` when running tests.

**Fix:** The project uses `--import-mode=importlib` (configured in `pytest.ini`). Ensure you have:

1. The `pytest.ini` file in the project root with:
   ```ini
   [pytest]
   addopts = --import-mode=importlib
   ```
2. An `__init__.py` file in each test directory and script directory.

#### Timestamp parsing failures

**Symptom:** Tests involving temporal scoring produce unexpected results.

**Fix:** Ensure test data uses ISO 8601 timestamps with timezone information:

```python
# Correct
"2025-01-15T10:30:00Z"
"2025-01-15T10:30:00+00:00"

# Incorrect (no timezone)
"2025-01-15T10:30:00"
"2025-01-15 10:30:00"
```

### Integration Test Failures

#### `test_full_flow.sh` reports all SKIP

**Cause:** Environment variables are not set.

**Fix:**
```bash
export GITLAB_TOKEN="glpat-xxxxxxxxxxxxxxxxxxxx"
export CI_PROJECT_ID="12345"
./scripts/test_full_flow.sh
```

Or run in dry-run mode to test locally:
```bash
DRY_RUN=1 ./scripts/test_full_flow.sh
```

#### Artefact verification timeouts

**Symptom:** The test waits for the full `WAIT_TIMEOUT` (120 seconds) and then reports failure.

**Fix:**

- Increase the timeout: `WAIT_TIMEOUT=300 ./scripts/test_full_flow.sh`
- Check that the webhook receiver is running and processing events.
- Verify that the agent pipeline is not stuck at a specific step (check issue comments).

---

## Performance Tuning

### Reducing Pipeline Execution Time

The default pipeline runs in approximately 3 minutes. To optimize:

| Optimization | Where | Impact |
|-------------|-------|--------|
| Reduce commit lookback | Context Collector `count` parameter (default: 10) | Fewer commits to score = faster analysis |
| Reduce pipeline history | Context Collector `fetch_pipeline_runs` `per_page` (default: 5) | Less data to transfer |
| Increase API timeouts | Each agent's tool `timeout_seconds` | Prevents premature timeouts on slow APIs |
| Reduce LLM prompt size | Root Cause Analyzer prompt files | Faster LLM inference |

### API Rate Limiting

GitLab enforces API rate limits. If you hit them:

1. **Symptom:** HTTP 429 responses in agent logs.
2. **Built-in mitigation:** Each agent retries up to 3 times with exponential backoff (2s, 4s, 8s).
3. **Additional measures:**
   - Use a project access token (higher rate limits than personal tokens).
   - Reduce the number of API calls by lowering `per_page` values.
   - Increase the `backoff_seconds` in agent settings.

### Memory and Resource Usage

The agent scripts are lightweight. Typical resource usage:

| Component | Memory | CPU |
|-----------|--------|-----|
| Commit risk scorer | ~50 MB | Single-threaded |
| Error correlator | ~30 MB | Single-threaded |
| Incident simulator | ~20 MB | Single-threaded |

If processing very large diffs or log files, memory usage may increase. Consider limiting:

- Diff size per commit (GitLab API supports `per_page` for diff pages).
- Log lines per job (the `fetch_logs.py` script accepts time-range filters).

### Timeout Configuration

Each agent has per-tool and overall timeout settings. If timeouts are too aggressive for your environment:

```yaml
# agents/<agent-name>/agent.yml
settings:
  max_execution_time_seconds: 300  # Increase overall timeout

# Per-tool timeouts
tools:
  - name: fetch_recent_commits
    timeout_seconds: 60  # Increase if GitLab API is slow
```

Default timeout values:

| Agent | Max Execution | Most Sensitive Tool |
|-------|--------------|---------------------|
| Alert Orchestrator | 120s | `validate_alert` (30s) |
| Context Collector | 180s | `fetch_logs` (60s) |
| Root Cause Analyzer | 300s | `generate_hypothesis` (60s) |
| Fix Proposer | 1200s | `run_tests` (900s) |

The Fix Proposer has the longest timeout because it waits for the CI pipeline to complete on the revert branch, which depends on the project's test suite duration.
