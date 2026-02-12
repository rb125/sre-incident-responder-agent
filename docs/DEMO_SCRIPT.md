# Demo Script

Scene-by-scene script for the 3-minute video demonstration of the SRE Incident Responder agent.

**Total duration:** 3 minutes (180 seconds)

---

## Technical Setup Needed Before Recording

### Environment Preparation

1. **GitLab project** with at least 10 recent commits on `main`, including some that touch database-related or auth-related files.
2. **Environment variables** set and verified:
   ```bash
   export GITLAB_TOKEN="glpat-xxxxxxxxxxxxxxxxxxxx"
   export CI_PROJECT_ID="your-project-id"
   export CI_API_V4_URL="https://gitlab.com/api/v4"
   ```
3. **Dependencies installed** and tests passing:
   ```bash
   source .venv/bin/activate
   pytest agents/ -v  # Verify all green
   ```
4. **Terminal** with a clean, large font (14-16pt), dark background for readability.
5. **GitLab UI** open in a browser tab, logged in, with the project's issues page ready.
6. **Two browser tabs** pre-loaded:
   - Tab 1: GitLab project issues list (filtered by `incident` label)
   - Tab 2: GitLab project merge requests list

### Pre-Recording Checklist

- [ ] Close all unnecessary browser tabs and applications
- [ ] Disable system notifications (Do Not Disturb mode)
- [ ] Set terminal to full-screen or a consistent window size
- [ ] Verify the incident simulator produces valid output:
  ```bash
  python3 scripts/simulate_incident.py --type database_timeout | head -5
  ```
- [ ] Clear any previous incident issues and MRs from the demo project (optional but recommended for a clean demo)

---

## Scene 1: The Problem (0:00 - 0:30)

**Duration:** 30 seconds

### What to Show on Screen

- A terminal showing a simulated production alert JSON payload.
- Optionally, a Grafana or monitoring dashboard screenshot showing error rate spikes (if available).

### Actions

1. Open terminal, briefly show the project directory structure:
   ```bash
   tree -L 2 --dirsfirst -I '__pycache__|.git|.pytest_cache'
   ```
2. Show a simulated alert payload to set the scene:
   ```bash
   python3 scripts/simulate_incident.py --type database_timeout 2>/dev/null | python3 -m json.tool | head -25
   ```

### Voiceover Text

> "It is 2 AM. Your database connection pool just exhausted in production. Payment processing is down, error rates are at 47%, and the on-call engineer's phone is ringing.
>
> Normally, this means 60 to 80 minutes of manual debugging: pulling logs, scanning recent commits, correlating errors with code changes, and building a fix under pressure.
>
> The SRE Incident Responder agent changes that. Built on the GitLab Duo Agent Platform, it handles the entire investigation automatically -- from alert to tested fix -- in about three minutes."

---

## Scene 2: Agent Architecture Overview (0:30 - 1:00)

**Duration:** 30 seconds

### What to Show on Screen

- Show the AGENTS.md file or the architecture diagram from ARCHITECTURE.md.
- Briefly scroll through one agent config file to show the YAML structure.

### Actions

1. Display the agent flow:
   ```bash
   head -58 AGENTS.md
   ```
2. Briefly show one agent config:
   ```bash
   head -30 agents/alert-orchestrator/agent.yml
   ```

### Voiceover Text

> "The system is a four-agent pipeline. Each agent has a single job and passes its output to the next through custom events.
>
> First, the Alert Orchestrator validates the incoming alert and creates an incident tracking issue. Then the Context Collector gathers the last 10 commits with diffs, CI logs, and deployment history. The Root Cause Analyzer scores each commit using a multi-factor risk algorithm and generates a root cause analysis. Finally, the Fix Proposer creates a revert merge request and triggers CI to validate it.
>
> Every agent is configured in a declarative YAML file. No custom web servers, no complex orchestration -- just the GitLab Duo Agent Platform."

---

## Scene 3: Triggering an Incident (1:00 - 1:40)

**Duration:** 40 seconds

### What to Show on Screen

- Terminal: run the incident simulator.
- Browser: switch to GitLab issues page and show the newly created incident issue.

### Actions

1. Trigger the simulated incident:
   ```bash
   python3 scripts/simulate_incident.py \
     --type database_timeout \
     --webhook-url http://localhost:8080/webhook \
     --project-id $CI_PROJECT_ID \
     --verbose
   ```
   *(If a live webhook receiver is not available, show the dry-run payload and then switch to a pre-created incident issue in GitLab.)*

2. Switch to browser -- show the incident issue that was created:
   - Title: `[CRITICAL] payment-api - PostgreSQL connection pool exhausted`
   - Labels: `incident:active`, `severity:critical`, `service:payment-api`
   - Body: structured incident metadata table

3. Scroll down to show the agent comments being posted in sequence:
   - "Context Collection Started" comment with collection parameters
   - "Context Collection Complete" comment with artifact counts
   - "Root Cause Analysis Started" comment

### Voiceover Text

