"""Apply-audit fixes: preflight, progress/playbook, budgets config, fill-plan, session-start, submit-blocked."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jobbot import jobqueue as q
from scripts import apply_forms as af
from scripts import apply_preflight as pf
from scripts import apply_start as st
from scripts import apply_tools as at
from scripts import guard_helpers as gh

EXAMPLE = Path(__file__).resolve().parent.parent / "candidate.example"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _candidate(monkeypatch):
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(EXAMPLE))
    monkeypatch.delenv("JOBBOT_APPLY_SESSION", raising=False)


def make_pdf(path: Path, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4 fake")
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


def claim(tmp_path: Path, **kw) -> dict:
    return {"job_key": "gh:123", "url": "https://boards.greenhouse.io/acme/jobs/123", "ats": "greenhouse",
            "apply_channel": "ats", "resume_file": "resumes/a.pdf", "cover_letter_file": "", "fit_notes": "good fit",
            "company": "Acme", "title": "ML Engineer", "region": "us", **kw}


def claim_file(tmp_path: Path, **kw) -> Path:
    p = tmp_path / "claim.json"
    p.write_text(json.dumps(claim(tmp_path, **kw)), encoding="utf-8")
    return p


def profile():
    from jobbot import candidate

    p = candidate.load_profile()
    p["name"] = "Jo Real"
    return p


def prep(tmp_path, cf, targets=None, dry=False, prof=None, roles=None):
    p = prof or profile()
    return at.cmd_prepare(cf, tmp_path / "work", tmp_path, dry, False,
                          loaders=(lambda: p, lambda: "## Q\nA", lambda: targets or {}))


# ── fix 3 config: screenshot budget ──────────────────────────────────────────

def test_screenshot_budget_defaults_and_overrides():
    assert at.screenshot_budget({}, "greenhouse") == 8
    assert at.screenshot_budget({}, "Workday") == 15
    assert at.screenshot_budget({"screenshot_budget": {"workday": 20, "ashby": 4}}, "workday") == 20
    assert at.screenshot_budget({"screenshot_budget": {"workday": 20, "ashby": 4}}, "ashby") == 4
    assert at.screenshot_budget({"screenshot_budget": {"default": 6}}, "lever") == 6
    assert at.screenshot_budget({"screenshot_budget": {"default": -1}}, "lever") == 8
    assert at.screenshot_budget({"screenshot_budget": "many"}, "lever") == 8


def test_prepare_writes_budget_and_packet_line(tmp_path):
    make_pdf(tmp_path / "resumes" / "a.pdf")
    prep(tmp_path, claim_file(tmp_path), {"screenshot_budget": {"default": 5}})
    cur = json.loads((tmp_path / "work" / "apply" / "current.json").read_text(encoding="utf-8"))
    assert cur["screenshot_budget"] == 5
    text = (tmp_path / "work" / "apply" / at.safe_key("gh:123") / "packet.md").read_text(encoding="utf-8")
    assert "Screenshot budget: 5" in text


def test_budgets_are_per_job_not_per_session(tmp_path):
    """prepare resets the guard folder of the job it prepares, so each job (and each attempt) starts at zero and a long
    Workday form is limited only by its own budget."""
    make_pdf(tmp_path / "resumes" / "a.pdf")
    work = tmp_path / "work"
    prep(tmp_path, claim_file(tmp_path))
    gdir = gh.guard_dir(work, at.safe_key("gh:123"))
    gh.save_calls(gdir, {"shots": 8, "recent": ["x"], "last_kind": "type"})
    other = gh.guard_dir(work, "other_job")
    gh.save_calls(other, {"shots": 3})
    prep(tmp_path, claim_file(tmp_path))  # next attempt of the same job
    assert not (gdir / gh.CALLS_FILE).exists()
    assert json.loads((other / gh.CALLS_FILE).read_text(encoding="utf-8"))["shots"] == 3  # another job untouched


# ── fix 6 / 10: skills agree, packet completeness ────────────────────────────

def test_skills_packet_and_applier_agree():
    assert at.FORM_SKILLS_MAX == 5
    text = at.build_packet(claim(None), {**profile(), "form_skills": ["Python", "SQL", "A", "B", "C", "D", "E"]}, "",
                           Path("r.pdf"), None, False, False)
    assert "skip the Skills field unless it is REQUIRED" in text and "at most these 5" in text
    assert text.count("Python, SQL, A, B, C") == 1 and "D" not in text.split("## Skills")[1].split("\n\n")[1]
    applier = (ROOT / ".claude" / "agents" / "applier.md").read_text(encoding="utf-8")
    assert "skip unless the Skills box is required, then at most the packet's 5" in applier.replace("\n  ", " ")


def test_applier_instructions_cover_the_report_fixes():
    a = (ROOT / ".claude" / "agents" / "applier.md").read_text(encoding="utf-8")
    flat = " ".join(a.split())
    assert "never `cd`" in flat and "no parentheses" in flat
    assert "as the LAST fill step" in flat and "Autocomplete text fields" in flat and "does NOT register" in flat
    assert "fill-plan" in flat and "page.txt" in flat and '"progress"' in flat
    assert len(a.splitlines()) < 180  # phone-mode screenshot step added


def test_completeness_warnings_for_workday_only():
    bare = {"name": "x", "phone": "", "address": {}, "education": [], "languages": [], "standing_approvals": []}
    w = at.completeness_warnings(bare, [], "workday")
    joined = " ".join(w)
    for needle in ("address", "phone", "work experience", "education", "languages", "terms"):
        assert needle in joined
    assert at.completeness_warnings(bare, [], "greenhouse") == []
    full = {**bare, "phone": "1", "address": {"street": "a", "city": "b", "state": "c", "zip": "d"},
            "education": [{"school": "s"}], "languages": [{"language": "English"}], "form_skills": ["Python"],
            "standing_approvals": ["Tick the application's own terms checkbox"]}
    assert at.completeness_warnings(full, [{"title": "t"}], "workday") == []


def test_prepare_reports_warnings_and_inlines_playbook_only_for_workday(tmp_path, capsys):
    make_pdf(tmp_path / "resumes" / "a.pdf")
    pb = tmp_path / "docs" / "playbooks"
    pb.mkdir(parents=True)
    (pb / "workday.md").write_text("PLAYBOOK-LINE: pages in order", encoding="utf-8")
    p = {**profile(), "address": {}, "languages": []}
    cf = claim_file(tmp_path, job_key="wd:1", ats="workday", url="https://acme.wd5.myworkdayjobs.com/en-US/x/job/R1")
    rep = prep(tmp_path, cf, prof=p)
    assert any("address" in w for w in rep["warnings"]) and "warning:" in capsys.readouterr().err
    packet = (tmp_path / "work" / "apply" / at.safe_key("wd:1") / "packet.md").read_text(encoding="utf-8")
    assert "## Playbook" in packet and "PLAYBOOK-LINE" in packet
    # the playbook sits before the approved answers, so parse_packet still reads the answers section correctly
    assert packet.index("## Playbook") < packet.index("## Approved answers")
    rep2 = prep(tmp_path, claim_file(tmp_path))
    assert rep2["warnings"] == []
    gh_packet = (tmp_path / "work" / "apply" / at.safe_key("gh:123") / "packet.md").read_text(encoding="utf-8")
    assert "## Playbook" not in gh_packet


def test_shipped_workday_playbook_exists_and_is_short():
    text = at.load_playbook("workday")
    assert "My Information" in text and "Skills" in text and len(text.splitlines()) < 30
    assert at.load_playbook("greenhouse") == ""
    assert at.load_playbook("../../etc/passwd") == ""


# ── fix 2: progress carried only for the same job ────────────────────────────

def _saved_result(tmp_path, key="gh:123", pages=("My Information", "My Experience"), status="needs_human",
                  age_h=1.0, **extra):
    d = tmp_path / "work" / "apply" / at.safe_key(key)
    d.mkdir(parents=True, exist_ok=True)
    f = d / "result.json"
    f.write_text(json.dumps({"job_key": key, "status": status, "reason": "action cap", "progress": list(pages),
                             **extra}), encoding="utf-8")
    t = (datetime.now(UTC) - timedelta(hours=age_h)).timestamp()
    os.utime(f, (t, t))
    return d


def test_progress_resumes_the_same_job(tmp_path):
    make_pdf(tmp_path / "resumes" / "a.pdf", mtime=datetime.now(UTC).timestamp() - 7200)
    d = _saved_result(tmp_path)
    rep = prep(tmp_path, claim_file(tmp_path))
    assert rep["progress"] == ["My Information", "My Experience"]
    packet = (d / "packet.md").read_text(encoding="utf-8")
    assert "## Previous attempt (resume here)" in packet and "My Information, My Experience" in packet
    assert packet.index("Previous attempt") < packet.index("## Approved answers")
    assert not (d / "result.json").exists()  # a new attempt starts clean
    assert json.loads((d / at.PROGRESS_FILE).read_text(encoding="utf-8"))["job_key"] == "gh:123"
    # a restart that crashed before writing result.json keeps the carried pages
    assert prep(tmp_path, claim_file(tmp_path))["progress"] == ["My Information", "My Experience"]
    # and the next attempt's own result extends them
    _saved_result(tmp_path, pages=("My Information", "My Experience", "Application Questions"))
    assert prep(tmp_path, claim_file(tmp_path))["progress"] == ["My Information", "My Experience",
                                                                "Application Questions"]


def test_progress_never_crosses_jobs(tmp_path):
    make_pdf(tmp_path / "resumes" / "a.pdf", mtime=datetime.now(UTC).timestamp() - 7200)
    d = _saved_result(tmp_path, key="gh:OTHER")  # result.json inside this job's folder names another job
    assert prep(tmp_path, claim_file(tmp_path))["progress"] == []
    assert not (d / at.PROGRESS_FILE).exists()
    # a different job's folder is never read at all
    _saved_result(tmp_path, key="gh:999")
    assert prep(tmp_path, claim_file(tmp_path))["progress"] == []


def test_stale_progress_is_ignored(tmp_path):
    make_pdf(tmp_path / "resumes" / "a.pdf", mtime=datetime.now(UTC).timestamp() - 400000)
    _saved_result(tmp_path, age_h=60)  # older than 2 days
    assert prep(tmp_path, claim_file(tmp_path))["progress"] == []


def test_progress_ignored_after_resume_retailor(tmp_path):
    pdf = make_pdf(tmp_path / "resumes" / "a.pdf", mtime=datetime.now(UTC).timestamp() - 5 * 3600)
    _saved_result(tmp_path, age_h=3)
    assert prep(tmp_path, claim_file(tmp_path))["progress"] == ["My Information", "My Experience"]
    new = datetime.now(UTC).timestamp() - 60  # the resume was rewritten after those pages were saved
    os.utime(pdf, (new, new))
    assert prep(tmp_path, claim_file(tmp_path))["progress"] == []
    assert not (tmp_path / "work" / "apply" / at.safe_key("gh:123") / at.PROGRESS_FILE).exists()


def test_applied_job_has_no_progress(tmp_path):
    make_pdf(tmp_path / "resumes" / "a.pdf", mtime=datetime.now(UTC).timestamp() - 7200)
    _saved_result(tmp_path, status="applied", confirmation="Thanks")
    assert prep(tmp_path, claim_file(tmp_path))["progress"] == []


def test_result_progress_validation_and_record_clears_it(tmp_path):
    res = at.validate_result({"job_key": "k", "status": "dry_done", "progress": ["A", " B "]})
    assert res["progress"] == ["A", "B"]
    with pytest.raises(at.ToolError):
        at.validate_result({"job_key": "k", "status": "dry_done", "progress": "A"})
    work = tmp_path / "work"
    d = work / "apply" / at.safe_key("k")
    d.mkdir(parents=True)
    (d / at.PROGRESS_FILE).write_text("{}", encoding="utf-8")
    (d / at.BLOCKED_FILE).write_text("{}", encoding="utf-8")
    rf = d / "result.json"
    rf.write_text(json.dumps({"job_key": "k", "status": "applied", "confirmation": "ok"}), encoding="utf-8")
    at.cmd_record(rf, work, tmp_path / "applications", False, False, tmp_path)
    assert not (d / at.PROGRESS_FILE).exists() and not (d / at.BLOCKED_FILE).exists()


# ── fix 4: fill-plan ─────────────────────────────────────────────────────────

PAGE = """\
- textbox "First Name *" [ref_3]
- textbox "Last Name *" [ref_4]
- textbox "Email *" [ref_5]
- textbox "Phone" [ref_6]
- textbox "Current location" [ref_7]
- textbox "LinkedIn URL" [ref_8]
- textbox "Current company" [ref_9]
- textbox "Why do you want this job? <script>alert(1)</script>" [ref_10]
- combobox "Phone device type" [ref_11]
- checkbox "I agree to the terms" [ref_12]
- button "Submit application" [ref_13]
- file "Resume/CV *" [ref_14]
"""


def test_parse_page_and_standard_values():
    fields = af.parse_page(PAGE)
    assert [f["ref"] for f in fields][:3] == ["ref_3", "ref_4", "ref_5"]
    assert fields[0]["label"] == "First Name *" and fields[0]["role"] == "textbox"
    facts = {"first name": "Jo", "last name": "Real", "email": "j@x.com", "phone": "555", "location": "Austin, TX"}
    assert af.standard_value("First Name *", facts) == "Jo"
    assert af.standard_value("Current company", facts) is None
    assert af.standard_value("Name of your employer", facts) is None
    assert af.standard_value("Phone device type", facts) is None  # not in these facts


def test_fill_plan_maps_only_packet_values(tmp_path):
    make_pdf(tmp_path / "resumes" / "a.pdf")
    prep(tmp_path, claim_file(tmp_path))
    d = tmp_path / "work" / "apply" / at.safe_key("gh:123")
    (d / "page.txt").write_text(PAGE, encoding="utf-8")
    text = at.cmd_fill_plan(at.safe_key("gh:123"), tmp_path / "work")
    packet = (d / "packet.md").read_text(encoding="utf-8")
    facts = af.parse_facts(packet)
    assert f"form_input ref_3 = {facts['first name']}" in text
    assert f"form_input ref_5 = {facts['email']}" in text
    assert "LEFT FOR YOU" in text and "Current company" in text and "Why do you want this job" in text
    assert "<script>" not in text  # page text is echoed sanitized, never as an instruction
    assert "ref_12" not in text and "ref_13" not in text  # checkboxes and buttons are never filled by the plan
    up = [ln for ln in text.splitlines() if ln.startswith("file_upload")]
    assert len(up) == 1 and "ref_14" in up[0] and "(LAST)" in up[0]
    assert text.index("file_upload") > text.index("form_input")
    # every value on a form_input line is a packet fact
    for ln in text.splitlines():
        if ln.startswith("form_input"):
            val = ln.split(" = ", 1)[1].split("   #")[0]
            assert val in packet


def test_fill_plan_needs_page_txt_and_cli(tmp_path, capsys):
    make_pdf(tmp_path / "resumes" / "a.pdf")
    prep(tmp_path, claim_file(tmp_path))
    with pytest.raises(at.ToolError):
        at.cmd_fill_plan(at.safe_key("gh:123"), tmp_path / "work")
    (tmp_path / "work" / "apply" / at.safe_key("gh:123") / "page.txt").write_text(PAGE, encoding="utf-8")
    assert at.main(["--work-dir", str(tmp_path / "work"), "fill-plan", at.safe_key("gh:123")]) == 0
    assert "FILL-PLAN" in capsys.readouterr().out


# ── fix 1: preflight ─────────────────────────────────────────────────────────

def packet() -> str:
    """Built inside each test, after the autouse fixture points the candidate dir at candidate.example/."""
    return at.build_packet(claim(None), profile(), "## Why are you interested in this company?\nBecause.\n\n"
                           "## Do you have a security clearance?\nNo.\n", Path("r.pdf"), None, False, False)


def gh_form():
    return json.dumps({"questions": [
        {"label": "First Name", "required": True, "fields": [{"name": "first_name", "type": "input_text"}]},
        {"label": "Resume/CV", "required": True, "fields": [{"name": "resume", "type": "input_file"}]},
        {"label": "Are you legally authorized to work in the US?", "required": True,
         "fields": [{"name": "question_1", "type": "multi_value_single_select", "values": [{"label": "Yes"}]}]},
        {"label": "Why are you interested in this company?", "required": True,
         "fields": [{"name": "question_2", "type": "textarea"}]},
        {"label": "Do you have any security clearance", "required": True,
         "fields": [{"name": "question_3", "type": "input_text"}]},
        {"label": "How many years of Kubernetes experience do you have?", "required": True,
         "fields": [{"name": "question_4", "type": "input_text"}]},
        {"label": "Current company", "required": False, "fields": [{"name": "question_5", "type": "input_text"}]},
        {"label": "Tell us about a project", "required": True,
         "fields": [{"name": "question_6", "type": "multi_value_multi_select",
                     "values": [{"label": "A"}, {"label": "B"}]}]},
    ]})


def fetcher(status=200, text="", calls=None):
    def f(url, body=None):
        if calls is not None:
            calls.append((url, body))
        return status, text
    return f


def test_preflight_greenhouse_finds_only_real_gaps():
    calls: list = []
    rep = pf.run_preflight(claim(None), packet(), "", fetcher(200, gh_form(), calls))
    assert rep["status"] == "gaps" and rep["required"] == 7
    labels = [g["label"] for g in rep["gaps"]]
    assert labels == ["How many years of Kubernetes experience do you have?", "Tell us about a project"]
    assert rep["gaps"][1]["type"] == "select" and rep["gaps"][1]["options"] == ["A", "B"]
    # only the public boards API of the job's own board is fetched
    assert calls == [("https://boards-api.greenhouse.io/v1/boards/acme/jobs/123?questions=true", None)]


def test_preflight_all_covered_is_ok():
    form = json.dumps({"questions": [{"label": "Email", "required": True, "fields": [{"type": "input_text"}]}]})
    assert pf.run_preflight(claim(None), packet(), "", fetcher(200, form))["status"] == "ok"


@pytest.mark.parametrize("fetch", [
    fetcher(404, "nope"), fetcher(500, ""), fetcher(200, "not json"), fetcher(200, "[]"),
    fetcher(200, json.dumps({"questions": "x"})), fetcher(200, json.dumps({"other": 1})),
])
def test_preflight_falls_back_on_unknown_shapes_and_errors(fetch):
    rep = pf.run_preflight(claim(None), packet(), "", fetch)
    assert rep["status"] in ("skipped", "failed") and rep["gaps"] == []


def test_preflight_network_errors_never_raise():
    def boom(url, body=None):
        raise ConnectionError("down")

    rep = pf.run_preflight(claim(None), packet(), "", boom)
    assert rep["status"] == "failed" and "ConnectionError" in rep["note"]


def test_preflight_unsupported_ats_and_urls_skip_without_fetching():
    calls: list = []
    for ats, url in (("workday", "https://a.wd5.myworkdayjobs.com/x/job/R1"),
                     ("greenhouse", "https://careers.acme.com/jobs?gh_jid=5"),
                     ("greenhouse", "https://evil.example.com/acme/jobs/1"),
                     ("lever", "https://jobs.lever.co/solo")):
        rep = pf.run_preflight(claim(None, ats=ats, url=url), packet(), "", fetcher(200, gh_form(), calls))
        assert rep["status"] == "skipped"
    assert calls == []


LEVER_HTML = """<ul>
<li class="application-question"><label><div class="application-label">Full name<span class="required">✱</span></div>
<div class="application-field"><input type="text" name="name" required></div></label></li>
<li class="application-question"><label><div class="application-label">Resume/CV<span class="required">✱</span></div>
<input type="file" name="resume" required></label></li>
<li class="application-question custom-question"><label><div class="application-label">Describe your Spark experience
<span class="required">✱</span></div><textarea name="cards[a][field0]" required></textarea></label></li>
<li class="application-question"><label><div class="application-label">Current company</div>
<input type="text"></label></li>
</ul>"""


def test_preflight_lever_apply_page():
    calls: list = []
    c = claim(None, ats="lever", url="https://jobs.lever.co/acme/1111-2222")
    rep = pf.run_preflight(c, packet(), "", fetcher(200, LEVER_HTML, calls))
    assert [g["label"] for g in rep["gaps"]] == ["Describe your Spark experience"]
    assert calls[0][0] == "https://jobs.lever.co/acme/1111-2222/apply"


def test_preflight_ashby_form():
    def form(entries):
        return json.dumps({"data": {"jobPosting": {"applicationForm": {"sections": [{"fieldEntries": entries}]}}}})

    entries = [
        {"id": "1", "isRequired": True, "field": {"type": "String", "title": "Email"}},
        {"id": "2", "isRequired": True, "field": {"type": "LongText", "title": "Why us and why now?"}},
        {"id": "3", "isRequired": False, "field": {"type": "String", "title": "Nickname"}},
        {"id": "4", "isRequired": True, "field": {"type": "ValueSelect", "title": "Preferred team",
                                                  "selectableValues": [{"label": "Data"}]}},
    ]
    calls: list = []
    c = claim(None, ats="ashby", url="https://jobs.ashbyhq.com/acme/abc-def")
    rep = pf.run_preflight(c, packet(), "", fetcher(200, form(entries), calls))
    assert [g["label"] for g in rep["gaps"]] == ["Why us and why now?", "Preferred team"]
    assert calls[0][1]["variables"] == {"organizationHostedJobsPageName": "acme", "jobPostingId": "abc-def"}
    assert pf.run_preflight(c, packet(), "", fetcher(200, json.dumps({"errors": [{"message": "x"}]})))["status"] == \
        "skipped"


def test_bank_matching_is_strict_enough():
    heads = ["Are you legally authorized to work in the United States?", "Why are you interested in this company?"]
    assert pf.covered_by_bank("Why are you interested in our company?", heads)
    assert not pf.covered_by_bank("Why do you want to work in finance?", heads)
    assert not pf.covered_by_bank("", heads)


def test_cmd_preflight_cli_report_only(tmp_path, capsys):
    make_pdf(tmp_path / "resumes" / "a.pdf")
    prep(tmp_path, claim_file(tmp_path))
    rep = at.cmd_preflight(at.safe_key("gh:123"), tmp_path / "work", False, False, fetcher(200, gh_form()))
    assert rep["status"] == "gaps" and "questions_added" not in rep


# ── fix 5: session-start ─────────────────────────────────────────────────────

class World:
    """Records the Sheet calls session-start makes; no network."""

    def __init__(self, monkeypatch, rows, **kw):
        self.rows = {r["job_key"]: r for r in rows}
        self.calls: list = []
        self.dead: set = set()
        self.stale: set = set()
        self.questions: list = []
        self.order = [r["job_key"] for r in rows]
        mp = monkeypatch

        def claim_(sh, ats, dry, targets=None, job_key=None, exclude=None, skip_without_account=False, work=None,
                   **k):
            self.calls.append(("claim", job_key, list(exclude or []), dry))
            keys = [job_key] if job_key else [x for x in self.order if x not in (exclude or [])]
            return self.rows[keys[0]] if keys and keys[0] in self.rows else None

        mp.setattr(q, "claim", claim_)
        mp.setattr(q, "check_alive", lambda sh, k, dry, fetch=None: (
            self.calls.append(("alive", k)) or {"alive": k not in self.dead}))
        mp.setattr(q, "resume_is_stale", lambda row, mt, root=None: row["job_key"] in self.stale)
        mp.setattr(q, "resume_sources_mtime", lambda *a, **k: 1.0)
        mp.setattr(q, "need_tab", lambda sh, name: type("T", (), {"rows": list(self.rows.values())})())
        mp.setattr(q, "release", lambda sh, k, note, dry: self.calls.append(("release", k, note)))
        mp.setattr(q, "finish", lambda sh, k, status, reason, conf, rec, notes, dry, force=False: self.calls.append(
            ("finish", k, status, reason, rec, dry)))
        mp.setattr(q, "add_question", lambda sh, k, qn, t, o, dry: self.questions.append((k, qn, t, o)) or True)
        mp.setattr(st, "housekeeping", lambda sh, work, dry: self.calls.append(("housekeeping", dry)) or {})

    def names(self):
        return [c[0] for c in self.calls]


def opts(**kw):
    return st.Opts(**kw)


def _setup(tmp_path, monkeypatch, keys=("gh:1", "gh:2"), **rowkw):
    make_pdf(tmp_path / "resumes" / "a.pdf")
    rows = [claim(tmp_path, job_key=k, url=f"https://boards.greenhouse.io/acme/jobs/{k.split(':')[1]}",
                  **rowkw) for k in keys]
    return World(monkeypatch, rows)


def start(tmp_path, o, fetch=None):
    p = profile()
    return st.session_start(None, tmp_path / "work", tmp_path, o,
                            loaders=(lambda: p, lambda: "## Why are you interested in this company?\nBecause.\n\n"
                                     "## Do you have a security clearance?\nNo.",
                                     lambda: {}), fetch=fetch)


def test_session_start_ready_path_and_housekeeping_once(tmp_path, monkeypatch):
    w = _setup(tmp_path, monkeypatch)
    ok_form = fetcher(200, json.dumps({"questions": []}))
    res = start(tmp_path, opts(), ok_form)
    assert res["status"] == "ready" and res["job_key"] == "gh:1"
    assert res["packet"].endswith("packet.md") and res["account"] == "not needed"
    assert w.names()[:3] == ["housekeeping", "claim", "alive"]
    assert (tmp_path / res["packet"]).is_file()
    res2 = start(tmp_path, opts(housekeeping=False, exclude=["gh:1"]), ok_form)
    assert res2["job_key"] == "gh:2" and w.names().count("housekeeping") == 1  # --next skips it
    # every per-step command is still its own CLI subcommand
    from scripts import sheet

    cmds = sheet.build_parser()._subparsers._group_actions[0].choices
    assert {"claim", "alive", "resume-check", "reclaim", "expire", "bank-sync"} <= set(cmds)


def test_session_start_skips_closed_and_accountless_jobs(tmp_path, monkeypatch):
    w = _setup(tmp_path, monkeypatch, keys=("gh:1", "wd:2", "gh:3"))
    w.rows["wd:2"].update(ats="workday", url="https://acme.wd5.myworkdayjobs.com/en-US/x/job/R1")
    w.dead.add("gh:1")
    res = start(tmp_path, opts(housekeeping=False), fetcher(200, json.dumps({"questions": []})))
    assert res["job_key"] == "wd:2" or res["job_key"] == "gh:3"
    res = start(tmp_path, opts(housekeeping=False))
    assert res["status"] == "ready" and res["job_key"] == "gh:3"
    assert ["gh:1", "posting closed: Acme - ML Engineer"] in res["skipped"]
    assert ("release", "wd:2", "account needed: acme") in w.calls  # no account: back to ready, next job


def test_session_start_stale_resume_is_a_retailor_signal(tmp_path, monkeypatch):
    w = _setup(tmp_path, monkeypatch)
    w.stale.add("gh:1")
    res = start(tmp_path, opts(housekeeping=False))
    assert res["status"] == "retailor" and res["job_key"] == "gh:1"
    assert ("release", "gh:1", "re-tailor") in w.calls and "finish" not in w.names()
    # a dry rehearsal only warns
    w.calls.clear()
    res = start(tmp_path, opts(housekeeping=False, dry=True), fetcher(200, json.dumps({"questions": []})))
    assert res["status"] == "ready" and any("outdated" in x for x in res["warnings"])


def test_session_start_unmatched_questions_are_returned_not_finished(tmp_path, monkeypatch):
    w = _setup(tmp_path, monkeypatch)
    res = start(tmp_path, opts(housekeeping=False, exclude=["gh:2"]), fetcher(200, gh_form()))
    assert res["status"] == "ready" and res["job_key"] == "gh:1"
    pre = res["preflight"]
    assert pre["status"] == "unmatched"
    assert [u["question"] for u in pre["unmatched"]] == ["How many years of Kubernetes experience do you have?",
                                                         "Tell us about a project"]
    assert pre["unmatched"][1]["type"] == "select" and pre["unmatched"][1]["options"] == ["A", "B"]
    assert all(u["required"] for u in pre["unmatched"])
    assert w.questions == [] and "finish" not in w.names()


def _derived_file(tmp_path, data, key="gh:1"):
    f = tmp_path / "work" / "apply" / at.safe_key(key) / "derived.json"
    f.write_text(json.dumps(data), encoding="utf-8")
    return f


def _ready_job(tmp_path, monkeypatch):
    w = _setup(tmp_path, monkeypatch)
    res = start(tmp_path, opts(housekeeping=False, exclude=["gh:2"]), fetcher(200, gh_form()))
    return w, res, tmp_path / res["packet"]


GOOD = {"question": "Where are you based?", "answer": "Remote", "source": "Form facts: Location"}


def test_derived_answers_append_and_parse_packet(tmp_path, monkeypatch):
    _, res, packet = _ready_job(tmp_path, monkeypatch)
    f = _derived_file(tmp_path, {"derived": [GOOD], "gaps": []})
    rep = at.cmd_derived_answers("gh:1", f, tmp_path / "work", False)
    assert rep["appended"] == 1 and rep["finished"] is False
    text = packet.read_text("utf-8")
    assert text.count("## Derived answers (supervisor, from packet facts") == 1
    assert "- Where are you based? -> Remote (source: Form facts: Location)" in text
    assert "remote" in at.parse_packet(text)["values"]  # counts like an approved answer
    at.cmd_derived_answers("gh:1", f, tmp_path / "work", False)  # idempotent
    assert packet.read_text("utf-8").count("Where are you based? ->") == 1


def test_derived_answers_validation(tmp_path, monkeypatch):
    _, _, packet = _ready_job(tmp_path, monkeypatch)
    before = packet.read_text("utf-8")
    bad = [{**GOOD, "answer": "x" * 501}, {**GOOD, "source": " "}, {**GOOD, "answer": ""},
           {**GOOD, "question": "What is your gender identity?"},
           {**GOOD, "question": "Are you a protected veteran?"},
           {**GOOD, "question": "Do you have a disability?"}]
    for d in bad:
        with pytest.raises(at.ToolError):
            at.cmd_derived_answers("gh:1", _derived_file(tmp_path, {"derived": [GOOD, d]}), tmp_path / "work", False)
    for data in ([], {"derived": "x"}, {"gaps": [{"type": "text"}]}):
        with pytest.raises(at.ToolError):
            at.cmd_derived_answers("gh:1", _derived_file(tmp_path, data), tmp_path / "work", False)
    assert packet.read_text("utf-8") == before  # nothing written on any rejection


def test_derived_answers_dry_run_writes_nothing(tmp_path, monkeypatch):
    w, _, packet = _ready_job(tmp_path, monkeypatch)
    before = packet.read_text("utf-8")
    f = _derived_file(tmp_path, {"derived": [GOOD], "gaps": [{"question": "Rate your Spark", "type": "text"}]})
    rep = at.cmd_derived_answers("gh:1", f, tmp_path / "work", True, True)
    assert rep["appended"] == 1 and rep["dry_run"] and not rep["finished"]
    assert packet.read_text("utf-8") == before and w.questions == [] and "finish" not in w.names()


def test_derived_answers_with_gaps_stop_before_dispatch(tmp_path, monkeypatch):
    w, _, packet = _ready_job(tmp_path, monkeypatch)
    f = _derived_file(tmp_path, {"derived": [GOOD], "gaps": [
        {"question": "Rate your Spark skills 1-5", "type": "select", "options": ["1", "5"]}, {"question": "Why us?"}]})
    rep = at.cmd_derived_answers("gh:1", f, tmp_path / "work", False, True, sh=object(), root=tmp_path)
    assert rep["finished"] and len(rep["questions_added"]) == 2
    assert [x[1] for x in w.questions] == ["Rate your Spark skills 1-5", "Why us?"]
    assert w.questions[0][3] == "1 | 5"
    fin = [c for c in w.calls if c[0] == "finish"][0]
    assert fin[1] == "gh:1" and fin[2] == "needs_human" and "2 required questions" in fin[3] and fin[4]
    result = json.loads((packet.parent / "result.json").read_text("utf-8"))
    assert result["status"] == "needs_human" and len(result["questions_added"]) == 2  # requeue_answered reads this
    assert "Where are you based? ->" in packet.read_text("utf-8")  # derived ones were still saved


def test_session_start_preflight_failure_falls_back_to_browser_path(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)

    def boom(url, body=None):
        raise TimeoutError("slow")

    res = start(tmp_path, opts(housekeeping=False), boom)
    assert res["status"] == "ready" and res["preflight"]["status"] == "failed"


def test_session_start_prepare_error_finishes_needs_human(tmp_path, monkeypatch):
    w = _setup(tmp_path, monkeypatch, keys=("gh:1",))
    w.rows["gh:1"]["resume_file"] = "resumes/missing.pdf"
    res = start(tmp_path, opts(housekeeping=False))
    assert res["status"] == "none" and w.names().count("finish") == 1
    assert "resume not found" in [c for c in w.calls if c[0] == "finish"][0][3]


def test_session_start_with_job_list_takes_first_usable_key(tmp_path, monkeypatch):
    w = _setup(tmp_path, monkeypatch, keys=("gh:1", "gh:2"))
    w.dead.add("gh:1")
    res = start(tmp_path, opts(housekeeping=False, job_keys=["gh:1", "gh:2"]),
                fetcher(200, json.dumps({"questions": []})))
    assert res["job_key"] == "gh:2"
    assert [c[1] for c in w.calls if c[0] == "claim"] == ["gh:1", "gh:2"]


# ── Submit gate regressions ──────────────────────────────────────────────────

def test_session_start_never_arms_or_approves_a_submit(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    res = start(tmp_path, opts(housekeeping=False), fetcher(200, json.dumps({"questions": []})))
    gdir = gh.guard_dir(tmp_path / "work", Path(res["dir"]).name)
    assert not (gdir / gh.SUBMIT_FILE).exists() and not (gdir / gh.GO_MARKER).exists()
    assert gh.take_armed(tmp_path / "work", "left_click", 1, "ref_1") is None
    assert "approve" not in json.dumps(res)


def test_next_job_does_not_touch_the_previous_jobs_gate(tmp_path, monkeypatch):
    """Multi-job sessions: job A awaits the user's go; preparing job B neither clears A's wait nor gives B a go."""
    _setup(tmp_path, monkeypatch)
    ok_form = fetcher(200, json.dumps({"questions": []}))
    a = start(tmp_path, opts(housekeeping=False), ok_form)
    work = tmp_path / "work"
    a_dir = Path(a["dir"]).name
    gh.stamp_awaiting(work, a_dir)
    assert gh.waiting_for_go(gh.guard_dir(work, a_dir))
    b = start(tmp_path, opts(housekeeping=False, exclude=["gh:1"]), ok_form)
    assert b["job_key"] == "gh:2"
    assert gh.waiting_for_go(gh.guard_dir(work, a_dir))  # A still needs its own go
    assert not gh.waiting_for_go(gh.guard_dir(work, Path(b["dir"]).name))  # B has not reached its end yet


def test_budgets_and_fill_plan_do_not_change_presubmit_stamp(tmp_path):
    """presubmit still stamps awaiting_go for a supervised job whatever the budgets are."""
    make_pdf(tmp_path / "resumes" / "a.pdf")
    prep(tmp_path, claim_file(tmp_path))
    d = tmp_path / "work" / "apply" / at.safe_key("gh:123")
    rf = d / "result.json"
    rf.write_text(json.dumps({"job_key": "gh:123", "status": "awaiting_go", "resume": str(
        (tmp_path / "resumes" / "a.pdf").resolve()), "progress": ["My Information"]}), encoding="utf-8")
    at.cmd_presubmit(rf, tmp_path / "work")
    assert gh.waiting_for_go(gh.guard_dir(tmp_path / "work", d.name))


# ── fix 7: submit-blocked state ──────────────────────────────────────────────

def test_submit_blocked_mark_and_dashboard_banner(tmp_path):
    from scripts import dashboard

    work = tmp_path / "work"
    d = work / "apply" / at.safe_key("gh:123")
    d.mkdir(parents=True)
    (d / "claim.json").write_text(json.dumps({"job_key": "gh:123", "company": "Acme", "title": "ML Engineer"}),
                                  encoding="utf-8")
    assert at.submit_blocked_jobs(work) == []
    assert dashboard.blocked_html([]) == ""
    at.cmd_submit_blocked(work, "gh:123")
    rows = at.submit_blocked_jobs(work)
    assert rows[0]["company"] == "Acme"
    html = dashboard.blocked_html(rows)
    assert "Submit blocked: click in the open tab" in html and "Acme" in html
    assert dashboard.submit_blocked(work)[0]["job_key"] == "gh:123"
    at.cmd_submit_blocked(work, "gh:123", clear=True)
    assert at.submit_blocked_jobs(work) == []
    with pytest.raises(at.ToolError):
        at.cmd_submit_blocked(work, "nope")
    skill = (ROOT / ".claude" / "skills" / "apply-batch" / "SKILL.md").read_text(encoding="utf-8")
    assert "click Submit in the open tab" in skill.replace("\n           ", " ") or "click in the open tab" in skill
    assert "please click Submit" in " ".join(skill.split())
