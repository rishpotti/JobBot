import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import apply_tools as at
from scripts import submit_gate as sg
from scripts.guard_helpers import SUBMIT_FILE, guard_dir, stamp_awaiting

ROOT = Path(__file__).resolve().parent.parent
CH = "mcp__claude-in-chrome__"
KEY = "ashby:abc"


def setup_job(work: Path, mode: str = "live", **res) -> Path:
    d = at.apply_dir(work, KEY)
    d.mkdir(parents=True)
    (d / "packet.md").write_text(f"Mode: {mode}\n", encoding="utf-8")
    result = {"job_key": KEY, "company": "Tacit Labs", "title": "Research Engineer", "submit_tab_id": 77,
              "submit_ref": "ref_12", **res}
    (d / "result.json").write_text(json.dumps(result), encoding="utf-8")
    return d


def click(work, action="left_click", tab=77, ref="ref_12", agent=None, tool="computer", **extra):
    ev = {"tool_name": CH + tool, "tool_input": {"action": action, "tabId": tab, "ref": ref, **extra}}
    if agent:
        ev["agent_id"] = agent
    return sg.decide(ev, work)[0]


def test_armed_submit_asks_once(tmp_path):
    work = tmp_path / "work"
    d = setup_job(work)
    stamp_awaiting(work, d.name)
    out = at.cmd_arm_submit(work, KEY, probe=False)
    assert out == {"tool": CH + "computer", "input": {"action": "left_click", "tabId": 77, "ref": "ref_12"}}
    assert (guard_dir(work, d.name) / "go.ok").is_file()  # the go is recorded too
    assert click(work, ref="ref_13") == "deny"  # wrong ref does not consume it
    assert click(work, tab=78) == "deny"
    assert click(work, action="double_click") == "deny"
    assert click(work) == "ask"
    assert click(work) == "deny"  # used once


def test_without_arming_the_supervisor_cannot_use_the_browser(tmp_path):
    work = tmp_path / "work"
    setup_job(work)
    assert click(work) == "deny"
    assert click(work, tool="navigate") == "deny"
    assert click(work, tool="read_page") == "deny"


def test_subagent_calls_are_left_to_applier_guard(tmp_path):
    work = tmp_path / "work"
    assert click(work, agent="a123") is None
    assert sg.decide({"tool_name": "Read", "tool_input": {}}, work)[0] is None


def test_coordinates_or_text_deny_even_when_armed(tmp_path):
    work = tmp_path / "work"
    d = setup_job(work)
    stamp_awaiting(work, d.name)
    at.cmd_arm_submit(work, KEY, probe=False)
    assert click(work, coordinate=[10, 10]) == "deny"
    assert click(work) == "ask"


def test_stale_arming_denies(tmp_path):
    work = tmp_path / "work"
    d = setup_job(work)
    stamp_awaiting(work, d.name)
    at.cmd_arm_submit(work, KEY, probe=False)
    f = guard_dir(work, d.name) / SUBMIT_FILE
    a = json.loads(f.read_text(encoding="utf-8"))
    a["ts"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    f.write_text(json.dumps(a), encoding="utf-8")
    assert click(work) == "deny"


def test_probe_is_a_hover_in_dry_only(tmp_path):
    work = tmp_path / "work"
    d = setup_job(work, mode="dry")
    stamp_awaiting(work, d.name)
    with pytest.raises(at.ToolError):
        at.cmd_arm_submit(work, KEY, probe=False)
    out = at.cmd_arm_submit(work, KEY, probe=True)
    assert out["input"]["action"] == "hover"
    assert click(work) == "deny"
    ev = {"tool_name": CH + "computer", "tool_input": out["input"]}
    decision, reason = sg.decide(ev, work)
    assert decision == "ask" and "TEST" in reason


def test_probe_refused_live(tmp_path):
    work = tmp_path / "work"
    d = setup_job(work)
    stamp_awaiting(work, d.name)
    with pytest.raises(at.ToolError):
        at.cmd_arm_submit(work, KEY, probe=True)


@pytest.mark.parametrize("res", [{"submit_ref": "button"}, {"submit_tab_id": "77"}, {"submit_tab_id": True},
                                 {"submit_ref": "ref_1; x"}, {"submit_tab_id": None}])
def test_bad_submit_target_refused(tmp_path, res):
    work = tmp_path / "work"
    d = setup_job(work, **res)
    stamp_awaiting(work, d.name)
    with pytest.raises(at.ToolError):
        at.cmd_arm_submit(work, KEY, probe=False)


def test_needs_presubmit_first(tmp_path):
    work = tmp_path / "work"
    setup_job(work)
    with pytest.raises(at.ToolError):
        at.cmd_arm_submit(work, KEY, probe=False)


def test_hook_process_fails_closed_on_bad_input():
    r = subprocess.run([sys.executable, "-m", "scripts.submit_gate"], input="not json", capture_output=True,
                       text=True, cwd=ROOT)
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert r.returncode == 0 and out["permissionDecision"] == "deny"


def test_skill_registers_the_hook():
    text = (ROOT / ".claude" / "skills" / "apply-batch" / "SKILL.md").read_text(encoding="utf-8")
    head = text.split("---")[1]
    assert "python -m scripts.submit_gate" in head and 'matcher: "mcp__claude-in-chrome__.*"' in head
    assert "mcp__claude-in-chrome__computer" in head
    assert "approve KEY --submit" in text and "--probe" in text


def test_session_done_marker(tmp_path, monkeypatch):
    work = tmp_path / "work"
    assert "nothing to close" in at.cmd_session_done(work)
    monkeypatch.setenv("JOBBOT_APPLY_SESSION", "s9-1")
    at.cmd_session_done(work)
    assert (work / "apply" / "session-s9-1.done").is_file()


def test_launcher_closes_window_and_skill_marks_done():
    ps1 = (ROOT / "scripts" / "apply_session.ps1").read_text(encoding="utf-8")
    assert "apply_session_watch.ps1" in ps1 and "KeepOpen" in ps1 and "Read-Host" in ps1
    skill = (ROOT / ".claude" / "skills" / "apply-batch" / "SKILL.md").read_text(encoding="utf-8")
    assert "apply_tools session-done" in skill
    assert (ROOT / "scripts" / "apply_session_watch.ps1").is_file()


def test_arm_submit_has_no_in_app_approval_option():
    ns = at.build_parser().parse_args(["approve", KEY, "--submit"])
    assert not hasattr(ns, "approval")
    with pytest.raises(SystemExit):
        at.build_parser().parse_args(["approve", KEY, "--submit", "--approval", "3"])


def test_gate_stays_standard_library():
    code = ("import sys; import scripts.submit_gate; "
            "bad = [m for m in ('psycopg', 'jobbot.store.remote') if m in sys.modules]; "
            "sys.exit(1 if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
