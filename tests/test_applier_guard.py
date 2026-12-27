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
    if tool.endswith("computer"):
        inp.setdefault("tabId", 1)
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


def _cur(work, **extra):
    cf = work / "apply" / "current.json"
    cf.write_text(json.dumps({**json.loads(cf.read_text(encoding="utf-8")), **extra}), encoding="utf-8")


def test_action_cap_and_readonly(work):
    _cur(work, screenshot_budget=99)
    for _ in range(10):
        assert ok(work, CH + "read_page")
        assert ok(work, CH + "computer", action="screenshot")
        assert ok(work, CH + "tabs_context_mcp")
    for i in range(3):
        assert ok(work, CH + "computer", action="left_click", coordinate=[1, i])
    allow, why = g.decide({"tool_name": CH + "form_input", "tool_input": {"value": "x"}}, work)
    assert not allow and "action cap" in why
    assert (work / "apply" / ".guard" / "acme_1" / "actions.count").read_text() == "3"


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
    assert 'session_file(work, "current.json")' in text


def test_session_file_names(tmp_path, monkeypatch):
    from scripts.guard_helpers import session_file, session_path
    w = tmp_path / "work"
    assert session_file(w, "current.json") == w / "apply" / "current.json"
    monkeypatch.setenv("JOBBOT_APPLY_SESSION", "s1-42")
    assert session_file(w, "current.json") == w / "apply" / "current-s1-42.json"
    assert session_path(w / "apply" / "claim.json") == w / "apply" / "claim-s1-42.json"
    assert session_path(Path("work/apply/claim.json")) == Path("work/apply/claim-s1-42.json")
    assert session_path(w / "apply" / "acme_1" / "claim.json") == w / "apply" / "acme_1" / "claim.json"  # per-job
    assert session_path(w / "ratings.jsonl") == w / "ratings.jsonl"
    monkeypatch.setenv("JOBBOT_APPLY_SESSION", "../evil")  # not a plain token: shared names
    assert session_file(w, "current.json") == w / "apply" / "current.json"


def test_parallel_sessions_each_guard_their_own_job(work, monkeypatch):
    """Two sessions at once: session B's prepare must not repoint session A's guard (the Ncino/Tacit Labs bug)."""
    shared = json.loads((work / "apply" / "current.json").read_text(encoding="utf-8"))
    for sid, name, url in (("a", "acme_1", JOB), ("b", "beta_2", "https://careers.betacorp.com/2")):
        (work / "apply" / name).mkdir(exist_ok=True)
        cur = {**shared, "job_key": name, "dir": f"work/apply/{name}", "job_url": url, "ats": "x"}
        (work / "apply" / f"current-{sid}.json").write_text(json.dumps(cur), encoding="utf-8")
    (work / "apply" / "current.json").unlink()
    for sid, mine, other in (("a", "acme_1", "beta_2"), ("b", "beta_2", "acme_1")):
        monkeypatch.setenv("JOBBOT_APPLY_SESSION", sid)
        assert ok(work, "Write", file_path=str(work / "apply" / mine / "result.json"), content="{}")
        assert not ok(work, "Write", file_path=str(work / "apply" / other / "result.json"), content="{}")
    monkeypatch.setenv("JOBBOT_APPLY_SESSION", "a")
    assert ok(work, CH + "navigate", url=JOB)
    assert not ok(work, CH + "navigate", url="https://careers.betacorp.com/2")


def test_handback_allowed_and_check_url_accepts_raw_job_key(work):
    # without the handback the applier's final report never reaches the supervising session
    assert ok(work, "SubagentHandback", report="APPLY_RESULT: {}")
    cur = json.loads((work / "apply" / "current.json").read_text(encoding="utf-8"))
    cur["job_key"] = "workday:acme:R-1"
    (work / "apply" / "current.json").write_text(json.dumps(cur), encoding="utf-8")
    assert cmd(work, "python -m scripts.apply_tools check-url workday:acme:R-1 https://boards.greenhouse.io/x")
    assert cmd(work, "python -m scripts.apply_tools check-url acme_1 https://boards.greenhouse.io/x")


