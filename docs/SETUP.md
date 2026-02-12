# Setup Guide

Complete installation, configuration, and deployment instructions for the SRE Incident Responder agent.

---

## Prerequisites

Before you begin, ensure you have the following:

### Software Requirements

| Requirement | Minimum Version | Notes |
|-------------|----------------|-------|
| Python | 3.9+ | 3.11 recommended for best performance |
| pip | 21.0+ | For installing Python dependencies |
| Git | 2.30+ | For repository operations and revert MR creation |
| curl | 7.68+ | Used by setup scripts and webhook testing |
| jq | 1.6+ | Optional but recommended for JSON output formatting |

### GitLab Requirements

| Requirement | Details |
|-------------|---------|
| GitLab project | A project with CI/CD pipelines configured |
| API token | Personal access token or project token with `api` scope |
| Role | Maintainer or Owner role on the target project |
| CI/CD | At least one working pipeline on the `main` branch |

### Monitoring System (Optional)

To receive real alerts, you need one of the following configured to send webhooks:

- Prometheus Alertmanager
- Grafana Alerting
- Datadog Monitors
- PagerDuty Webhooks

For testing and demos, the built-in incident simulator (`scripts/simulate_incident.py`) can be used instead.

---

## Step-by-Step Installation

### 1. Clone the Repository

```bash
git clone https://gitlab.com/your-username/sre-incident-responder.git
cd sre-incident-responder
```

### 2. Create a Virtual Environment (Recommended)

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 3. Install Dependencies

```bash
pip install -r requirements.txt
```

This installs:

| Package | Purpose |
|---------|---------|
| `requests` | HTTP client for GitLab API and webhook delivery |
| `python-dateutil` | Timestamp parsing for commit analysis |
| `pyyaml` | Agent configuration file parsing |
| `pytest` | Test framework |
| `pytest-mock` | Mocking utilities for tests |
| `responses` | HTTP request mocking for tests |

### 4. Verify Installation

```bash
# Check Python version
python3 --version

# Run the test suite to verify everything works
pytest agents/ -v

# Verify the incident simulator runs
python3 scripts/simulate_incident.py --type auth_crash
```

You should see JSON output describing a simulated auth service crash.

---

## Environment Variable Configuration

### Required Variables

Set these before running the agent or any scripts:

```bash
export GITLAB_TOKEN="glpat-xxxxxxxxxxxxxxxxxxxx"
export CI_PROJECT_ID="12345"
```

| Variable | Description | Example |
|----------|-------------|---------|
| `GITLAB_TOKEN` | GitLab personal access token with `api` scope | `glpat-abc123def456` |
| `CI_PROJECT_ID` | Numeric ID of your GitLab project | `12345` |

### Optional Variables

```bash
export CI_API_V4_URL="https://gitlab.com/api/v4"
export WEBHOOK_URL="http://localhost:8080/webhook"
export WEBHOOK_SECRET="your-shared-secret"
export ALERT_WEBHOOK_SECRET="your-alert-verification-secret"
export SLACK_INCIDENT_CHANNEL="#incidents"
export SLACK_AGENT_ERRORS_CHANNEL="#agent-errors"
```

| Variable | Description | Default |
|----------|-------------|---------|
| `CI_API_V4_URL` | GitLab API base URL | `https://gitlab.com/api/v4` |
| `WEBHOOK_URL` | Endpoint where the agent receives webhooks | `http://localhost:8080/webhook` |
| `WEBHOOK_SECRET` | Shared secret for webhook payload verification | (none) |
| `ALERT_WEBHOOK_SECRET` | Secret for authenticating inbound alert webhooks | (none) |
| `SLACK_INCIDENT_CHANNEL` | Slack channel for incident notifications | (none) |
| `SLACK_AGENT_ERRORS_CHANNEL` | Slack channel for agent error notifications | (none) |
| `GITLAB_API_URL` | Alias for `CI_API_V4_URL` used by setup scripts | `https://gitlab.com/api/v4` |

### Finding Your Project ID

1. Navigate to your GitLab project in the browser.
2. On the project overview page, the Project ID is displayed below the project name.
3. Alternatively, use the API:

```bash
curl --header "PRIVATE-TOKEN: $GITLAB_TOKEN" \
  "https://gitlab.com/api/v4/projects?search=your-project-name" | jq '.[0].id'
```

### Creating a GitLab API Token

1. Go to **GitLab > User Settings > Access Tokens**.
2. Create a new token with the following settings:
   - **Name:** `sre-incident-responder`
   - **Expiration:** Set an appropriate expiration date
   - **Scopes:** Check `api` (full API access)
3. Copy the token value immediately -- it will not be shown again.

For CI/CD usage, store the token as a **CI/CD variable**:

1. Go to **Project > Settings > CI/CD > Variables**.
2. Add a variable:
   - **Key:** `GITLAB_TOKEN`
   - **Value:** Your token
   - **Flags:** Check "Mask variable" and "Protect variable"

---

## Webhook Setup

The agent receives alerts via webhooks. Use the provided setup script to register the webhook on your GitLab project.

### Automatic Setup

```bash
export GITLAB_TOKEN="glpat-xxxxxxxxxxxxxxxxxxxx"
export CI_PROJECT_ID="12345"

# Use defaults (localhost:8080)
./scripts/setup_webhooks.sh

# Or specify a custom endpoint and secret
WEBHOOK_URL="https://responder.example.com/webhook" \
WEBHOOK_SECRET="my-secret-token" \
./scripts/setup_webhooks.sh
```

The script will:

1. Check for an existing webhook matching the URL.
2. Create a new webhook or update the existing one.
3. Configure it to forward: pipeline events, deployment events, job events, merge request events, and issue events.

### Manual Setup

If you prefer to set up the webhook manually:

1. Go to **Project > Settings > Webhooks**.
2. Fill in the form:
   - **URL:** `https://your-responder-host/webhook`
   - **Secret token:** Your shared secret
   - **Trigger events:** Check the following:
     - Pipeline events
     - Deployment events
     - Job events
     - Merge request events
     - Issue events
   - **SSL verification:** Enable if using HTTPS
3. Click **Add webhook**.

### Configuring External Alert Sources

#### Prometheus Alertmanager

Add a webhook receiver to your `alertmanager.yml`:

```yaml
receivers:
  - name: 'sre-incident-responder'
    webhook_configs:
      - url: 'https://your-responder-host/incident-alert'
        send_resolved: false
        http_config:
          bearer_token: 'your-alert-webhook-secret'
```

#### Grafana

1. Go to **Alerting > Contact points**.
2. Add a new contact point of type **Webhook**.
3. Set the URL to `https://your-responder-host/incident-alert`.
4. Configure HTTP headers to include your authentication secret.

---

## Testing the Installation

### 1. Run Unit Tests

```bash
pytest agents/ -v
```

Expected output: all tests pass with no failures.

### 2. Generate a Test Alert Payload

```bash
# Print a simulated database timeout alert
python3 scripts/simulate_incident.py --type database_timeout

# Print a simulated auth crash alert
python3 scripts/simulate_incident.py --type auth_crash

# Print a simulated memory leak alert
python3 scripts/simulate_incident.py --type memory_leak
```

### 3. Send a Test Alert to a Running Instance

```bash
python3 scripts/simulate_incident.py \
  --type auth_crash \
  --webhook-url http://localhost:8080/webhook \
  --project-id $CI_PROJECT_ID \
  --verbose
```

### 4. Run the Full Integration Test

```bash
# Full live test (requires GITLAB_TOKEN and running webhook receiver)
./scripts/test_full_flow.sh

# Dry run (no live GitLab interaction)
DRY_RUN=1 ./scripts/test_full_flow.sh

# Skip unit tests, focus on integration
SKIP_UNIT_TESTS=1 ./scripts/test_full_flow.sh
```

The integration test will:

1. Run the pytest suite.
2. Simulate an incident and send it to the webhook.
3. Verify that a GitLab issue was created.
4. Verify that an RCA comment was posted.
5. Verify that a fix merge request was opened.

### 5. Validate Agent Configuration Files

```bash
python3 -c "
import yaml, sys
for path in [
    'agents/alert-orchestrator/agent.yml',
    'agents/context-collector/agent.yml',
    'agents/root-cause-analyzer/agent.yml',
    'agents/fix-proposer/agent.yml',
]:
    try:
        with open(path) as f:
            yaml.safe_load(f)
        print(f'  OK: {path}')
    except Exception as e:
        print(f'  FAIL: {path} -- {e}')
        sys.exit(1)
print('All agent configs are valid YAML.')
"
```

---

## Common Issues

### `GITLAB_TOKEN is not set`

**Cause:** The environment variable was not exported before running the script.

**Fix:**
```bash
export GITLAB_TOKEN="glpat-xxxxxxxxxxxxxxxxxxxx"
```

Make sure you use `export` -- without it, the variable is not available to child processes.

### `ModuleNotFoundError: No module named 'requests'`

**Cause:** Dependencies are not installed, or you are not in the virtual environment.

**Fix:**
```bash
source .venv/bin/activate
pip install -r requirements.txt
```

### `Connection refused` when sending webhooks

**Cause:** The webhook receiver is not running on the expected host and port.

**Fix:** Ensure the agent's webhook server is started. For local testing, verify the port matches:
```bash
echo $WEBHOOK_URL
# Should match where your receiver is listening
```

### `pytest: command not found`

**Cause:** pytest is not installed or not on your PATH.

**Fix:**
```bash
pip install pytest
# Or if using a virtual environment:
source .venv/bin/activate
```

### `HTTP 401 Unauthorized` from GitLab API

**Cause:** The API token is invalid, expired, or lacks the required `api` scope.

**Fix:**
1. Verify the token: `curl --header "PRIVATE-TOKEN: $GITLAB_TOKEN" "https://gitlab.com/api/v4/user"`
2. If that fails, generate a new token with `api` scope.
3. Ensure the token has not expired.

### `HTTP 404 Not Found` from GitLab API

**Cause:** The project ID is incorrect, or the token does not have access to the project.

**Fix:**
1. Verify the project ID in the GitLab UI (visible on the project overview page).
2. Confirm you have at least Maintainer role on the project.
3. Test access: `curl --header "PRIVATE-TOKEN: $GITLAB_TOKEN" "https://gitlab.com/api/v4/projects/$CI_PROJECT_ID"`

### YAML parsing errors in agent configs

**Cause:** The agent YAML files contain syntax errors.

**Fix:** Validate the files using the Python snippet in the testing section above, or use a YAML linter:
```bash
pip install yamllint
yamllint agents/*/agent.yml
```

---

## Next Steps

- Read [ARCHITECTURE.md](ARCHITECTURE.md) to understand how the agents communicate.
- Read [TROUBLESHOOTING.md](TROUBLESHOOTING.md) for debugging agent issues.
- Run the demo script in [DEMO_SCRIPT.md](DEMO_SCRIPT.md) to see the full flow in action.
