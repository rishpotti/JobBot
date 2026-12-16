"""PreToolUse hook for the job-scorer subagent: Read/Grep/Glob anywhere it already could, Write only to
work/scores/pass<1|2>_<NN>.json. The scorer holds untrusted posting text, so every other write is denied.
Exit 0 allows; exit 2 blocks (reason on stderr). Fails closed.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCORE_RE = re.compile(r"^pass[12]_\d{2}\.json$")


def decide(payload: dict, root: Path = ROOT) -> tuple[bool, str]:
    tool, inp = payload.get("tool_name"), payload.get("tool_input")
    if not isinstance(tool, str) or not isinstance(inp, dict):
        raise ValueError("malformed hook payload")
    if tool in ("Read", "Grep", "Glob"):
        return True, "read-only tool"
    if tool != "Write":
        return False, f"tool {tool} is not allowed for the scorer"
    raw = str(inp.get("file_path") or "")
    if not raw:
        return False, "Write without file_path"
    p = Path(raw)
    p = (p if p.is_absolute() else root / p).resolve()
    scores = (root / "work" / "scores").resolve()
    if os.path.normcase(str(p.parent)) != os.path.normcase(str(scores)) or not SCORE_RE.match(p.name):
        return False, "Write is limited to work/scores/pass<1|2>_<NN>.json"
    return True, "score file"


def main() -> int:
    try:
        allow, reason = decide(json.loads(sys.stdin.read()))
    except BaseException as exc:  # noqa: BLE001 - fail closed
        print(f"scorer_guard error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if allow:
        return 0
    print(f"scorer_guard: blocked: {reason}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