def test_tab_close_is_never_capped(work):
    for i in range(3):
        assert ok(work, CH + "form_input", value=str(i))
    assert not ok(work, CH + "form_input", value="x")
    assert ok(work, CH + "tabs_close_mcp", tabId=1)


def _stamp(work, name="acme_1"):
    from scripts import guard_helpers as gh

    return gh.stamp_awaiting(work, name)


def test_clicks_wait_for_go_after_awaiting_go(work):
    from scripts import apply_tools as at
    from scripts import guard_helpers as gh

    cf = work / "apply" / "current.json"
    cf.write_text(json.dumps({**json.loads(cf.read_text(encoding="utf-8")), "action_cap": 50}), encoding="utf-8")
    assert ok(work, CH + "computer", action="left_click", coordinate=[1, 2])  # filling: clicks fine
    _stamp(work)  # what `apply_tools presubmit` does when the applier reaches the end of the form
    allow, why = g.decide({"tool_name": CH + "computer", "tool_input": {"action": "left_click", "tabId": 1}}, work)
    assert not allow and "waiting for the user's go" in why
    assert not ok(work, CH + "computer", action="key", text="Return")
    assert not ok(work, CH + "computer", action="left_click_drag")
    assert not ok(work, CH + "computer", action="some_new_action")  # allow-list: unknown actions are gated
    assert not ok(work, CH + "computer")
    for harmless in ("screenshot", "zoom", "scroll", "scroll_to", "hover", "wait", "mouse_move"):
        assert ok(work, CH + "computer", action=harmless)
    assert gh.record_go(work, "acme_1", "go")  # what `apply_tools approve` does
    assert ok(work, CH + "computer", action="left_click", coordinate=[1, 2])
    _stamp(work)  # presubmit again after a fix
    assert not ok(work, CH + "computer", action="left_click", coordinate=[1, 2])
    assert at.GO_MARKER == gh.GO_MARKER


def test_gate_cannot_be_cleared_by_applier_writable_files(work):
    jd = work / "apply" / "acme_1"
    _stamp(work)
    # every file the applier may write (only result.json) leaves the gate shut ...
    assert ok(work, "Write", file_path=str(jd / "result.json"))
    (jd / "result.json").write_text(json.dumps({"status": "applied"}), encoding="utf-8")
    (jd / "go.ok").write_text("{}", encoding="utf-8")  # even if such a file appeared by other means
    (jd / "actions.count").write_text("0", encoding="utf-8")
    assert not ok(work, CH + "computer", action="left_click", coordinate=[1, 2])
    # ... and the guard state is out of reach
    gd = work / "apply" / ".guard" / "acme_1"
    for name in ("go.ok", "awaiting.json", "actions.count"):
        for t in ("Write", "Edit"):
            assert not ok(work, t, file_path=str(gd / name))
        assert not ok(work, "Read", file_path=str(gd / name))


def test_write_edit_limited_to_result_json(work):
    jd = work / "apply" / "acme_1"
    for t in ("Write", "Edit"):
        assert ok(work, t, file_path=str(jd / "result.json"))
        for name in ("go.ok", "actions.count", "packet.md", "claim.json", "presubmit.md", "checks.json", "guard.log"):
            assert not ok(work, t, file_path=str(jd / name))
        assert not ok(work, t, file_path=str(work / "apply" / "current.json"))
        assert not ok(work, t, file_path=str(jd / ".." / ".guard" / "acme_1" / "go.ok"))
        assert not ok(work, t, file_path=str(jd / "sub" / ".." / "packet.md"))


def test_dry_mode_blocks_clicks_after_the_stamp(work):
    cur_f = work / "apply" / "current.json"
    cur = json.loads(cur_f.read_text(encoding="utf-8"))
    cur["mode"] = "dry"
    cur_f.write_text(json.dumps(cur), encoding="utf-8")
    assert ok(work, CH + "computer", action="left_click", coordinate=[1, 2])  # filling
    _stamp(work)
    assert not ok(work, CH + "computer", action="left_click", coordinate=[1, 2])
    assert not ok(work, CH + "computer", action="key", text="Return")
    assert ok(work, CH + "tabs_close_mcp", tabId=1)


