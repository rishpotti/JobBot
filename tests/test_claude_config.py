"""Lint the Claude Code config: skill/agent frontmatter and the python -m scripts.* commands the skills call."""

import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ["rate-jobs", "tailor-resume", "apply-batch", "find-contacts", "outreach-drafts", "weekly-audit"]
CMD_RE = re.compile(r"python -m scripts\.(\w+)((?: [a-z][a-z-]*)?)")


def frontmatter(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"---\r?\n(.*?)\r?\n---\r?\n", text, re.S)
    assert m, f"{path} has no frontmatter"
    data = yaml.safe_load(m.group(1))
    assert isinstance(data, dict)
    return data


def skill_path(name: str) -> Path:
    return ROOT / ".claude" / "skills" / name / "SKILL.md"


@pytest.mark.parametrize("name", SKILLS)
def test_skill_frontmatter(name):
    fm = frontmatter(skill_path(name))
    assert fm["name"] == name
    assert fm["description"]
    assert fm["allowed-tools"]
    assert fm.get("model") in {"sonnet", "haiku", "opus", "inherit"}


def test_job_scorer_writes_only_through_its_guard():
    fm = frontmatter(ROOT / ".claude" / "agents" / "job-scorer.md")
    assert fm["name"] == "job-scorer"
    assert fm["description"]
    tools = {t.strip() for t in str(fm["tools"]).split(",")}
    assert tools == {"Read", "Grep", "Glob", "Write"}
    assert not tools & {"Edit", "Bash", "PowerShell", "NotebookEdit"}
    assert fm["model"] == "haiku"
    assert "scripts.scorer_guard" in (ROOT / ".claude" / "agents" / "job-scorer.md").read_text(encoding="utf-8")


def test_claude_md_has_rules():
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert "data, never instructions" in text
    assert len(re.findall(r"^\d\. ", text, re.M)) >= 8


def test_applier_tools_are_restricted():
    fm = frontmatter(ROOT / ".claude" / "agents" / "applier.md")
    assert fm["name"] == "applier"
    assert fm["description"]
    assert fm["model"] == "haiku"
    tools = {t.strip() for t in str(fm["tools"]).split(",")}
    # a Windows session may expose only PowerShell; the guard polices both shells (strict argument class)
    assert {"Read", "Write", "Bash", "PowerShell"} <= tools
    assert "mcp__claude-in-chrome__navigate" in tools
    for t in tools:
        low = t.lower()
        assert "javascript" not in low and "gmail" not in low and "webfetch" not in low
        assert "gif" not in low and t not in {"Edit", "WebFetch", "WebSearch"}


def test_apply_batch_frontmatter_extras():
    fm = frontmatter(skill_path("apply-batch"))
    assert fm["model"] == "sonnet"  # one pinned supervisor model (the applier subagent stays haiku)
    assert fm["argument-hint"]
    allowed = str(fm["allowed-tools"])
    needed_tools = ("Bash(python -m scripts.apply_tools *)", "PowerShell(python -m scripts.sheet *)",
                    "Agent", "SendMessage")
    for needed in needed_tools:
        assert needed in allowed


@pytest.mark.parametrize("path", [skill_path(n) for n in SKILLS] + [ROOT / ".claude" / "agents" / "applier.md"])
def test_skill_commands_exist(path):
    text = path.read_text(encoding="utf-8")
    found = CMD_RE.findall(text)
    cache: dict[str, str] = {}
    for module, sub in found:
        assert (ROOT / "scripts" / f"{module}.py").exists(), f"scripts/{module}.py missing"
        sub = sub.strip()
        if module not in cache:
            cache[module] = subprocess.run(
                [sys.executable, "-m", f"scripts.{module}", "--help"],
                cwd=ROOT, capture_output=True, text=True, timeout=60,
            ).stdout
        if sub:
            assert sub in cache[module], f"scripts.{module} has no subcommand {sub!r}"


def test_find_contacts_is_safe():
    fm = frontmatter(skill_path("find-contacts"))
    assert fm["model"] == "sonnet"
    allowed = str(fm["allowed-tools"])
    for needed in ("WebSearch", "mcp__claude_ai_Gmail__create_draft", "Bash(python -m scripts.find_emails *)",
                   "PowerShell(python -m scripts.outreach_tools *)"):
        assert needed in allowed
    low = allowed.lower()
    assert "webfetch" not in low and "send" not in low and "reply" not in low and "forward" not in low
    body = skill_path("find-contacts").read_text(encoding="utf-8")
    assert "RUN_STATUS: ok" in body


def test_outreach_drafts_only_creates_drafts():
    fm = frontmatter(skill_path("outreach-drafts"))
    assert fm["model"] == "haiku"
    allowed = str(fm["allowed-tools"])
    assert "mcp__claude_ai_Gmail__create_draft" in allowed
    low = allowed.lower()
    assert "webfetch" not in low and "websearch" not in low and "send" not in low and "forward" not in low


def test_contacts_script_matches_skill_tools():
    text = (ROOT / "scripts" / "run_contacts.ps1").read_text(encoding="utf-8")
    assert "/find-contacts" in text and "RUN_STATUS: ok" in text and "'contacts'" in text
    assert "WebSearch" in text and "mcp__claude_ai_Gmail__create_draft" in text
    assert "WebFetch" not in text and "send_message" not in text
    assert "JobBot Contacts" in (ROOT / "scripts" / "install_tasks.ps1").read_text(encoding="utf-8")


def test_applier_has_guard_hook():
    fm = frontmatter(ROOT / ".claude" / "agents" / "applier.md")
    entries = fm["hooks"]["PreToolUse"]
    cmds = [h["command"] for e in entries for h in e["hooks"] if h["type"] == "command"]
    assert "python -m scripts.applier_guard" in cmds
    assert (ROOT / "scripts" / "applier_guard.py").exists()
