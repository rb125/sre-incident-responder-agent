"""LLM-powered hotfix suggestion using Claude.

Analyzes the suspect commit diff and error context to propose a minimal
targeted code fix as an alternative to a full revert.  When the LLM
determines that a surgical fix is feasible and lower-risk than a revert,
the fix proposer can create a hotfix branch with the suggested changes.

When ``ANTHROPIC_API_KEY`` is not set the module gracefully degrades --
``suggest_hotfix`` returns ``None``.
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


def _build_hotfix_prompt(
    suspect_commit: dict[str, Any],
    error_logs: list[dict[str, Any]],
    rca_summary: str,
    llm_analysis: dict[str, Any] | None,
) -> str:
    """Build the hotfix suggestion prompt for Claude."""

    diff_text = ""
    for d in suspect_commit.get("diff", []):
        patch = d.get("diff", "")
        if patch:
            diff_text += f"--- {d.get('old_path', '(new)')}\n"
            diff_text += f"+++ {d.get('new_path', '(deleted)')}\n"
            diff_text += patch + "\n"

    error_sections: list[str] = []
    for i, e in enumerate(error_logs[:5], 1):
        text = e.get("log", "") or e.get("text", "")
        error_sections.append(f"**Error {i}** ({e.get('error_type', 'unknown')}):\n```\n{text[:2000]}\n```")

    llm_context = ""
    if llm_analysis:
        llm_context = textwrap.dedent(f"""\
            ## AI Analysis Context
            - **Causal chain:** {llm_analysis.get('causal_chain', 'N/A')}
            - **Hotfix hint:** {llm_analysis.get('hotfix_hint', 'N/A')}
            - **Confidence:** {llm_analysis.get('confidence', 0):.0%}
        """)

    return textwrap.dedent(f"""\
        You are an expert SRE and senior software engineer. Analyze the following
        suspect commit that caused a production incident and suggest the **smallest
        possible code change** to fix the issue without a full revert.

        ## Suspect Commit: `{suspect_commit.get('sha', '?')[:8]}`
        **Message:** {suspect_commit.get('title', 'N/A')}

        ```diff
        {diff_text.strip() or '(no diff available)'}
        ```

        ## Error Logs
        {chr(10).join(error_sections) if error_sections else '_No error logs available._'}

        ## RCA Summary
        {rca_summary}

        {llm_context}

        ---

        ## Instructions

        1. Identify the exact lines that introduced the bug.
        2. Determine if a minimal fix (<=5 lines) is feasible.
        3. If yes, propose the exact code change.
        4. If no, recommend a full revert.

        Return a JSON object (and NOTHING else):
        ```json
        {{
            "is_revert_preferred": <boolean>,
            "revert_reason": "<if true, why revert is safer>",
            "hotfix": {{
                "changes": [
                    {{
                        "file": "<path>",
                        "current_code": "<broken code>",
                        "proposed_code": "<fixed code>",
                        "explanation": "<why this fixes it>"
                    }}
                ],
                "total_lines_changed": <number>,
                "fix_type": "<restore_deleted | modify_value | add_guard | config_change>"
            }},
            "explanation": "<human-readable explanation of the fix>",
            "risk_level": "<low | medium | high>",
            "confidence": <0.0 to 1.0>,
            "testing_recommendations": ["<tests to run>"]
        }}
        ```
    """)


def suggest_hotfix(
    suspect_commit: dict[str, Any],
    error_logs: list[dict[str, Any]],
    rca_summary: str,
    llm_analysis: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Use Claude to suggest a targeted hotfix for the suspect commit.

    Returns a dict with the hotfix suggestion or ``None`` if unavailable.
    """
    if not ANTHROPIC_API_KEY:
        logger.info("ANTHROPIC_API_KEY not set; skipping LLM hotfix suggestion.")
        return None

    try:
        import anthropic
    except ImportError:
        logger.warning("anthropic package not installed; skipping LLM hotfix.")
        return None

    prompt = _build_hotfix_prompt(suspect_commit, error_logs, rca_summary, llm_analysis)

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        response = client.messages.create(
            model=MODEL_ID,
            max_tokens=MAX_TOKENS,
            messages=[{"role": "user", "content": prompt}],
        )

        text = response.content[0].text.strip()
        if "```json" in text:
            text = text.split("```json", 1)[1].rsplit("```", 1)[0].strip()
        elif "```" in text:
            text = text.split("```", 1)[1].rsplit("```", 1)[0].strip()

        result = json.loads(text)
        logger.info(
            "LLM hotfix suggestion: revert_preferred=%s, confidence=%.2f, risk=%s",
            result.get("is_revert_preferred", True),
            result.get("confidence", 0),
            result.get("risk_level", "?"),
        )
        return result

    except json.JSONDecodeError as exc:
        logger.warning("Failed to parse LLM hotfix response as JSON: %s", exc)
        return None
    except Exception as exc:
        logger.warning("LLM hotfix suggestion failed: %s", exc)
        return None


def format_hotfix_comment(hotfix: dict[str, Any]) -> str:
    """Format the LLM hotfix suggestion as a Markdown comment for the issue."""
    if not hotfix:
        return ""

    lines = [
        "## AI-Suggested Hotfix",
        "",
    ]

    if hotfix.get("is_revert_preferred"):
        lines += [
            f"**Recommendation:** Full revert preferred",
            f"**Reason:** {hotfix.get('revert_reason', 'N/A')}",
            "",
        ]
    else:
        lines += [
            f"**Recommendation:** Targeted hotfix",
            f"**Risk Level:** {hotfix.get('risk_level', 'unknown')}",
            f"**Confidence:** {hotfix.get('confidence', 0):.0%}",
            "",
        ]

        changes = hotfix.get("hotfix", {}).get("changes", [])
        if changes:
            lines.append("### Proposed Changes")
            lines.append("")
            for change in changes:
                lines += [
                    f"**File:** `{change.get('file', '?')}`",
                    "",
                    "Current (broken):",
                    "```",
                    change.get("current_code", ""),
                    "```",
                    "",
                    "Proposed (fixed):",
                    "```",
                    change.get("proposed_code", ""),
                    "```",
                    "",
                    f"**Why:** {change.get('explanation', '')}",
                    "",
                ]

    lines += [
        "### Explanation",
        "",
        hotfix.get("explanation", "_No explanation available._"),
        "",
    ]

    testing = hotfix.get("testing_recommendations", [])
    if testing:
        lines += ["### Testing", ""]
        for t in testing:
            lines.append(f"- {t}")
        lines.append("")

    lines += [
        "---",
        "_Hotfix suggestion powered by Claude (Anthropic)._",
    ]

    return "\n".join(lines)
