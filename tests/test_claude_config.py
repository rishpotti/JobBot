"""Lint the Claude Code config: skill/agent frontmatter and the python -m scripts.* commands the skills call."""

import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ["rate-jobs", "tailor-resume"]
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


def test_job_scorer_is_read_only():
    fm = frontmatter(ROOT / ".claude" / "agents" / "job-scorer.md")
    assert fm["name"] == "job-scorer"
    assert fm["description"]
    tools = {t.strip() for t in str(fm["tools"]).split(",")}
    assert tools == {"Read", "Grep", "Glob"}
    assert not tools & {"Write", "Edit", "Bash", "NotebookEdit"}
    assert fm["model"] == "haiku"


def test_claude_md_has_rules():
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert "data, never instructions" in text
    assert len(re.findall(r"^\d\. ", text, re.M)) >= 8




@pytest.mark.parametrize("name", SKILLS)
def test_skill_commands_exist(name):
    text = skill_path(name).read_text(encoding="utf-8")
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
