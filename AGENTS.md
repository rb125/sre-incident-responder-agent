# AGENTS.md - GitLab Duo Agent Platform Description

## Overview

The SRE Incident Responder is a multi-agent system built on the GitLab Duo Agent Platform. It autonomously investigates production incidents, generates evidence-based Root Cause Analysis (RCA), and proposes tested fixes.

## Agent Definitions

### Agent 1: Alert Orchestrator
- **Config:** `agents/alert-orchestrator/agent.yml`
- **Purpose:** Receives and validates incident alerts from external monitoring systems or GitLab pipeline failures
- **Triggers:** Webhook (`/incident-alert`), Pipeline failure events (critical severity)
- **Tools:** GitLab API (issues), alert validation
- **Output:** Incident tracking issue with extracted metadata

### Agent 2: Context Collector
- **Config:** `agents/context-collector/agent.yml`
- **Purpose:** Gathers all relevant context needed for root cause analysis
- **Triggers:** Custom event from Alert Orchestrator
- **Tools:** GitLab API (commits, pipelines, deployments), log fetching
- **Output:** Structured context bundle (commits with diffs, logs, pipeline history)

### Agent 3: Root Cause Analyzer
- **Config:** `agents/root-cause-analyzer/agent.yml`
- **Purpose:** Analyzes collected context to identify the most likely root cause
- **Triggers:** Custom event from Context Collector
- **Tools:** Commit risk scoring, error correlation, hypothesis generation
- **Output:** RCA report with suspect commits, evidence, confidence scores

### Agent 4: Fix Proposer
- **Config:** `agents/fix-proposer/agent.yml`
- **Purpose:** Creates and validates a fix for the identified root cause
- **Triggers:** Custom event from Root Cause Analyzer
- **Tools:** Git operations (revert, branch), GitLab API (MRs), CI pipeline execution
- **Output:** Revert MR (if high confidence) or hotfix suggestion

## Agent Communication Flow

```
Alert Orchestrator
  ├── Emits: investigation_started (with incident metadata)
  └── Creates: GitLab issue with label 'incident:active'

Context Collector
  ├── Listens: investigation_started
  ├── Emits: context_collected (with context bundle)
  └── Updates: GitLab issue with collection progress

Root Cause Analyzer
  ├── Listens: context_collected
  ├── Emits: rca_completed (with RCA report)
  └── Updates: GitLab issue with RCA findings

Fix Proposer
  ├── Listens: rca_completed
  ├── Creates: Revert MR or hotfix suggestion
  └── Updates: GitLab issue with fix proposal and test results
```

## Platform Features Used

- **Webhook Triggers:** For external alert ingestion (Grafana, Datadog, PagerDuty)
- **Pipeline Event Triggers:** For GitLab CI failure detection
- **Custom Events:** For inter-agent communication
- **GitLab API Tools:** For commits, MRs, issues, pipelines
- **LLM Integration:** Claude via GitLab Duo for natural language RCA generation
- **CI/CD Integration:** For running tests on proposed fixes

## Context Sources

Each agent has access to:
- **Project codebase:** File structure, key files, service dependencies
- **Recent activity:** Commits, MRs, deployments, pipeline runs
- **Incident history:** Past incidents and their resolutions
- **Error patterns:** Common failure modes and their signatures

## Security Considerations

- Agent operates with read-only access by default
- MR creation requires explicit GitLab API token with `api` scope
- Human approval is always required before merging fixes
- Agent never auto-merges; it only proposes fixes
- Sensitive data (tokens, credentials) are stored as CI/CD variables
