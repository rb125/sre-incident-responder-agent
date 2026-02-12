# Architecture

Technical architecture of the SRE Incident Responder multi-agent system.

---

## System Overview

The SRE Incident Responder is a **four-agent pipeline** built on the GitLab Duo Agent Platform. Each agent has a single responsibility and communicates with the next agent through **custom events**. The pipeline transforms an incoming production alert into a tested, ready-to-merge fix in approximately three minutes.

### The Four Agents

| # | Agent | Responsibility | Input | Output |
|---|-------|---------------|-------|--------|
| 1 | **Alert Orchestrator** | Validates alerts, filters duplicates and false positives, creates incident tracking issue | Webhook payload or pipeline failure event | Incident issue + `investigation_started` event |
| 2 | **Context Collector** | Gathers commits, logs, pipeline history, deployment records | `investigation_started` event | Context bundle + `context_collected` event |
| 3 | **Root Cause Analyzer** | Scores commits by risk, correlates errors with code, generates RCA report | `context_collected` event | RCA report + `rca_completed` event |
| 4 | **Fix Proposer** | Creates revert MR or hotfix suggestion, triggers CI validation | `rca_completed` event | Merge request + remediation plan on issue |

---

## Architecture Diagram

```
                    External Monitoring                     GitLab CI/CD
                    (Prometheus, Grafana,                   Pipeline Events
                     Datadog, PagerDuty)
                           |                                     |
                           v                                     v
                  +------------------+      +--------------------+
                  | Webhook Endpoint |      | Pipeline Failure   |
                  | /incident-alert  |      | Event Listener     |
                  +--------+---------+      +---------+----------+
                           |                          |
                           +-----------+--------------+
                                       |
                                       v
                  +--------------------------------------------+
                  |         1. ALERT ORCHESTRATOR               |
                  |                                            |
                  |  - Validate alert (LLM-backed prompt)      |
                  |  - Check duplicates against recent issues   |
                  |  - Filter false positives                   |
                  |  - Create incident tracking issue           |
                  |  - Assign on-call engineer                  |
                  +---------------------+----------------------+
                                        |
                              emit: investigation_started
                              (incident metadata)
                                        |
                                        v
                  +--------------------------------------------+
                  |         2. CONTEXT COLLECTOR                |
                  |                                            |
                  |  - Fetch last 10 commits with diffs        |
                  |  - Fetch CI job logs (filtered by service)  |
                  |  - Fetch pipeline run history (last 5)      |
                  |  - Fetch deployment history (last 10)       |
                  |  - Package into context bundle              |
                  +---------------------+----------------------+
                                        |
                              emit: context_collected
                              (full context bundle)
                                        |
                                        v
                  +--------------------------------------------+
                  |         3. ROOT CAUSE ANALYZER             |
                  |                                            |
                  |  - Score commits (0-100 risk scale)        |
                  |  - Correlate errors with code changes       |
                  |  - Generate hypotheses (LLM-backed)         |
                  |  - Rank hypotheses against timeline          |
                  |  - Post RCA report to incident issue         |
                  +---------------------+----------------------+
                                        |
                              emit: rca_completed
                              (RCA report + top suspect)
                                        |
                                        v
                  +--------------------------------------------+
                  |         4. FIX PROPOSER                    |
                  |                                            |
                  |  - Determine fix strategy by confidence     |
                  |    - >80%: auto-revert                      |
                  |    - 60-80%: revert with human review       |
                  |    - <60%: investigation steps only          |
                  |  - Create revert branch + merge request      |
                  |  - Generate hotfix suggestion (LLM-backed)   |
                  |  - Trigger CI pipeline on revert branch       |
                  |  - Post remediation plan to issue             |
                  |  - Notify on-call engineer (Slack + email)    |
                  +---------------------+----------------------+
                                        |
                                        v
                  +--------------------------------------------+
                  |         HUMAN APPROVAL                     |
                  |                                            |
                  |  On-call engineer reviews the MR and        |
                  |  approves with a single click.              |
                  +--------------------------------------------+
```

---

## Agent Communication

### Custom Events

Agents communicate through the GitLab Duo Agent Platform's **custom event** system. Each agent emits a named event when it completes its work, and the next agent in the chain listens for that event.

```
Alert Orchestrator  --[investigation_started]-->  Context Collector
Context Collector   --[context_collected]------>  Root Cause Analyzer
Root Cause Analyzer --[rca_completed]---------->  Fix Proposer
```

### Event Payloads

Each event carries a structured payload that the downstream agent uses as its primary input. The payloads are designed to be self-contained so that each agent does not need to re-query data that was already fetched.

#### `investigation_started`

Emitted by the Alert Orchestrator after creating the incident issue.

