"""File-write permission rules in skills, agents and session scripts.

Claude Code accepts `Write(path)` rules but never matches a file write against them: only `Edit(path)` rules
pre-approve the Write and Edit tools. A `Write(path)` rule therefore does nothing, and an unattended run that relies on
one is denied (the 2026-12-27 weekly audit could not save its report). These tests keep such rules out, and pin the
apply session's write rules to exact files so the supervisor is never pre-approved for the rest of `work/`, such as
the armed-click record.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULE_RE = re.compile(r"\b(Write|Edit)\(([^)$]*)\)")


def _rule_files() -> list[Path]:
    files = list((ROOT / ".claude" / "skills").glob("*/SKILL.md"))
    files += list((ROOT / ".claude" / "agents").glob("*.md"))
    files += list((ROOT / "scripts").glob("*.ps1"))
    return sorted(files)


def _rules(path: Path, tool: str) -> set[str]:
    return {m.group(2) for m in RULE_RE.finditer(path.read_text(encoding="utf-8")) if m.group(1) == tool}


def test_no_write_path_rules() -> None:
    found = {str(p.relative_to(ROOT)): sorted(_rules(p, "Write")) for p in _rule_files() if _rules(p, "Write")}
    assert found == {}, f"use Edit(path), Write(path) rules never match: {found}"


def test_edit_rules_are_anchored() -> None:
    # a bare path is relative to the current directory and an allow rule then reads only <cwd>/path; anchor at the repo
    loose = {str(p.relative_to(ROOT)): sorted(r for r in _rules(p, "Edit") if not r.startswith("/"))
             for p in _rule_files()}
    assert {k: v for k, v in loose.items() if v} == {}


def test_apply_session_write_rules_are_exact() -> None:
    allowed = {"/work/judgments.json", "/work/plans/**", "/work/covers/**", "/work/apply/*/derived.json",
               "/work/apply/*/result.json", "/work/apply/*/page.txt"}
    assert _rules(ROOT / "scripts" / "apply_session.ps1", "Edit") == allowed
    # skills active inside an apply session grant their allowed-tools there too
    for skill in ("apply-batch", "retailor"):
        rules = _rules(ROOT / ".claude" / "skills" / skill / "SKILL.md", "Edit")
        assert rules and rules <= allowed, (skill, rules)


def test_tailor_session_matches_retailor_skill() -> None:
    assert _rules(ROOT / "scripts" / "tailor_session.ps1", "Edit") == \
        _rules(ROOT / ".claude" / "skills" / "retailor" / "SKILL.md", "Edit")


def test_weekly_audit_can_write_its_report() -> None:
    expected = {"/logs/audit-*.md"}
    assert _rules(ROOT / ".claude" / "skills" / "weekly-audit" / "SKILL.md", "Edit") == expected
    assert _rules(ROOT / "scripts" / "run_audit.ps1", "Edit") == expected
