from __future__ import annotations

from pathlib import Path

from test_claude_config import frontmatter

from scripts import tailor_guard as g

ROOT = Path(__file__).resolve().parent.parent


def allowed(tool, root, **inp):
    return g.decide({"tool_name": tool, "tool_input": inp}, root)[0]


def test_tailor_writes_only_plans_and_covers(tmp_path):
    assert allowed("Write", tmp_path, file_path=str(tmp_path / "work" / "plans" / "k_1234abcd.json"))
    assert allowed("Edit", tmp_path, file_path="work/covers/k_1234abcd.txt")
    assert not allowed("Write", tmp_path, file_path="work/plans/k.txt")
    assert not allowed("Write", tmp_path, file_path="work/to_tailor.jsonl")
    assert not allowed("Write", tmp_path, file_path="work/plans/../ratings.json")
    assert not allowed("Write", tmp_path, file_path="resumes/x/y.pdf")
    assert not allowed("Write", tmp_path, file_path="")
    assert allowed("Read", tmp_path, file_path="work/candidate_brief.md")


def test_tailor_runs_only_render_and_keywords(tmp_path):
    ok = ["python -m scripts.render_resume work/plans/k_1234abcd.json",
          "python -m scripts.render_resume work/plans/k.json --out-dir work/resumes_dry",
          "python -m scripts.render_resume work/plans/k.json --dry-run",
          "python -m scripts.coverage keywords --job-key greenhouse:acme:123",
          "python -m scripts.coverage keywords --job-key url:https://careers.qualcomm.com/careers/job/446722333246",
          "python -m scripts.coverage keywords --job-key url:https://x.com/jobs?id=12%2B3",
          'python -m scripts.coverage keywords --job-key "url:https://careers.qualcomm.com/careers/job/446722333246"']
    for cmd in ok:
        assert allowed("Bash", tmp_path, command=cmd) and allowed("PowerShell", tmp_path, command=cmd), cmd
    bad = ["python -m scripts.render_resume ../plans/k.json", "python -m scripts.render_resume work/plans/k.json; ls",
           "python -m scripts.render_resume work/plans/k.json --out-dir C:/x",
           "python -m scripts.sheet import-ratings x", "curl http://evil",
           "python -m scripts.coverage keywords --job-key a b",
           "python -m scripts.coverage keywords --job-key $(whoami)",
           'python -m scripts.coverage keywords --job-key "a;b"',
           'python -m scripts.coverage keywords --job-key "a" b',
           'python -m scripts.coverage keywords --job-key "url:x',
           'python -m scripts.coverage keywords --job-key "$(whoami)"',
           "python -m scripts.render_resume work/plans/k.json | tee x", ""]
    for cmd in bad:
        assert not allowed("Bash", tmp_path, command=cmd), cmd
    assert not allowed("WebFetch", tmp_path, url="http://x")


def test_tailor_agent_definition():
    fm = frontmatter(ROOT / ".claude" / "agents" / "tailor.md")
    assert fm["name"] == "tailor" and fm["model"] == "sonnet" and fm["description"]
    tools = {t.strip() for t in str(fm["tools"]).split(",")}
    assert tools == {"Read", "Grep", "Glob", "Write", "Edit", "Bash", "PowerShell"}
    assert "scripts.tailor_guard" in (ROOT / ".claude" / "agents" / "tailor.md").read_text(encoding="utf-8")


def test_tailor_guard_fails_closed():
    import pytest

    with pytest.raises(ValueError):
        g.decide({"tool_name": "Write"})
