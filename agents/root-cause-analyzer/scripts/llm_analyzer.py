"""LLM-powered semantic root cause analysis using Claude.

Augments the heuristic commit risk scoring with Claude-based semantic
analysis.  The LLM reads commit diffs, error logs, and incident context
to produce a natural-language explanation of the causal chain and a
confidence-adjusted risk score.

When the ``ANTHROPIC_API_KEY`` environment variable is not set the module
gracefully degrades -- ``analyze_with_llm`` returns ``None`` and the
pipeline falls back to heuristic-only analysis.
"""

from __future__ import annotations

import json
import logging
import os
import textwrap
from typing import Any

logger = logging.getLogger(__name__)

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MODEL_ID = os.environ.get("LLM_MODEL_ID", "claude-sonnet-4-5-20250929")
MAX_TOKENS = 4096


def _build_prompt(
    incident: dict[str, Any],
    scored_commits: list[dict[str, Any]],
    error_logs: list[dict[str, Any]],
    correlations: dict[str, Any],
) -> str:
    """Build the analysis prompt sent to Claude."""

    commit_sections: list[str] = []
    for i, c in enumerate(scored_commits[:5], 1):
        diff_text = ""
        for d in c.get("diff", []):
            patch = d.get("diff", "")
            if patch:
                diff_text += f"--- {d.get('old_path', '(new)')}\n"
                diff_text += f"+++ {d.get('new_path', '(deleted)')}\n"
                diff_text += patch[:3000] + "\n"

        commit_sections.append(textwrap.dedent(f"""\
            ### Commit {i}: `{c.get('sha', '?')[:8]}`
            - **Title:** {c.get('title', 'N/A')}
            - **Author:** {c.get('author_name', 'N/A')}
            - **Date:** {c.get('created_at', 'N/A')}
            - **Heuristic Risk Score:** {c.get('risk_score', 0)}/100
            - **Risk Flags:** {', '.join(c.get('risk_flags', [])) or 'none'}

            ```diff
            {diff_text.strip() or '(no diff available)'}
            ```
        """))

    error_sections: list[str] = []
    for i, e in enumerate(error_logs[:10], 1):
        text = e.get("log", "") or e.get("text", "")
        error_sections.append(f"**Error {i}** ({e.get('error_type', 'unknown')}):\n```\n{text[:2000]}\n```")

    corr_text = ""
    strongest = correlations.get("strongest_correlations", [])
    if strongest:
        lines = []
        for c in strongest[:5]:
            ev = "; ".join(c.get("evidence", [])[:2])
            lines.append(f"- `{c.get('commit_sha', '?')[:8]}` <-> Error #{c.get('error_index', '?')}: "
                         f"score={c.get('score', 0)} ({ev})")
        corr_text = "\n".join(lines)
    else:
        corr_text = "_No pre-computed correlations available._"

    service = incident.get("service", "unknown")
    severity = incident.get("severity", "unknown")
    message = incident.get("message", incident.get("alert", {}).get("annotations", {}).get("summary", ""))
    stack_trace = incident.get("stack_trace", "")

    return textwrap.dedent(f"""\
        You are an expert SRE performing root cause analysis on a production incident.

        ## Incident
        - **Service:** {service}
        - **Severity:** {severity}
        - **Message:** {message}
        - **Timestamp:** {incident.get('timestamp', 'N/A')}

        {"## Stack Trace" + chr(10) + "```" + chr(10) + stack_trace[:3000] + chr(10) + "```" if stack_trace else ""}

        ## Recent Commits (ranked by heuristic risk score)

        {chr(10).join(commit_sections)}

        ## Error Logs

        {chr(10).join(error_sections) if error_sections else "_No error logs available._"}

        ## Pre-computed Error-Commit Correlations

        {corr_text}

        ---

        ## Your Task

        Analyze the commits and error logs to determine the most likely root cause.
        Focus on:
        1. **Semantic analysis** of the diffs -- what does the code change actually do?
        2. **Causal chain** -- how could this change lead to the observed errors?
        3. **Evidence quality** -- how strong is the link between the change and the failure?

        Return a JSON object (and NOTHING else) with this structure:
        ```json
        {{
            "top_suspect_sha": "<8-char short SHA>",
            "confidence": <0.0 to 1.0>,
            "causal_chain": "<1-2 paragraph explanation of how the code change caused the incident>",
            "semantic_summary": "<1 paragraph human-readable RCA summary>",
            "risk_score_adjustment": <integer adjustment to add to the heuristic score, range -20 to +20>,
            "alternative_hypotheses": [
                {{
                    "sha": "<short SHA>",
                    "hypothesis": "<brief explanation>"
                }}
            ],
            "recommended_action": "revert | hotfix | investigate",
            "hotfix_hint": "<if recommended_action is hotfix, describe the minimal fix>"
        }}
        ```
    """)


