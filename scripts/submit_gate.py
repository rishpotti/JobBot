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
- Phone mode (JOBBOT_APPROVAL_CHANNEL=app, nobody at the laptop): the armed click must carry an `approval_id`, and the
  click is allowed only if the database confirms, atomically and once, a "go" the user answered in the web app for this
  job (remote.consume_go); otherwise "deny". No prompt, no chat go: the approval row is the user's go.
Fails closed: any error denies. Standard library only on the normal path (the database code is imported lazily, only
for a phone-mode click), so it starts fast.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.guard_helpers import approval_channel, take_armed  # noqa: E402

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
    if approval_channel() == "app":
        return _phone_decision(armed)
    what = f"{armed.get('company') or armed.get('job_key')}: {armed.get('title', '')}".strip(": ")
    if armed.get("probe"):
        return "ask", ("TEST (dry run, harmless hover, nothing is submitted): allow it to confirm prompts reach you. "
                       f"{what}")
    return "ask", f"Submit the application to {what}? Allow only if you said go for this job."


def _consume_go(approval_id: int, job_key: str) -> bool:
    from jobbot import config
    from jobbot.store import remote  # lazy: psycopg is only needed for a phone-mode click

    config.load_env()
    return bool(remote.consume_go(approval_id, job_key))


def _phone_decision(armed: dict) -> tuple[str, str]:
    """Phone mode: allow only a click whose approval the database confirms as the user's web-answered go."""
    aid = armed.get("approval_id")
    key = str(armed.get("job_key") or "")
    if armed.get("probe") or isinstance(aid, bool) or not isinstance(aid, int) or aid <= 0 or not key:
        return "deny", "phone mode: the click needs the user's in-app go (approve KEY --submit --approval ID)"
    try:
        ok = _consume_go(aid, key)
    except Exception as e:  # noqa: BLE001 - fail closed: no database, no go
        return "deny", f"phone mode: the approval could not be verified ({type(e).__name__})"
    if ok:
        return "allow", f"the user approved this Submit in the app (approval {aid})"
    return "deny", f"phone mode: approval {aid} is not an unused go from the app for this job"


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
