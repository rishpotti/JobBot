"""PreToolUse hook for the `tailor` subagent. It holds untrusted posting text, so it may only:
read files; Write/Edit work/plans/<name>.json and work/covers/<name>.txt; and run exactly
`python -m scripts.render_resume work/plans/<name>.json [--out-dir work/resumes_dry] [--dry-run]` or
`python -m scripts.coverage keywords --job-key KEY`. Exit 0 allows; exit 2 blocks (reason on stderr). Fails closed.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLAN_RE = re.compile(r"^work/plans/[A-Za-z0-9._\-]+\.json$")
KEY_RE = re.compile(r"^[A-Za-z0-9:._\-/%?=~+]{1,300}$")  # url: keys carry / % ? = ~ +
BAD_CHARS = re.compile(r"[;&|<>`$()\r\n\"'{}]")
WRITE_AREAS = (("plans", ".json"), ("covers", ".txt"))


def _write_ok(raw: str, root: Path) -> bool:
    if not raw:
        return False
    p = Path(raw)
    p = (p if p.is_absolute() else root / p).resolve()
    for sub, suffix in WRITE_AREAS:
        area = (root / "work" / sub).resolve()
        if os.path.normcase(str(p.parent)) == os.path.normcase(str(area)) and p.suffix == suffix:
            return True
    return False


COVERAGE_RE = re.compile(r'^python -m scripts\.coverage keywords --job-key ("?)([^"\s]+)\1$')


def _command_ok(cmd: str) -> tuple[bool, str]:
    m = COVERAGE_RE.match(cmd.strip())
    if m and KEY_RE.match(m.group(2)):  # the key may be wrapped in double quotes; KEY_RE allows no quote or space
        return True, "coverage keywords"
    if BAD_CHARS.search(cmd):
        return False, "command has a forbidden character (no ; & | < > ` $ quotes or newlines)"
    t = cmd.split()
    if t[:3] == ["python", "-m", "scripts.render_resume"] and len(t) >= 4:
        if not PLAN_RE.match(t[3]) or ".." in t[3]:
            return False, "render_resume takes one plan path work/plans/<name>.json"
        rest = t[4:]
        while rest:
            if rest[0] == "--dry-run":
                rest = rest[1:]
            elif rest[0] == "--out-dir" and len(rest) >= 2 and rest[1] == "work/resumes_dry":
                rest = rest[2:]
            else:
                return False, f"render_resume option not allowed: {rest[0]}"
        return True, "render_resume"
    if t[:5] == ["python", "-m", "scripts.coverage", "keywords", "--job-key"]:
        if len(t) == 6 and KEY_RE.match(t[5]):
            return True, "coverage keywords"
        return False, "coverage keywords takes one unquoted job key (letters, digits and : . _ - / % ? = ~ +)"
    return False, "only render_resume and coverage keywords may be run"


def decide(payload: dict, root: Path = ROOT) -> tuple[bool, str]:
    tool, inp = payload.get("tool_name"), payload.get("tool_input")
    if not isinstance(tool, str) or not isinstance(inp, dict):
        raise ValueError("malformed hook payload")
    if tool in ("Read", "Grep", "Glob"):
        return True, "read-only tool"
    if tool in ("Write", "Edit"):
        if _write_ok(str(inp.get("file_path") or ""), root):
            return True, "plan or cover file"
        return False, "writes are limited to work/plans/*.json and work/covers/*.txt"
    if tool in ("Bash", "PowerShell"):
        return _command_ok(str(inp.get("command") or ""))
    return False, f"tool {tool} is not allowed for the tailor"


def main() -> int:
    try:
        allow, reason = decide(json.loads(sys.stdin.read()))
    except BaseException as exc:  # noqa: BLE001 - fail closed
        print(f"tailor_guard error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if allow:
        return 0
    print(f"tailor_guard: blocked: {reason}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