def analyze_with_llm(
    incident: dict[str, Any],
    scored_commits: list[dict[str, Any]],
    error_logs: list[dict[str, Any]],
    correlations: dict[str, Any],
) -> dict[str, Any] | None:
    """Run LLM-powered semantic analysis on the incident context.

    Returns a dict with the LLM's analysis or ``None`` if the API key is
    not configured or the call fails.
    """
    if not ANTHROPIC_API_KEY:
        logger.info("ANTHROPIC_API_KEY not set; skipping LLM analysis.")
        return None

    try:
        import anthropic  # noqa: F811
    except ImportError:
        logger.warning("anthropic package not installed; skipping LLM analysis.")
        return None

    prompt = _build_prompt(incident, scored_commits, error_logs, correlations)

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        response = client.messages.create(
            model=MODEL_ID,
            max_tokens=MAX_TOKENS,
            messages=[{"role": "user", "content": prompt}],
        )

        text = response.content[0].text.strip()

        # Extract JSON from the response (handle markdown code blocks).
        if "```json" in text:
            text = text.split("```json", 1)[1].rsplit("```", 1)[0].strip()
        elif "```" in text:
            text = text.split("```", 1)[1].rsplit("```", 1)[0].strip()

        result = json.loads(text)
        logger.info(
            "LLM analysis complete: suspect=%s, confidence=%.2f, action=%s",
            result.get("top_suspect_sha", "?"),
            result.get("confidence", 0),
            result.get("recommended_action", "?"),
        )
        return result

    except json.JSONDecodeError as exc:
        logger.warning("Failed to parse LLM response as JSON: %s", exc)
        return None
    except Exception as exc:
        logger.warning("LLM analysis failed: %s", exc)
        return None


def build_enhanced_rca_report(
    heuristic_report: str,
    llm_analysis: dict[str, Any] | None,
) -> str:
    """Combine the heuristic RCA report with LLM semantic analysis.

    If ``llm_analysis`` is ``None``, returns the heuristic report unchanged.
    """
    if not llm_analysis:
        return heuristic_report

    lines = [heuristic_report, ""]

    lines += [
        "---",
        "",
        "### AI-Powered Semantic Analysis",
        "",
        f"**Confidence:** {llm_analysis.get('confidence', 0):.0%}",
        f"**Recommended Action:** {llm_analysis.get('recommended_action', 'investigate')}",
        "",
        "#### Causal Chain",
        "",
        llm_analysis.get("causal_chain", "_No causal chain available._"),
        "",
        "#### Summary",
        "",
        llm_analysis.get("semantic_summary", "_No summary available._"),
        "",
    ]

    if llm_analysis.get("hotfix_hint"):
        lines += [
            "#### Hotfix Hint",
            "",
            llm_analysis["hotfix_hint"],
            "",
        ]

    alternatives = llm_analysis.get("alternative_hypotheses", [])
    if alternatives:
        lines += [
            "#### Alternative Hypotheses",
            "",
        ]
        for alt in alternatives:
            lines.append(f"- `{alt.get('sha', '?')}`: {alt.get('hypothesis', '')}")
        lines.append("")

    lines += [
        "---",
        "_Semantic analysis powered by Claude (Anthropic)._",
    ]

    return "\n".join(lines)