```json
{
  "incident_issue_id": "42",
  "incident_issue_url": "https://gitlab.com/project/-/issues/42",
  "severity": "critical",
  "service": "payment-api",
  "message": "Error rate exceeded 10% on payment-api",
  "timestamp": "2025-01-15T10:30:00Z",
  "source": "prometheus",
  "metrics": { "error_rate": 10.5, "latency_p99": 6200 },
  "alert_id": "alert-prom-001",
  "validation_confidence": 0.9
}
```

#### `context_collected`

Emitted by the Context Collector after gathering all project data.

```json
{
  "incident_issue_id": "42",
  "incident_issue_url": "https://gitlab.com/project/-/issues/42",
  "severity": "critical",
  "service": "payment-api",
  "context_bundle": {
    "incident": { "..." : "incident metadata" },
    "commits": [ "...array of commit objects with diffs..." ],
    "job_logs": [ "...array of CI job log objects..." ],
    "pipelines": [ "...array of pipeline run objects..." ],
    "deployments": [ "...array of deployment objects..." ],
    "collection_metadata": {
      "lookback_hours": 6,
      "since_time": "2025-01-15T04:30:00Z",
      "collected_at": "2025-01-15T10:30:15Z"
    }
  }
}
```

#### `rca_completed`

Emitted by the Root Cause Analyzer after identifying the root cause.

```json
{
  "incident_issue_id": "42",
  "incident_issue_url": "https://gitlab.com/project/-/issues/42",
  "severity": "critical",
  "service": "payment-api",
  "rca_report": "## Root Cause Analysis\n...(Markdown report)...",
  "top_suspect": {
    "sha": "a1b2c3d4e5f6",
    "confidence": 0.87,
    "summary": "Batch payment processing endpoint exhausts DB connections",
    "title": "feat: add batch payment processing endpoint"
  },
  "scored_hypotheses": [ "...ranked hypotheses..." ],
  "correlation_matrix": [ "...error-commit correlations..." ],
  "context_bundle": { "...original context bundle..." }
}
```

---

## Data Flow

### What Gets Passed Between Agents

```
                    Alert Payload
                         |
                         v
              +---------------------+
              | Alert Orchestrator  |
              +---------------------+
                         |
                         | incident_issue_id
                         | severity, service
                         | timestamp, metrics
                         | validation_confidence
                         v
              +---------------------+
              | Context Collector   |
              +---------------------+
                         |
                         | context_bundle:
                         |   - commits (with diffs)
                         |   - job_logs
                         |   - pipelines
                         |   - deployments
                         |   - collection_metadata
                         v
              +---------------------+
              | Root Cause Analyzer |
              +---------------------+
                         |
                         | rca_report (Markdown)
                         | top_suspect (commit + confidence)
                         | scored_hypotheses
                         | correlation_matrix
                         | context_bundle (passed through)
                         v
              +---------------------+
              | Fix Proposer        |
              +---------------------+
                         |
                         | Revert MR (if confidence > 60%)
                         | Hotfix suggestion (always)
                         | Remediation plan (posted to issue)
                         | Notifications (Slack + email)
                         v
              +---------------------+
              | Human Approval      |
              +---------------------+
```

### Issue as Central Communication Hub

Throughout the pipeline, each agent posts progress updates as comments on the incident tracking issue. This creates a complete audit trail:

1. **Alert Orchestrator:** Creates the issue with incident metadata.
2. **Context Collector:** Posts "Context Collection Started" and "Context Collection Complete" comments with artifact counts.
3. **Root Cause Analyzer:** Posts "Root Cause Analysis Started" and the full RCA report.
4. **Fix Proposer:** Posts the remediation strategy, merge request link, CI results, and next steps.

---

## Technology Choices and Rationale

### GitLab Duo Agent Platform

| Choice | Rationale |
|--------|-----------|
| **Multi-agent architecture** | Each agent has a single, testable responsibility. Agents can be developed and debugged independently. |
| **Custom events for communication** | Decouples agents. Any agent can be replaced or upgraded without affecting others. The platform handles event routing and delivery guarantees. |
| **YAML-based agent configs** | Declarative configuration is easy to version control, review in MRs, and validate in CI. |
| **Webhook triggers** | Universal integration point. Any monitoring system that can send HTTP POST requests can trigger the pipeline. |

### Python

| Choice | Rationale |
|--------|-----------|
| **Python 3.9+** | Widely available, rich ecosystem for API clients and data processing. |
| **`requests` library** | Simple, well-tested HTTP client for GitLab API interaction. |
| **`pyyaml`** | Standard YAML parsing for agent configuration files. |
| **No framework dependency** | The scripts are lightweight and have no web framework dependency. The agent platform handles HTTP serving. |

### LLM Integration (Claude via GitLab Duo)

| Choice | Rationale |
|--------|-----------|
| **Prompt-backed tools** | Alert validation, hypothesis generation, and hotfix suggestion use LLM reasoning for tasks that require natural language understanding and nuanced judgment. |
| **Structured outputs** | LLM tools are configured with explicit input/output schemas to ensure predictable data formats. |
| **Script-backed tools for scoring** | Deterministic operations (commit risk scoring, error correlation) use Python scripts for reproducibility and testability. |