> "Let's trigger a simulated incident. I am sending a database connection timeout alert to the agent's webhook endpoint. This is the same JSON payload that Prometheus Alertmanager or Grafana would send.
>
> Within seconds, the Alert Orchestrator validates the alert, confirms it is not a duplicate, and creates a GitLab issue to track the incident. You can see the structured metadata: severity, service, metrics at alert time.
>
> Now watch the issue comments. The Context Collector has gathered 10 commits, 4 job logs, 5 pipeline runs, and 8 deployments. All of that context is now being handed to the Root Cause Analyzer."

---

## Scene 4: Root Cause Analysis and Fix (1:40 - 2:30)

**Duration:** 50 seconds

### What to Show on Screen

- Browser: the RCA report posted as an issue comment.
- Browser: the remediation plan comment with the merge request link.
- Browser: the merge request itself, showing the revert diff and CI pipeline status.

### Actions

1. Show the RCA report comment on the issue:
   - Scroll through the summary, timeline, evidence, and confidence score.
   - Highlight the suspect commit identification.

2. Show the remediation plan comment:
   - Fix strategy (e.g., "Auto Revert" at 87% confidence).
   - Link to the merge request.
   - CI validation results (passed/failed).

3. Click through to the merge request:
   - Show the MR title: `Revert "feat: add batch payment processing endpoint"`
   - Show the MR description with embedded RCA summary.
   - Show the CI pipeline status (green checkmark if tests pass).

### Voiceover Text

> "Here is the Root Cause Analysis. The agent scored every recent commit on a 0-to-100 risk scale, evaluating temporal proximity, code-error correlation, risky patterns like database changes, and high-risk file paths.
>
> The top suspect is commit a1b2c3d -- 'add batch payment processing endpoint' -- with a risk score of 85. It was deployed within the last hour, it touches the database connection pool configuration, and the files it changed appear directly in the error stack traces.
>
> Based on 87% confidence, the Fix Proposer chose the auto-revert strategy. It created a revert merge request, triggered the CI pipeline, and all tests pass. The on-call engineer can merge this with a single click.
>
> The full remediation plan is posted right here on the issue: the suspect commit, the RCA summary, the merge request link, CI results, and next steps."

---

## Scene 5: Results and Impact (2:30 - 3:00)

**Duration:** 30 seconds

### What to Show on Screen

- Terminal: run the test suite to show everything passes.
- A summary slide or terminal output showing the before/after impact metrics.

### Actions

1. Run the test suite:
   ```bash
   pytest agents/ -v --tb=short
   ```
2. Show the impact summary (either as a slide, or type it out in the terminal):
   ```
   BEFORE:  60 minutes to root cause, developer sleep interrupted
   AFTER:   3 minutes to root cause, ready-to-merge fix waiting

   Time to RCA:            60 min  -->  3 min   (95% reduction)
   Developer sleep:        Interrupted --> Uninterrupted
   Downtime per incident:  60+ min --> ~8 min
   Root cause accuracy:    Varies  --> 80%+
   ```

### Voiceover Text

> "The entire pipeline -- from alert to tested fix -- completed in under three minutes. No developer was woken up. The on-call engineer reviews a clean merge request with full context, merges it, and goes back to sleep.
>
> This is 95% faster than manual incident response. And every action is auditable right in the GitLab issue.
>
> The SRE Incident Responder: autonomous incident response, built entirely on the GitLab Duo Agent Platform."

---

## Tips for Recording

### General

- **Rehearse at least twice** before recording. The 3-minute limit is tight.
- **Pre-create artifacts** if your live environment is unreliable. It is acceptable to have the GitLab issues and MRs already created and simply walk through them.
- **Use a script teleprompter** or place the voiceover text on a second monitor.
- **Record the voiceover separately** from the screen recording if that produces better audio quality.

### Terminal

- Use a **large, monospaced font** (14-16pt) so text is readable in the video.
- Set your terminal to **120 columns wide** minimum.
- Use a **dark background** with high-contrast text (white or green on black works well).
- **Pre-type long commands** in a script file and paste them, rather than typing live.

### Browser

- **Zoom to 125-150%** in the browser so GitLab UI elements are readable.
- **Collapse the GitLab sidebar** to maximize content area.
- **Pre-load all pages** so there is no loading delay during the demo.
- Avoid showing bookmarks, browser extensions, or personal information.

### Timing

| Scene | Start | End | Duration |
|-------|-------|-----|----------|
| 1. The Problem | 0:00 | 0:30 | 30s |
| 2. Architecture Overview | 0:30 | 1:00 | 30s |
| 3. Triggering an Incident | 1:00 | 1:40 | 40s |
| 4. RCA and Fix | 1:40 | 2:30 | 50s |
| 5. Results and Impact | 2:30 | 3:00 | 30s |

### Fallback Plan

If the live demo fails during recording:

1. Use the `--type database_timeout` dry-run output to show the payload.
2. Switch to pre-created GitLab issues and MRs that demonstrate the same flow.
3. Run `DRY_RUN=1 ./scripts/test_full_flow.sh` to show the test framework working.
4. The scoring algorithm can be demonstrated with the unit tests:
   ```bash
   pytest agents/root-cause-analyzer/tests/ -v
   ```