def test_unreadable_stamp_fails_closed(work):
    gd = work / "apply" / ".guard" / "acme_1"
    gd.mkdir(parents=True)
    (gd / "awaiting.json").write_text("garbage", encoding="utf-8")
    assert not ok(work, CH + "computer", action="left_click", coordinate=[1, 2])


def test_presubmit_stamps_and_approve_unlocks(tmp_path):
    from scripts import apply_tools as at
    from scripts import guard_helpers as gh

    w = tmp_path / "work"
    d = w / "apply" / at.safe_key("acme_1")
    d.mkdir(parents=True)
    res = {"job_key": "acme_1", "status": "awaiting_go", "company": "A", "title": "T", "url": "u", "ats": "x",
           "resume": "r.pdf", "cover_letter": "", "fields": [], "free_text": [], "questions_added": [],
           "confirmation": "", "reason": "", "actions": 1, "submitted_at": "", "auto_submitted": False}
    (d / "result.json").write_text(json.dumps(res), encoding="utf-8")
    (d / "packet.md").write_text("# Packet\nMode: live\n- Resume: r.pdf\n", encoding="utf-8")
    gd = gh.guard_dir(w, d.name)
    with pytest.raises(at.ToolError):
        at.cmd_approve(w, "acme_1", "go")  # nothing stamped yet
    at.cmd_presubmit(d / "result.json", w)
    assert gh.waiting_for_go(gd)
    at.cmd_approve(w, "acme_1", "go")
    assert not gh.waiting_for_go(gd)
    at.cmd_presubmit(d / "result.json", w)  # a second presubmit locks again
    assert gh.waiting_for_go(gd)
    # a result.json that names another job_key still stamps the folder it sits in
    (d / "result.json").write_text(json.dumps({**res, "job_key": "other"}), encoding="utf-8")
    gh.reset_guard(w, d.name)
    at.cmd_presubmit(d / "result.json", w)
    assert gh.waiting_for_go(gd)
    # dry sessions have no go
    (d / "packet.md").write_text("# Packet\nMode: dry\n", encoding="utf-8")
    with pytest.raises(at.ToolError):
        at.cmd_approve(w, "acme_1", "go")
    at.cmd_approve(w, "acme_1", "fix")
    assert not gh.waiting_for_go(gd)


def test_auto_submit_exempt_only_when_checks_pass(tmp_path):
    from scripts import apply_tools as at

    w = tmp_path / "work"
    (w / "apply" / "acme_1").mkdir(parents=True)
    cur = {"dir": "work/apply/acme_1", "auto_submit": True, "mode": "live"}
    (w / "apply" / "current.json").write_text(json.dumps(cur), encoding="utf-8")
    assert not at._needs_go(w, "acme_1", {"fields": []}, {"pass": True})
    assert at._needs_go(w, "acme_1", {"fields": []}, {"pass": False})
    assert at._needs_go(w, "acme_1", {"fields": [{"source": "generated"}]}, {"pass": True})
    assert at._needs_go(w, "other", {"fields": []}, {"pass": True})


@pytest.mark.parametrize("c", [
    "python -m scripts.sheet add-question --job-key acme_1 --question (Get-Content .env)",
    'python -m scripts.sheet add-question --job-key acme_1 --question "(Get-Content .env)"',
    "python -m scripts.sheet add-question --job-key acme_1 --question @(1)",
    "python -m scripts.sheet add-question --job-key acme_1 --question %USERPROFILE%",
    "python -m scripts.sheet add-question --job-key acme_1 --question {1}",
    "python -m scripts.sheet add-question --job-key acme_1 --question [x]",
    "python -m scripts.sheet add-question --job-key acme_1 --question ~/x",
    "python -m scripts.sheet add-question --job-key acme_1 --question a#b",
    "python -m scripts.apply_tools check-url acme_1 https://x.com/(1)",
    "python -m scripts.apply_tools check-url acme_1 https://x.com/%USERPROFILE%",
])
def test_argument_character_class(work, c):
    assert not cmd(work, c)
    assert not cmd(work, c, "PowerShell")