---

## Scoring Algorithm

The Root Cause Analyzer scores each commit on a **0-100 risk scale** composed of four weighted factors:

### Factor Breakdown

| Factor | Max Points | Weight | Description |
|--------|-----------|--------|-------------|
| **Temporal Proximity** | 40 | 40% | How close in time the commit was to the incident |
| **Code-Error Correlation** | 30 | 30% | Whether files changed in the commit appear in error logs |
| **Risk Patterns** | 15 | 15% | Whether the commit touches risky code patterns (DB, auth, cache, API) |
| **Risky File Paths** | 15 | 15% | Whether the commit modifies historically risky directories |

### Temporal Proximity Scoring

| Time Before Incident | Score (out of 40) |
|---------------------|-------------------|
| 0 - 1 hour | 40 |
| 1 - 3 hours | 30 |
| 3 - 6 hours | 20 |
| 6 - 12 hours | 10 |
| 12 - 24 hours | 4 |
| > 24 hours | 0 |

### Code-Error Correlation Scoring

| Match Type | Score (out of 30) |
|-----------|-------------------|
| 3+ direct file matches in error logs | 30 |
| 2 direct file matches | 25 |
| 1 direct file match | 20 |
| 2+ module-level matches | 15 |
| 1 module-level match | 10 |
| No matches | 0 |

Matching is performed by comparing file paths from commit diffs against file paths appearing in error log text and stack traces.

### Risk Pattern Categories

| Category | Weight | Examples |
|----------|--------|----------|
| Database changes | 1.0 | `ALTER TABLE`, `DROP TABLE`, `migration`, `connection_pool` |
| Authentication/authorization | 0.93 | `auth`, `token`, `session`, `jwt`, `oauth`, `password` |
| Caching logic | 0.85 | `cache_invalidat`, `redis`, `memcache`, `ttl` |
| API contract changes | 0.8 | `endpoint`, `route`, `serializ`, `breaking_change` |

### Risky File Paths

| Directory | Weight | Rationale |
|-----------|--------|-----------|
| `models/`, `database/`, `migrations/`, `schema/`, `db/` | 1.0 | Data layer changes have the highest blast radius |
| `auth/`, `middleware/`, `security/` | 0.8 | Security-critical paths |
| `config/`, `settings/`, `.env`, `deploy/`, `infrastructure/` | 0.6 | Configuration and infrastructure changes |
| `api/`, `routes/`, `controllers/`, `handlers/` | 0.45 | Request-handling paths |
| `services/`, `utils/`, `lib/`, `helpers/` | 0.2-0.25 | Business logic and utility code |

### Fix Strategy Decision

The Fix Proposer uses the top suspect's **confidence score** (derived from the hypothesis scoring step, not the raw risk score) to determine the remediation strategy:

| Confidence | Strategy | Action |
|-----------|----------|--------|
| > 80% | Auto-revert | Creates a revert MR, triggers CI, ready to merge |
| 60 - 80% | Revert with review | Creates a revert MR, flags it for engineer approval |
| < 60% | Investigation only | Posts investigation steps, no automated code changes |

---

## Security Model

### Access Control

| Principle | Implementation |
|-----------|---------------|
| **Least privilege** | The agent operates with read-only access by default. Only the Fix Proposer requires write access (branch creation, MR creation). |
| **Token scoping** | The GitLab API token requires `api` scope at Maintainer level. Store it as a masked, protected CI/CD variable. |
| **Human-in-the-loop** | The agent never auto-merges. All merge requests require explicit human approval before merging. |

### Webhook Security

| Mechanism | Description |
|-----------|-------------|
| **Shared secret** | Inbound webhooks are authenticated using a shared secret (`ALERT_WEBHOOK_SECRET`) to prevent unauthorized triggering. |
| **Rate limiting** | The Alert Orchestrator enforces rate limits (30 requests/minute, burst of 5) to prevent abuse. |
| **SSL verification** | Outbound webhook delivery and inbound webhook registration both enforce SSL verification. |

### Data Handling

| Concern | Mitigation |
|---------|-----------|
| **Sensitive tokens** | All tokens and secrets are stored as CI/CD variables, never in code or configuration files. |
| **Log data** | Error logs are processed in-memory and not persisted outside the GitLab issue comments. |
| **Audit trail** | All agent actions are recorded as issue comments, providing a complete, tamper-evident audit trail. |
| **Confidential issues** | The agent can be configured to create confidential issues for security-sensitive incidents. |

### Agent Isolation

Each agent runs as an independent unit with its own configuration, tools, and workflow. An agent can only:

1. Read data through its configured tools (GitLab API, scripts).
2. Write to the GitLab issue it was given.
3. Emit a single custom event to trigger the next agent.
4. Create branches and merge requests (Fix Proposer only).

No agent has direct access to the file system, database credentials, or production infrastructure.
