"""The scheduled morning apply: only ATSs with a proven live success (Workday included), top ready rows only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from jobbot import jobqueue as q
from scripts import apply_tools as at
from tests.test_m6_apply import EXAMPLE, prepare, run

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(EXAMPLE))
    monkeypatch.delenv("JOBBOT_APPLY_AUTO", raising=False)
    monkeypatch.delenv("JOBBOT_APPLY_SUPERVISED", raising=False)


def result(tmp_path, key, ats, status, mode="live"):
    d = tmp_path / "work" / "apply" / at.safe_key(key)
    d.mkdir(parents=True, exist_ok=True)
    (d / "result.json").write_text(json.dumps({"job_key": key, "ats": ats, "status": status}), encoding="utf-8")
    (d / "packet.md").write_text(f"- Mode: {mode}\n", encoding="utf-8")


def review(tmp_path, key, ats, verdict="go", critical=(), mode="live"):
    log = tmp_path / "work" / "apply" / "reviews.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"job_key": key, "ats": ats, "mode": mode, "verdict": verdict,
                             "critical_errors": list(critical)}) + "\n")


def test_proven_ats_needs_one_live_success_and_no_critical_error(tmp_path):
    work = tmp_path / "work"
    assert at.proven_ats(work) == []
    result(tmp_path, "ashby:1", "ashby", "applied")
    result(tmp_path, "lever:1", "lever", "needs_human")          # tried, never went through
    result(tmp_path, "gh:1", "greenhouse", "applied", mode="dry")  # a rehearsal is not a success
    review(tmp_path, "sr:1", "smartrecruiters")                  # a reviewed live go counts too
    result(tmp_path, "wd:1", "workday", "applied")               # Workday counts (user, 2027-01-01)
    review(tmp_path, "icims:1", "icims")
    review(tmp_path, "icims:2", "icims", verdict="fix", critical=["wrong salary"])
    assert at.proven_ats(work) == ["ashby", "smartrecruiters", "workday"]
    assert at.proven_ats(work, min_success=2) == []


def test_proven_ats_cli_prints_a_comma_list(tmp_path, capsys):
    result(tmp_path, "ashby:1", "ashby", "applied")
    review(tmp_path, "lever:1", "lever")
    assert run(tmp_path, "proven-ats") == 0
    assert capsys.readouterr().out.strip() == "ashby,lever"


def test_scheduled_run_auto_submits_a_proven_ats_only(tmp_path, monkeypatch, capsys):
    result(tmp_path, "gh:9", "greenhouse", "applied")
    assert prepare(tmp_path, {})[0]["auto_submit"] is False            # not a scheduled run
    monkeypatch.setenv("JOBBOT_APPLY_AUTO", "proven")
    rep, text = prepare(tmp_path, {})
    assert rep["auto_submit"] is True and "auto_submit: true" in text
    assert "proven (scheduled run)" in capsys.readouterr().err
    rep, _ = prepare(tmp_path, {}, ats="lever", job_key="lever:2", url="https://jobs.lever.co/acme/2")
    assert rep["auto_submit"] is False                                 # no success on lever yet


def test_scheduled_run_auto_submits_a_proven_workday_but_not_a_supervised_session(tmp_path, monkeypatch):
    rep, _ = prepare(tmp_path, {"auto_submit_ats": ["workday"]}, ats="workday", job_key="wd:2",
                     url="https://acme.wd5.myworkdayjobs.com/x")
    assert rep["auto_submit"] is False                                 # outside the morning run: supervised
    monkeypatch.setenv("JOBBOT_APPLY_AUTO", "proven")
    rep, _ = prepare(tmp_path, {}, ats="workday", job_key="wd:2", url="https://acme.wd5.myworkdayjobs.com/x")
    assert rep["auto_submit"] is False                                 # no Workday success yet
    result(tmp_path, "wd:1", "workday", "applied")
    rep, _ = prepare(tmp_path, {}, ats="workday", job_key="wd:2", url="https://acme.wd5.myworkdayjobs.com/x")
    assert rep["auto_submit"] is True
    result(tmp_path, "gh:9", "greenhouse", "applied")
    monkeypatch.setenv("JOBBOT_APPLY_SUPERVISED", "1")
    assert prepare(tmp_path, {})[0]["auto_submit"] is False


def test_claim_takes_several_ats_and_picks_the_best_ready_row():
    rows = [
        {"job_key": "w", "status": "ready", "company": "W", "ats": "workday", "priority": "0.99"},
        {"job_key": "a", "status": "ready", "company": "A", "ats": "ashby", "priority": "0.6"},
        {"job_key": "g", "status": "ready", "company": "G", "ats": "greenhouse", "priority": "0.8"},
        {"job_key": "m", "status": "manual", "company": "M", "ats": "ashby", "priority": "0.95"},
    ]
    assert q.pick_claim(rows, "ashby,greenhouse,lever", {}, 2)["job_key"] == "g"
    assert q.pick_claim(rows[:2], "ashby,greenhouse", {}, 2)["job_key"] == "a"
    assert q.pick_claim(rows[:1], "ashby,greenhouse", {}, 2) is None
    assert q.pick_claim(rows, "workday", {}, 2)["job_key"] == "w"      # single ATS still works


def test_morning_script_and_task_wiring():
    morning = (ROOT / "scripts" / "morning_apply.ps1").read_text("utf-8")
    assert "scripts.pause check" in morning and "apply_tools proven-ats" in morning
    assert "'-Scheduled'" in morning and "[int]$N = 2" in morning
    session = (ROOT / "scripts" / "apply_session.ps1").read_text("utf-8")
    assert "$env:JOBBOT_APPLY_AUTO = 'proven'" in session
    assert "Remove-Item Env:JOBBOT_APPLY_AUTO" in session                # a manual session never inherits it
    tasks = (ROOT / "scripts" / "install_tasks.ps1").read_text("utf-8")
    assert "'JobBot Morning Apply'; Script = 'morning_apply.ps1'; Time = $ApplyAt" in tasks
    assert "[string]$ApplyAt = '11:00'" in tasks


# ── the window stays open while a job needs the user ────────────────────────────────────────────────────────────────

SID = "s20270102110000-4242"


def session_result(tmp_path, key, status, mtime, company="Acme", mode="live", **extra):
    import os

    d = tmp_path / "work" / "apply" / at.safe_key(key)
    d.mkdir(parents=True, exist_ok=True)
    (d / "result.json").write_text(json.dumps({"job_key": key, "status": status, **extra}), encoding="utf-8")
    (d / "claim.json").write_text(json.dumps({"job_key": key, "company": company, "title": "SWE"}), encoding="utf-8")
    (d / "packet.md").write_text(f"- Mode: {mode}\n", encoding="utf-8")
    os.utime(d / "result.json", (mtime, mtime))


def _ts(hhmmss: str) -> float:
    from datetime import datetime

    return datetime.strptime("20270102" + hhmmss, "%Y%m%d%H%M%S").timestamp()


def test_session_done_keeps_the_window_open_for_jobs_that_need_the_user(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOBBOT_APPLY_SESSION", SID)
    session_result(tmp_path, "gh:1", "applied", _ts("110500"))
    session_result(tmp_path, "gh:2", "needs_human", _ts("111000"), company="Globex",
                   reason="uncovered required question", questions_added=["Are you enrolled?"])
    session_result(tmp_path, "gh:0", "needs_human", _ts("090000"), company="Old")      # an earlier session
    session_result(tmp_path, "gh:3", "needs_human", _ts("111500"), company="Dry", mode="dry")
    assert run(tmp_path, "session-done") == 0
    out = capsys.readouterr().out
    assert out.startswith("KEPT OPEN: 1 job(s)") and "Globex" in out and "Are you enrolled?" in out
    assert "Old" not in out and "Dry" not in out
    assert not (tmp_path / "work" / "apply" / f"session-{SID}.done").exists()
    assert run(tmp_path, "session-done", "--force") == 0
    assert "session marked done" in capsys.readouterr().out
    assert (tmp_path / "work" / "apply" / f"session-{SID}.done").exists()


def test_session_done_closes_when_nothing_needs_the_user(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOBBOT_APPLY_SESSION", SID)
    session_result(tmp_path, "gh:1", "applied", _ts("110500"))
    assert run(tmp_path, "session-done") == 0
    assert "session marked done" in capsys.readouterr().out


def test_add_answer_saves_the_users_words_and_refuses_sensitive_fields(tmp_path, monkeypatch, capsys):
    from scripts import learn_tools as lt

    bank = tmp_path / "answer_bank.md"
    monkeypatch.setattr(lt, "bank_path", lambda: bank)
    assert lt.main(["add-answer", "--question", "Are you enrolled as an undergraduate?", "--answer", "No"]) == 0
    assert "## Are you enrolled as an undergraduate?" in bank.read_text("utf-8") and "No" in bank.read_text("utf-8")
    assert lt.main(["add-answer", "--question", "Social Security Number", "--answer", "123"]) == 2
    assert "123" not in bank.read_text("utf-8")
    assert lt.main(["add-answer", "--question", "Q", "--answer", "A", "--dry-run"]) == 0
    assert "## Q" not in bank.read_text("utf-8")


def test_session_allows_add_answer_and_the_skill_waits_when_kept_open():
    session = (ROOT / "scripts" / "apply_session.ps1").read_text("utf-8")
    assert "'Bash(python -m scripts.learn_tools add-answer*)'" in session
    skill = (ROOT / ".claude" / "skills" / "apply-batch" / "SKILL.md").read_text("utf-8")
    assert "KEPT OPEN" in skill and "session-done --force" in skill and "learn_tools add-answer" in skill