def test_argument_character_class_allows_normal_questions(work):
    assert cmd(work, "python -m scripts.sheet add-question --job-key acme_1 --question \"What's your salary? Yes/No!\"")
    assert cmd(work, "python -m scripts.apply_tools check-url acme_1 https://boards.greenhouse.io/a/b%20c#frag")
    assert cmd(work, "python -m scripts.apply_tools presubmit work\\apply\\acme_1\\result.json")


def test_safe_key_ending_in_cd_is_not_a_cd_command(tmp_path):
    w = tmp_path / "work"
    jd = w / "apply" / "wdhd_0e3035cd"
    jd.mkdir(parents=True)
    cur = {"job_key": "wdhd_0e3035cd", "dir": "work/apply/wdhd_0e3035cd", "resume": "r.pdf", "cover": "c.pdf",
           "job_url": JOB, "ats": "workday", "action_cap": 3, "mode": "live"}
    (w / "apply" / "current.json").write_text(json.dumps(cur), encoding="utf-8")
    assert cmd(w, 'python -m scripts.apply_tools check-url wdhd_0e3035cd "https://x.myworkdayjobs.com/j"', "PowerShell")
    assert not cmd(w, "python -m scripts.apply_tools check-url wdhd_0e3035cd x cd ..")
    assert not cmd(w, "python -m scripts.apply_tools check-url wdhd_0e3035cd CD\t..")


def test_guard_helpers_are_light_and_match_old_names():
    import subprocess as sp
    code = ("import sys, scripts.guard_helpers as h; "
            "bad=[m for m in ('jobbot.jobqueue','jobbot.config','gspread') if m in sys.modules]; "
            "print(bad); assert not bad")
    r = sp.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    from scripts import apply_tools as at
    from scripts import rating_tools as rt
    assert at.url_allowed is __import__("scripts.guard_helpers", fromlist=["x"]).url_allowed
    for k in ("a:b", "workday:acme:R_1", "", None, "x" * 80):
        assert rt.safe_key(k) == __import__("scripts.guard_helpers", fromlist=["x"]).safe_key(k)


# ── budgets (screenshots, identical calls, Backspace/Delete, missing tabId) ──

def test_screenshot_budget_default_and_per_ats(work):
    for _ in range(8):
        assert ok(work, CH + "computer", action="screenshot", scale=0.5)
    allow, why = g.decide({"tool_name": CH + "computer", "tool_input": {"action": "screenshot", "tabId": 1}}, work)
    assert not allow and "screenshot budget" in why and "find or read_page" in why
    assert not ok(work, CH + "computer", action="zoom")  # zoom shares the budget
    assert ok(work, CH + "read_page")  # the alternative the message names still works


def test_screenshot_budget_comes_from_current_json(work):
    _cur(work, screenshot_budget=15)
    for _ in range(15):
        assert ok(work, CH + "computer", action="screenshot")
    assert not ok(work, CH + "computer", action="screenshot")


def test_screenshot_budget_resets_with_each_job(work):
    from scripts import guard_helpers as gh

    for _ in range(8):
        assert ok(work, CH + "computer", action="screenshot")
    assert not ok(work, CH + "computer", action="screenshot")
    gh.reset_guard(work, "acme_1")  # what `prepare` does for the next job / attempt
    assert ok(work, CH + "computer", action="screenshot")


def test_third_identical_call_is_blocked_with_a_hint(work):
    _cur(work, action_cap=50)
    assert ok(work, CH + "form_input", ref="ref_1", value="x")
    assert ok(work, CH + "form_input", ref="ref_1", value="x")
    allow, why = g.decide({"tool_name": CH + "form_input", "tool_input": {"ref": "ref_1", "value": "x"}}, work)
    assert not allow and "same call" in why and "read_page" in why
    assert ok(work, CH + "form_input", ref="ref_1", value="y")  # a different call is fine
    assert ok(work, CH + "form_input", ref="ref_1", value="x")
    # a blocked call did not use up the action cap
    assert (work / "apply" / ".guard" / "acme_1" / "actions.count").read_text() == "4"


