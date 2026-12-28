"""PreToolUse hook of the apply-batch skill: the supervisor's only browser action is the one Submit click the user
approves directly.

The applier (a background subagent) cannot show a permission prompt, so Claude Code's classifier judges its Submit
click and may refuse it: it never sees the user's go, only an agent relaying it. Instead, after the user says go the
supervisor runs `apply_tools approve KEY --submit` (arms exactly one click: tab, ref, action) and makes that click
itself. This hook answers it with permissionDecision "ask", so Claude Code shows a real permission prompt (in the
terminal and in the Remote Control app) and the click runs only if the user allows it there.

- Calls from a subagent (the input has agent_id): no decision; the applier's own guard (applier_guard) rules them.
- Main session, browser tool: "ask" when it is exactly the armed click (used once, 15 minutes), otherwise "deny"
  (the supervisor never reads or drives pages).
Fails closed: any error denies. Standard library only, so it starts fast. (A session driven from the Claude app over
Remote Control answers the same prompt there.)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.guard_helpers import take_armed  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CHROME = "mcp__claude-in-chrome__"


def decide(event: dict, work: Path) -> tuple[str | None, str]:
    """(decision, reason); decision None = no opinion."""
    if event.get("agent_id"):
        return None, "subagent call: applier_guard decides"
    tool = str(event.get("tool_name", ""))
    if not tool.startswith(CHROME):
        return None, "not a browser tool"
    inp = event.get("tool_input") or {}
    if tool != CHROME + "computer":
        return "deny", "the supervisor never reads or drives pages; only the armed Submit click is allowed"
    action, tab, ref = str(inp.get("action", "")), inp.get("tabId"), str(inp.get("ref", ""))
    if inp.get("coordinate") or inp.get("text"):
        return "deny", "the armed click uses the ref only (no coordinates or text)"
    armed = take_armed(work, action, tab, ref)
    if armed is None:
        return "deny", "no armed click matches; run apply_tools approve KEY --submit after the user's go"
    what = f"{armed.get('company') or armed.get('job_key')}: {armed.get('title', '')}".strip(": ")
    if armed.get("probe"):
        return "ask", ("TEST (dry run, harmless hover, nothing is submitted): allow it to confirm prompts reach you. "
                       f"{what}")
    return "ask", f"Submit the application to {what}? Allow only if you said go for this job."


def main() -> int:
    try:
        event = json.loads(sys.stdin.read() or "{}")
        decision, reason = decide(event, ROOT / "work")
    except Exception as e:  # fail closed
        decision, reason = "deny", f"submit_gate error: {e}"
    if decision:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                                 "permissionDecisionReason": reason}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
