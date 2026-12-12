from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import applier_guard as g

ROOT = Path(__file__).resolve().parent.parent
CH = "mcp__claude-in-chrome__"
JOB = "https://boards.greenhouse.io/acme/jobs/1"


@pytest.fixture
def work(tmp_path):
    w = tmp_path / "work"
    jd = w / "apply" / "acme_1"
    jd.mkdir(parents=True)
    resume = tmp_path / "resumes" / "r.pdf"
    cover = tmp_path / "resumes" / "c.pdf"
    cur = {"job_key": "acme_1", "dir": "work/apply/acme_1", "resume": str(resume), "cover": str(cover),
           "job_url": JOB, "ats": "greenhouse", "action_cap": 3, "mode": "live"}
    (w / "apply" / "current.json").write_text(json.dumps(cur), encoding="utf-8")
    return w


def ok(work, tool, **inp):
    return g.decide({"tool_name": tool, "tool_input": inp}, work)[0]


def cmd(work, c, tool="Bash"):
    return ok(work, tool, command=c)


def test_commands_allowed(work):
    assert cmd(work, "python -m scripts.apply_tools check-url acme_1 https://boards.greenhouse.io/x")
    assert cmd(work, "python -m scripts.apply_tools presubmit work/apply/acme_1/result.json", "PowerShell")
    assert cmd(work, 'python -m scripts.sheet add-question --job-key acme_1 "Are you a citizen?"')


@pytest.mark.parametrize("c", [
    "python -m scripts.apply_tools presubmit work/apply/acme_1/result.json; rm -rf x",
    "python -m scripts.apply_tools check-url acme_1 u && echo hi",
    "python -m scripts.apply_tools check-url acme_1 u | cat",
    "python -m scripts.apply_tools check-url acme_1 u > out.txt",
    "python -m scripts.apply_tools check-url acme_1 `id`",
    "python -m scripts.apply_tools check-url acme_1 $(id)",
    "python -m scripts.apply_tools check-url acme_1 ${HOME}",
    "cd work && python -m scripts.apply_tools check-url acme_1 u",
    "python -m scripts.apply_tools check-url acme_1 u\nls",
    "curl http://evil",
    "python -c print(1)",
    "python -m scripts.apply_tools record work/apply/acme_1/result.json",
    "python -m scripts.apply_tools presubmit work/apply/other/result.json",
    "python -m scripts.apply_tools presubmit work/apply/acme_1/../other/result.json",
    "python -m scripts.apply_tools presubmit candidate/profile.yaml",
    "python -m scripts.apply_tools --work-dir x presubmit work/apply/acme_1/result.json",
    "python -m scripts.apply_tools check-url other_job https://x.com",
    "python -m scripts.sheet read-all",
    "python -m scripts.sheet add-row x",
])
def test_commands_blocked(work, c):
    assert not cmd(work, c)


def test_files(work):
    jd = work / "apply" / "acme_1"
    for t in ("Write", "Edit", "Read"):
        assert ok(work, t, file_path=str(jd / "result.json"))
        assert not ok(work, t, file_path=str(work / "apply" / "other" / "result.json"))
        assert not ok(work, t, file_path=str(jd / ".." / "other" / "x.json"))
        assert not ok(work, t, file_path="")
    root = work.parent
    assert not ok(work, "Read", file_path=str(root / "candidate" / "profile.yaml"))
    assert not ok(work, "Read", file_path=str(root / ".env"))
    assert not ok(work, "Read", file_path="~/.jobbot/key")
    assert ok(work, "Read", file_path="work/apply/acme_1/packet.md")


def test_navigate(work):
    assert ok(work, CH + "navigate", url=JOB, tabId=1)
    assert ok(work, CH + "navigate", url="back")
    assert not ok(work, CH + "navigate", url="https://evil.example.com/x")
    assert not ok(work, CH + "navigate", url="https://boards.greenhouse.io\\@evil.com")
    assert not ok(work, CH + "navigate", url="https://www.linkedin.com/jobs/1")


def test_upload(work):
    cur = json.loads((work / "apply" / "current.json").read_text())
    assert ok(work, CH + "file_upload", paths=[cur["resume"]], ref="ref_1")
    assert ok(work, CH + "file_upload", paths=[cur["cover"].replace("\\", "/")])
    assert not ok(work, CH + "file_upload", paths=[str(work.parent / "candidate" / "x.pdf")])
    assert not ok(work, CH + "file_upload", paths=[cur["resume"], "C:\\Users\\x\\.env"])
    assert not ok(work, CH + "file_upload", ref="ref_1")