def test_repeated_scroll_and_reads_are_not_loops(work):
    _cur(work, action_cap=50)
    for _ in range(6):
        assert ok(work, CH + "computer", action="scroll", scroll_direction="down")
        assert ok(work, CH + "find", query="Submit")


def test_backspace_only_right_after_typing(work):
    _cur(work, action_cap=50)
    allow, why = g.decide({"tool_name": CH + "computer", "tool_input": {"action": "key", "text": "BackSpace",
                                                                        "tabId": 1}}, work)
    assert not allow and "ctrl+a" in why  # nothing typed before it
    assert ok(work, CH + "computer", action="type", text="abc")
    assert ok(work, CH + "find", query="x")  # reads in between do not matter
    assert ok(work, CH + "computer", action="key", text="BackSpace")
    assert not ok(work, CH + "computer", action="key", text="BackSpace")  # not twice in a row
    assert not ok(work, CH + "computer", action="key", text="Delete")
    assert ok(work, CH + "computer", action="key", text="Return")  # other keys unaffected
    assert ok(work, CH + "computer", action="type", text="q")
    assert ok(work, CH + "computer", action="key", text="ctrl+a")  # select all then type over
    assert not ok(work, CH + "computer", action="key", text="ctrl+BackSpace")


def test_computer_without_tabid_is_rejected_with_a_hint(work):
    allow, why = g.decide({"tool_name": CH + "computer", "tool_input": {"action": "screenshot"}}, work)
    assert not allow and "tabId" in why
    allow, why = g.decide({"tool_name": CH + "computer", "tool_input": {"action": "left_click"}}, work)
    assert not allow and "tabId" in why


def test_budgets_cannot_open_the_submit_gate(work):
    """Regression: awaiting_go still blocks every click and key, whatever the budgets say."""
    from scripts import guard_helpers as gh

    _cur(work, action_cap=50, screenshot_budget=50)
    _stamp(work)
    for inp in ({"action": "left_click", "ref": "ref_9"}, {"action": "key", "text": "Return"},
                {"action": "type", "text": "x"}, {"action": "double_click", "coordinate": [1, 1]}):
        allow, why = g.decide({"tool_name": CH + "computer", "tool_input": {**inp, "tabId": 1}}, work)
        assert not allow and "waiting for the user's go" in why
    assert ok(work, CH + "computer", action="screenshot")  # looking is still fine
    assert gh.record_go(work, "acme_1", "go")
    assert ok(work, CH + "computer", action="left_click", ref="ref_9")


def test_page_txt_is_the_only_extra_write(work):
    jd = work / "apply" / "acme_1"
    assert ok(work, "Write", file_path=str(jd / "page.txt"), content="textbox [ref_1]")
    assert not ok(work, "Write", file_path=str(jd / "page.txt"), content="x" * (g.PAGE_MAX_CHARS + 1))
    assert not ok(work, "Write", file_path=str(jd / "packet.md"), content="x")
    assert not ok(work, "Write", file_path=str(jd / "progress.json"), content="{}")
    assert cmd(work, "python -m scripts.apply_tools fill-plan acme_1")
    assert not cmd(work, "python -m scripts.apply_tools fill-plan other_job")
    assert not cmd(work, "python -m scripts.apply_tools session-start 1")
    assert not cmd(work, "python -m scripts.apply_tools preflight acme_1")
    assert not cmd(work, "python -m scripts.apply_tools derived-answers acme_1 --file derived.json")


@pytest.mark.parametrize("c", [
    "python -m scripts.approvals ask acme_1 --kind submit --title hi",
    "python -m scripts.approvals wait 3",
    "python -m  scripts.approvals show 3",
    "python -m scripts.\"approvals\" ask x --kind confirm --title t",
    "python -m scripts.apply_tools check acme_1 && python -m scripts.approvals ask x",
])
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_subagent_cannot_call_the_approvals_cli(work, c, tool):
    allow, reason = g.decide({"tool_name": tool, "agent_id": "a1", "tool_input": {"command": c}}, work)
    assert allow is False and "approvals" in reason