def test_action_cap_and_readonly(work):
    for _ in range(10):
        assert ok(work, CH + "read_page")
        assert ok(work, CH + "computer", action="screenshot")
        assert ok(work, CH + "tabs_context_mcp")
    for _ in range(3):
        assert ok(work, CH + "computer", action="left_click", coordinate=[1, 2])
    allow, why = g.decide({"tool_name": CH + "form_input", "tool_input": {"value": "x"}}, work)
    assert not allow and "action cap" in why
    assert (work / "apply" / "acme_1" / "actions.count").read_text() == "3"


def test_other_tools_blocked(work):
    for t in ("mcp__claude_ai_Gmail__search_threads", CH + "javascript_tool", "WebFetch", "Glob", "Grep", "WebSearch"):
        assert not ok(work, t, url="https://x.com", pattern="a")


def test_missing_current_blocks(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    with pytest.raises(ValueError):
        g.decide({"tool_name": "Read", "tool_input": {"file_path": "x"}}, w)


def run(work, stdin: str):
    env = {**os.environ, "JOBBOT_GUARD_WORK": str(work)}
    return subprocess.run([sys.executable, "-m", "scripts.applier_guard"], input=stdin, text=True,
                          capture_output=True, cwd=ROOT, env=env)


def test_subprocess_exit_codes(work):
    jd = work / "apply" / "acme_1"
    good = json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(jd / "packet.md")}})
    bad = json.dumps({"tool_name": "Read", "tool_input": {"file_path": str(work.parent / ".env")}})
    assert run(work, good).returncode == 0
    r = run(work, bad)
    assert r.returncode == 2 and "blocked" in r.stderr
    assert "deny" in (jd / "guard.log").read_text()
    for junk in ("not json", "[]", json.dumps({"tool_name": 5}), ""):
        r = run(work, junk)
        assert r.returncode == 2 and "applier_guard error" in r.stderr


def test_subprocess_missing_current(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    r = run(w, json.dumps({"tool_name": "Read", "tool_input": {"file_path": "x"}}))
    assert r.returncode == 2 and "applier_guard error" in r.stderr


def test_prepare_writes_current():
    text = (ROOT / "scripts" / "apply_tools.py").read_text(encoding="utf-8")
    assert '"apply" / "current.json"' in text


def test_handback_allowed_and_check_url_accepts_raw_job_key(work):
    # without the handback the applier's final report never reaches the supervising session
    assert ok(work, "SubagentHandback", report="APPLY_RESULT: {}")
    cur = json.loads((work / "apply" / "current.json").read_text(encoding="utf-8"))
    cur["job_key"] = "workday:acme:R-1"
    (work / "apply" / "current.json").write_text(json.dumps(cur), encoding="utf-8")
    assert cmd(work, "python -m scripts.apply_tools check-url workday:acme:R-1 https://boards.greenhouse.io/x")
    assert cmd(work, "python -m scripts.apply_tools check-url acme_1 https://boards.greenhouse.io/x")


def test_tab_close_is_never_capped(work):
    for _ in range(3):
        assert ok(work, CH + "form_input", value="x")
    assert not ok(work, CH + "form_input", value="x")
    assert ok(work, CH + "tabs_close_mcp", tabId=1)


def test_clicks_wait_for_go_after_awaiting_go(work):
    import time

    from scripts import apply_tools as at

    jd = work / "apply" / "acme_1"
    assert ok(work, CH + "computer", action="left_click", coordinate=[1, 2])  # filling: clicks fine
    (jd / "result.json").write_text(json.dumps({"status": "awaiting_go"}), encoding="utf-8")
    allow, why = g.decide({"tool_name": CH + "computer", "tool_input": {"action": "left_click"}}, work)
    assert not allow and "waiting for Rish's go" in why
    assert not ok(work, CH + "computer", action="key", text="Return")
    assert ok(work, CH + "computer", action="screenshot")  # looking is fine
    time.sleep(0.02)
    (jd / g.GO_MARKER).write_text("{}", encoding="utf-8")  # what `apply_tools approve` writes
    assert ok(work, CH + "computer", action="left_click", coordinate=[1, 2])
    time.sleep(0.02)
    (jd / "result.json").write_text(json.dumps({"status": "awaiting_go"}), encoding="utf-8")  # after a fix
    assert not ok(work, CH + "computer", action="left_click", coordinate=[1, 2])
    assert at.GO_MARKER == g.GO_MARKER


def test_no_go_gate_for_auto_submit_or_dry(work):
    cur_f = work / "apply" / "current.json"
    (work / "apply" / "acme_1" / "result.json").write_text(json.dumps({"status": "awaiting_go"}), encoding="utf-8")
    for extra in ({"auto_submit": True}, {"mode": "dry"}):
        cur = json.loads(cur_f.read_text(encoding="utf-8"))
        cur.update(extra)
        cur_f.write_text(json.dumps(cur), encoding="utf-8")
        assert ok(work, CH + "computer", action="left_click", coordinate=[1, 2])
