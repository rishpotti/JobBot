from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from scripts import apply_tools as at

EXAMPLE = Path(__file__).resolve().parent.parent / "candidate.example"
GH = at.safe_key("gh:123")


@pytest.fixture(autouse=True)
def _candidate(monkeypatch):
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(EXAMPLE))


def make_pdf(path: Path, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4 fake")
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


def claim_file(tmp_path: Path, **kw) -> Path:
    claim = {"job_key": "gh:123", "url": "https://boards.greenhouse.io/acme/jobs/123", "ats": "greenhouse",
             "apply_channel": "ats", "resume_file": "resumes/a.pdf", "cover_letter_file": "", "fit_notes": "good fit",
             "company": "Acme", "title": "ML Engineer", "region": "us", **kw}
    p = tmp_path / "claim.json"
    p.write_text(json.dumps(claim), encoding="utf-8")
    return p


def run(tmp_path: Path, *argv: str) -> int:
    return at.main(["--work-dir", str(tmp_path / "work"), "--apps-dir", str(tmp_path / "applications"), *argv])


# ── url_allowed ──────────────────────────────────────────────────────────────

JOB = "https://careers.acme.com/jobs/1"


@pytest.mark.parametrize("url,ats,ok", [
    ("https://careers.acme.com/apply", "greenhouse", True),
    ("https://www.acme.com/x?y=1", "greenhouse", True),
    ("https://boards.greenhouse.io/acme/jobs/1", "greenhouse", True),
    ("https://acme.wd5.myworkdayjobs.com/en-US/x", "workday", True),
    ("https://jobs.ashbyhq.com/acme", "ashby", True),
    ("https://evil-greenhouse.io/x", "greenhouse", False),
    ("https://greenhouse.io.evil.com/x", "greenhouse", False),
    ("https://greenhouse.io@evil.com/x", "greenhouse", False),
    ("https://www.linkedin.com/jobs/view/1", "greenhouse", False),
    ("https://linkedin.com/x", "greenhouse", False),
    ("https://mail.google.com/mail/u/0/#search", "workday", False),
    ("https://mail.google.com/mail/u/0/", "greenhouse", False),
    ("https://google.com/", "workday", False),
    ("javascript:alert(1)", "greenhouse", False),
    ("file:///c:/x", "greenhouse", False),
    ("ftp://acme.com/x", "greenhouse", False),
    ("not a url", "greenhouse", False),
])
def test_url_allowed_table(url, ats, ok):
    assert at.url_allowed(url, JOB, ats)[0] is ok


def test_linkedin_denied_even_when_job_is_on_linkedin():
    assert at.url_allowed("https://www.linkedin.com/x", "https://www.linkedin.com/jobs/1", "other")[0] is False


def test_registrable_domain_three_labels_for_co_uk():
    assert at.registrable("jobs.acme.co.uk") == "acme.co.uk"
    assert at.registrable("a.b.acme.com") == "acme.com"
    ok, _ = at.url_allowed("https://other.co.uk/x", "https://jobs.acme.co.uk/1", "x")
    assert not ok
    assert at.url_allowed("https://apply.acme.co.uk/x", "https://jobs.acme.co.uk/1", "x")[0]


# ── prepare ──────────────────────────────────────────────────────────────────

def test_prepare_writes_packet_and_claim(tmp_path, capsys):
    make_pdf(tmp_path / "resumes" / "a.pdf")
    cf = claim_file(tmp_path)
    assert run(tmp_path, "prepare", str(cf), "--allow-example", "--dry-run") == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["auto_submit"] is False and Path(rep["resume"]).is_absolute() and Path(rep["resume"]).is_file()
    d = tmp_path / "work" / "apply" / GH
    assert json.loads((d / "claim.json").read_text(encoding="utf-8"))["job_key"] == "gh:123"
    text = (d / "packet.md").read_text(encoding="utf-8")
    assert "Acme" in text and "First name: Alex" in text and "Last name: Example" in text
    assert "Work authorization (us)" in text and "Work authorization (europe)" not in text
    assert "EEO gender: Decline to self-identify" in text
    assert "Are you willing to relocate?" in text  # answer bank included
    assert "dry (never click Submit)" in text and "auto_submit: false" in text
    assert len(text.splitlines()) <= 250


def test_prepare_unknown_region_lists_both_and_auto_submit(tmp_path):
    make_pdf(tmp_path / "resumes" / "a.pdf")
    cf = claim_file(tmp_path, region="")
    from jobbot import candidate

    # live mode needs a non-example candidate; exercise it through injectable loaders
    profile = candidate.load_profile()
    profile["name"] = "Jo Real"
    rep = at.cmd_prepare(cf, tmp_path / "work", tmp_path, False, False,
                         loaders=(lambda: profile, lambda: "## Q\nA", lambda: {"auto_submit_ats": ["greenhouse"]}))
    assert rep["auto_submit"] is False  # no live reviews yet: not eligible
    log = tmp_path / "work" / "apply" / "reviews.jsonl"
    log.write_text("".join(json.dumps({"job_key": f"g{i}", "ats": "greenhouse", "mode": "live", "fields_total": 5,
                                       "fields_fixed": [], "critical_errors": [], "checks_pass": True}) + "\n"
                           for i in range(10)), encoding="utf-8")
    rep = at.cmd_prepare(cf, tmp_path / "work", tmp_path, False, False,
                         loaders=(lambda: profile, lambda: "## Q\nA", lambda: {"auto_submit_ats": ["greenhouse"]}))
    assert rep["auto_submit"] is True
    cur = json.loads((tmp_path / "work" / "apply" / "current.json").read_text(encoding="utf-8"))
    assert cur["auto_submit"] is True
    # a supervised session (apply_session.ps1 without -Unattended) never auto-submits; stale attempt files are cleared
    jd = tmp_path / "work" / "apply" / GH
    for stale in ("actions.count", "go.ok", "result.json", "presubmit.md"):
        (jd / stale).write_text("x", encoding="utf-8")
    import os
    os.environ["JOBBOT_APPLY_SUPERVISED"] = "1"
    try:
        rep = at.cmd_prepare(cf, tmp_path / "work", tmp_path, False, False,
                             loaders=(lambda: profile, lambda: "## Q\nA", lambda: {"auto_submit_ats": ["greenhouse"]}))
    finally:
        del os.environ["JOBBOT_APPLY_SUPERVISED"]
    assert rep["auto_submit"] is False
    assert not any((jd / s).exists() for s in ("actions.count", "go.ok", "result.json", "presubmit.md"))
    text = (tmp_path / "work" / "apply" / GH / "packet.md").read_text(encoding="utf-8")
    assert "Work authorization (us)" in text and "Work authorization (europe)" in text
    # dry never auto-submits
    rep = at.cmd_prepare(cf, tmp_path / "work", tmp_path, True, False,
                         loaders=(lambda: profile, lambda: "## Q\nA", lambda: {"auto_submit_ats": ["greenhouse"]}))
    assert rep["auto_submit"] is False


def test_prepare_refuses_example_candidate(tmp_path, capsys):
    make_pdf(tmp_path / "resumes" / "a.pdf")
    cf = claim_file(tmp_path)
    assert run(tmp_path, "prepare", str(cf), "--dry-run") == 2
    assert "example" in capsys.readouterr().err
    assert not (tmp_path / "work" / "apply").exists()


def test_allow_example_without_dry_run_is_an_error(tmp_path, capsys):
    make_pdf(tmp_path / "resumes" / "a.pdf")
    assert run(tmp_path, "prepare", str(claim_file(tmp_path)), "--allow-example") == 2
    assert "--dry-run" in capsys.readouterr().err


def test_prepare_resume_resolution(tmp_path, capsys):
    cf = claim_file(tmp_path)
    args = ["prepare", str(cf), "--allow-example", "--dry-run"]
    assert run(tmp_path, *args) == 2  # nothing anywhere
    assert "ERROR: resume not found" in capsys.readouterr().err
    old = make_pdf(tmp_path / "work" / "base_dry" / "ml.pdf", 1_000_000)
    new = make_pdf(tmp_path / "work" / "resumes_dry" / "x" / "new.pdf", 2_000_000)
    assert run(tmp_path, *args) == 0  # dry fallback: newest PDF
    assert json.loads(capsys.readouterr().out)["resume"] == str(new.resolve())
    assert old.exists()
    explicit = make_pdf(tmp_path / "tests" / "fixtures" / "mine.pdf")
    assert run(tmp_path, *args, "--resume", str(explicit)) == 0
    assert json.loads(capsys.readouterr().out)["resume"] == str(explicit.resolve())
    outside = make_pdf(tmp_path / "elsewhere" / "x.pdf")
    assert run(tmp_path, *args, "--resume", str(outside)) == 2  # not under resumes/, work/ or tests/ (dry)
    assert "must be inside" in capsys.readouterr().err
    # a non-pdf is rejected and the row path beats the fallback
    (tmp_path / "resumes").mkdir()
    (tmp_path / "resumes" / "a.pdf").write_text("x", encoding="utf-8")
    (tmp_path / "resumes" / "a.pdf").rename(tmp_path / "resumes" / "a.pdf.txt")
    assert run(tmp_path, "prepare", str(claim_file(tmp_path, resume_file="resumes/a.pdf.txt")),
               "--allow-example", "--dry-run", "--resume", str(tmp_path / "resumes" / "a.pdf.txt")) == 2


def test_prepare_live_does_not_fall_back_to_dry_pdfs(tmp_path, capsys):
    make_pdf(tmp_path / "work" / "base_dry" / "ml.pdf")
    from jobbot import candidate

    profile = candidate.load_profile()
    profile["name"] = "Jo Real"
    with pytest.raises(at.ToolError, match="resume not found"):
        at.cmd_prepare(claim_file(tmp_path), tmp_path / "work", tmp_path, False, False,
                       loaders=(lambda: profile, lambda: "", lambda: {}))


def test_prepare_cover_letter_paths(tmp_path, capsys):
    make_pdf(tmp_path / "resumes" / "a.pdf")
    cover = tmp_path / "work" / "covers" / "c.txt"
    cover.parent.mkdir(parents=True)
    cover.write_text("hello", encoding="utf-8")
    ok = claim_file(tmp_path, cover_letter_file="work/covers/c.txt")
    assert run(tmp_path, "prepare", str(ok), "--allow-example", "--dry-run") == 0
    assert str(cover.resolve()) in (tmp_path / "work" / "apply" / GH / "packet.md").read_text(encoding="utf-8")
    capsys.readouterr()
    bad = claim_file(tmp_path, cover_letter_file="work/covers/missing.txt")
    assert run(tmp_path, "prepare", str(bad), "--allow-example", "--dry-run") == 2


# ── check-url ────────────────────────────────────────────────────────────────

def test_check_url_cli(tmp_path, capsys):
    make_pdf(tmp_path / "resumes" / "a.pdf")
    run(tmp_path, "prepare", str(claim_file(tmp_path)), "--allow-example", "--dry-run")
    capsys.readouterr()
    assert run(tmp_path, "check-url", "gh:123", "https://boards.greenhouse.io/x") == 0
    assert capsys.readouterr().out.strip() == "allow"
    d = tmp_path / "work" / "apply" / GH
    assert run(tmp_path, "check-url", str(d), "https://www.linkedin.com/jobs") == 4
    assert capsys.readouterr().out.startswith("deny: ")
    assert run(tmp_path, "check-url", "nope", "https://x.com") == 2


# ── record / presubmit ───────────────────────────────────────────────────────

def result(**kw) -> dict:
    base = {"job_key": "gh:123", "status": "applied", "company": "Acme", "title": "ML Engineer",
            "url": "https://boards.greenhouse.io/acme/jobs/123", "ats": "greenhouse", "resume": "/r/a.pdf",
            "cover_letter": "", "fields": [{"label": "Email", "value": "a@b.c", "source": "profile"},
                                           {"label": "Why us", "value": "Because", "source": "generated"}],
            "free_text": [{"question": "Why Acme?", "answer": "Because\nof things."}],
            "questions_added": ["Pronouns?"], "confirmation": "Thank you for applying", "reason": "",
            "actions": 17, "submitted_at": "2026-06-10T12:00:00Z"}
    return {**base, **kw}


def write_result(tmp_path: Path, **kw) -> Path:
    p = tmp_path / "result.json"
    p.write_text(json.dumps(result(**kw)), encoding="utf-8")
    return p


def test_record_writes_markdown(tmp_path, capsys):
    assert run(tmp_path, "record", str(write_result(tmp_path))) == 0
    path = capsys.readouterr().out.strip()
    text = (tmp_path / "applications" / f"{GH}.md").read_text(encoding="utf-8")
    assert path.endswith(f"applications/{GH}.md")
    for want in ("- Status: applied", "Thank you for applying", "/r/a.pdf", "Email: a@b.c (profile)",
                 "Why Acme?", "Pronouns?", "Recorded: "):
        assert want in text


def test_record_dry_run_goes_to_applications_dry(tmp_path):
    assert run(tmp_path, "record", str(write_result(tmp_path, status="dry_done", confirmation="")), "--dry-run") == 0
    assert (tmp_path / "work" / "applications_dry" / f"{GH}.md").is_file()
    assert not (tmp_path / "applications").exists()


def test_record_never_overwrites_applied_without_force(tmp_path, capsys):
    assert run(tmp_path, "record", str(write_result(tmp_path))) == 0
    p = write_result(tmp_path, status="needs_human", reason="captcha", confirmation="")
    assert run(tmp_path, "record", str(p)) == 2
    assert "already records an applied job" in capsys.readouterr().err
    assert "- Status: applied" in (tmp_path / "applications" / f"{GH}.md").read_text(encoding="utf-8")
    assert run(tmp_path, "record", str(p), "--force") == 0
    assert "- Status: needs_human" in (tmp_path / "applications" / f"{GH}.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("kw,msg", [
    ({"status": "applied", "confirmation": "  "}, "confirmation"),
    ({"status": "needs_human", "reason": ""}, "reason"),
    ({"status": "weird"}, "status"),
    ({"extra": 1}, "unknown keys"),
    ({"actions": "3"}, "actions"),
    ({"actions": True}, "actions"),
    ({"fields": [{"label": "a", "value": "b", "source": "guess"}]}, "source"),
    ({"fields": [{"label": "a", "value": "b"}]}, "exactly the keys"),
    ({"free_text": "x"}, "free_text"),
    ({"questions_added": [1]}, "questions_added"),
    ({"submitted_at": "yesterday"}, "submitted_at"),
    ({"job_key": ""}, "job_key"),
    ({"title": 5}, "title"),
])
def test_record_validation_errors(tmp_path, capsys, kw, msg):
    assert run(tmp_path, "record", str(write_result(tmp_path, **kw))) == 2
    assert msg in capsys.readouterr().err


def test_record_bad_json_and_non_object(tmp_path, capsys):
    p = tmp_path / "r.json"
    p.write_text("{nope", encoding="utf-8")
    assert run(tmp_path, "record", str(p)) == 2
    p.write_text("[]", encoding="utf-8")
    assert run(tmp_path, "record", str(p)) == 2


def test_record_trims_strings():
    res = at.validate_result(result(company="  Acme  ", status="dry_done", confirmation=""))
    assert res["company"] == "Acme"


def test_presubmit_writes_and_flags_generated(tmp_path, capsys):
    p = write_result(tmp_path, status="awaiting_go", confirmation="")
    assert run(tmp_path, "presubmit", str(p)) == 0
    out = capsys.readouterr().out
    f = tmp_path / "work" / "apply" / GH / "presubmit.md"
    assert f.read_text(encoding="utf-8") == out
    assert "! Why us: Because" in out and "Why Acme?" in out and "Because of things." in out
    assert "Cover letter: none" in out and len(out.splitlines()) <= 40


def test_presubmit_caps_at_40_lines():
    many = [{"question": f"q{i}", "answer": "a" * 1000} for i in range(60)]
    text = at.render_presubmit(at.validate_result(result(free_text=many)))
    lines = text.splitlines()
    assert len(lines) == 40 and lines[-1].startswith("... ")
    assert all(len(x) < 400 for x in lines)


# ── check / review / scorecard ───────────────────────────────────────────────

PACKET = r"""# Apply packet

## Files
- Resume (absolute, upload this): C:\Work\Resumes\a.pdf
- Cover letter: none

## Mode
- Mode: live

## Form facts
- Work authorization (us): authorized: True, needs_sponsorship_now: False
- EEO gender: Decline to self-identify
- Salary answer: Open to discussing

## Approved answers (answer_bank.md)

## Are you willing to relocate?
Yes, within the US.
"""


def setup_job(tmp_path: Path, **kw) -> Path:
    d = tmp_path / "work" / "apply" / GH
    d.mkdir(parents=True, exist_ok=True)
    (d / "packet.md").write_text(PACKET, encoding="utf-8")
    (d / "claim.json").write_text(json.dumps({"job_key": "gh:123", "ats": "greenhouse"}), encoding="utf-8")
    base = {"resume": "c:/work/resumes/A.pdf", "questions_added": [], "fields": [
        {"label": "Are you authorized to work in the US?", "value": "Yes", "source": "profile"},
        {"label": "Require sponsorship?", "value": "No", "source": "profile"},
        {"label": "Gender", "value": "Prefer not to say", "source": "profile"},
        {"label": "Willing to relocate", "value": "yes", "source": "answer_bank"}]}
    rp = d / "result.json"
    rp.write_text(json.dumps(result(**{**base, **kw})), encoding="utf-8")
    return rp


def test_check_pass_and_writes_checks_json(tmp_path, capsys):
    rp = setup_job(tmp_path)
    assert run(tmp_path, "check", str(rp)) == 0
    assert capsys.readouterr().out.startswith("CHECKS: pass")
    assert json.loads((rp.parent / "checks.json").read_text(encoding="utf-8"))["pass"] is True


def test_check_failures(tmp_path, capsys):
    bad = [{"label": "Visa sponsorship", "value": "Maybe", "source": "profile"},
           {"label": "Expected salary", "value": "250k", "source": "generated"},
           {"label": "Hobby", "value": "x", "source": "generated"}]
    rp = setup_job(tmp_path, fields=bad, resume="/other.pdf", actions=41, status="dry_done",
                   confirmation="", questions_added=["q"])
    assert run(tmp_path, "check", str(rp)) == 5
    out = capsys.readouterr().out
    for want in ("CHECKS: fail", "resume mismatch", "critical mismatch: Visa sponsorship",
                 "critical source: Expected salary", "actions 41",
                 "questions_added requires", "warning: generated field: Hobby"):
        assert want in out


def test_check_rish_source_needs_no_match_and_long_answer_warns(tmp_path, capsys):
    rp = setup_job(tmp_path, fields=[{"label": "Start date", "value": "tomorrow", "source": "rish"}],
                   free_text=[{"question": "Why?", "answer": "x" * 1600}])
    assert run(tmp_path, "check", str(rp)) == 0
    assert "warning: long free-text" in capsys.readouterr().out


def test_presubmit_puts_checks_on_top(tmp_path, capsys):
    rp = setup_job(tmp_path, resume="/other.pdf", status="awaiting_go", confirmation="")
    assert run(tmp_path, "presubmit", str(rp)) == 0
    text = (rp.parent / "presubmit.md").read_text(encoding="utf-8")
    assert text.startswith("CHECKS: fail") and "resume mismatch" in text.splitlines()[1]
    assert (rp.parent / "checks.json").is_file()


def test_review_and_scorecard(tmp_path, capsys):
    rp = setup_job(tmp_path)
    run(tmp_path, "check", str(rp))
    capsys.readouterr()
    assert run(tmp_path, "review", "gh:nope", "--verdict", "go") == 2
    assert run(tmp_path, "review", "gh:123", "--verdict", "fix", "--fixed", "a;b", "--critical", "Gender") == 0
    rec = json.loads(capsys.readouterr().out)
    assert rec["ats"] == "greenhouse" and rec["mode"] == "live" and rec["fields_total"] == 4
    assert rec["fields_fixed"] == ["a", "b"] and rec["checks_pass"] is True and rec["generated_count"] == 0
    assert run(tmp_path, "review", "gh:123", "--verdict", "go", "--dry-run-session") == 0  # last one wins
    capsys.readouterr()
    log = (tmp_path / "work" / "apply" / "reviews.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(log) == 2
    assert run(tmp_path, "scorecard", "--json", "--min-n", "1") == 0
    card = json.loads(capsys.readouterr().out)
    gh = card["ats"]["greenhouse"]
    assert gh["n_dry"] == 1 and gh["n_live"] == 0 and gh["eligible"] is False and gh["accuracy"] == 1.0
    assert run(tmp_path, "scorecard") == 0
    assert "greenhouse" in capsys.readouterr().out


def test_scorecard_eligibility(tmp_path):
    work = tmp_path / "work"
    log = work / "apply" / "reviews.jsonl"
    log.parent.mkdir(parents=True)

    def rev(i, **kw):
        return {"job_key": f"k{i}", "ats": "lever", "mode": "live", "verdict": "go", "fields_total": 20,
                "fields_fixed": [], "critical_errors": [], "checks_pass": True, "actions": 10, **kw}

    def write(rows):
        log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    write([rev(i) for i in range(10)])
    assert at.scorecard(work, 10, 0.95)["ats"]["lever"]["eligible"] is True
    assert at.scorecard(work, 11, 0.95)["ats"]["lever"]["eligible"] is False
    write([rev(i) for i in range(9)] + [rev(9, fields_fixed=["a", "b", "c"])])  # 3/200 fixed = 98.5%
    assert at.scorecard(work, 10, 0.95)["ats"]["lever"]["eligible"] is True
    assert at.scorecard(work, 10, 0.99)["ats"]["lever"]["eligible"] is False
    write([rev(i) for i in range(9)] + [rev(9, critical_errors=["Gender"])])
    assert at.scorecard(work, 10, 0.95)["ats"]["lever"]["eligible"] is False
    write([rev(i) for i in range(9)] + [rev(9, checks_pass=False)])
    card = at.scorecard(work, 10, 0.95)
    assert card["ats"]["lever"]["eligible"] is False and card["overall"]["check_fails"] == 1


@pytest.mark.parametrize("label,value,ok", [
    ("Will you now or in the future require visa sponsorship?", "Yes", False),
    ("Will you now or in the future require visa sponsorship?", "No", True),
    ("Are you legally authorized to work in the US?", "No", False),
    ("Are you legally authorized to work in the US?", "Yes, I am", True),
    ("Are you currently legally authorized to work in the United States for our company without sponsorship?",
     "Yes", True),
    ("Are you currently legally authorized to work in the United States for our company without sponsorship?",
     "No", False),
    ("Are you authorized to work in the US without the need for visa sponsorship?", "Yes", True),
    ("Are you currently legally authorized to work in the United States for our company without the company "
     "sponsoring a visa?", "Yes", True),
    ("Are you currently legally authorized to work in the United States for our company without the company "
     "sponsoring a visa?", "No", False),
])
def test_check_yes_no_uses_work_authorization_facts(tmp_path, capsys, label, value, ok):
    rp = setup_job(tmp_path, fields=[{"label": label, "value": value, "source": "profile"}])
    assert run(tmp_path, "check", str(rp)) == (0 if ok else 5)
    out = capsys.readouterr().out
    assert ("critical mismatch" in out) is not ok


def test_check_sponsorship_with_two_regions_and_relocation(tmp_path, capsys):
    rp = setup_job(tmp_path, fields=[
        {"label": "Do you need sponsorship?", "value": "Yes", "source": "profile"},
        {"label": "Willing to relocate?", "value": "No", "source": "profile"},
        {"label": "Are you a veteran?", "value": "No", "source": "profile"}])
    pk = rp.parent / "packet.md"
    text = pk.read_text(encoding="utf-8").replace(
        "- EEO gender", "- Work authorization (europe): authorized: False, needs_sponsorship: True\n"
        "- Relocation: willing. Open to moving.\n- EEO gender")
    pk.write_text(text, encoding="utf-8")
    assert run(tmp_path, "check", str(rp)) == 5
    out = capsys.readouterr().out
    assert "critical mismatch: Do you need sponsorship?" not in out  # europe row needs it
    assert "critical mismatch: Willing to relocate?" in out
    assert "unverified yes/no: Are you a veteran?" in out


# ── strict url_allowed, resolvers, presubmit order ───────────────────────────

@pytest.mark.parametrize("url", [
    "https://evil.com\\@greenhouse.io/x",
    "https://evil.com\\.greenhouse.io/",
    "https://boards.greenhouse.io\\@evil.com/",
    "https:\\\\boards.greenhouse.io/x",
    "https://boards.greenhouse.io/\tx",
    "https://evil.com\t.greenhouse.io/",
    "https://boards.greenhouse.io/x\n",
    "https://boards.green\nhouse.io/x",
    "https://boards.greenhouse.io/ x",
    "https://boards.greenhouse.io/\x00",
    "https://boards.greenhouse.io@evil.com/x",
    "https://user:pw@boards.greenhouse.io/x",
    "https://boards.greenhouse.io:8443/x",
    "https://boards.greenhouse.io:22/x",
    "https://boards.greenhouse.io:abc/x",
    "https://greenhouse.io.evil.com/x",
    "https://boards.greenhouse.io.evil.com./x",
    "https://evil.com./x",
    "https://GREENHOUSE.IO.EVIL.COM/x",
    "https://gr\u00e9enhouse.io/x",
    "https://xn--grenhouse-j1a.io/x",
    "https://xn--boards-greenhouse.io/x",
    "data:text/html,<script>1</script>",
    "javascript:alert(1)",
    "https://127.0.0.1/x",
    "https://[::1]/x",
    "https://2130706433/x",
    "https://evil.com%2f.greenhouse.io/x",
    "//boards.greenhouse.io/x",
    "",
])
def test_url_allowed_rejects_tricks(url):
    assert at.url_allowed(url, JOB, "greenhouse")[0] is False


@pytest.mark.parametrize("url", [
    "https://boards.greenhouse.io/acme",
    "HTTPS://BOARDS.GREENHOUSE.IO/acme",
    "https://boards.greenhouse.io./acme",
    "https://boards.greenhouse.io:443/acme",
    "http://boards.greenhouse.io:80/acme",
])
def test_url_allowed_normalizes_real_hosts(url):
    assert at.url_allowed(url, JOB, "greenhouse")[0] is True


def test_gmail_denied_in_browser_for_every_ats():
    for ats in ("workday", "greenhouse", "lever", ""):
        for url in ("https://mail.google.com/mail/u/0/", "https://mail.google.com/", "https://mail.google.com/mailer/x"):
            ok, why = at.url_allowed(url, JOB, ats)
            assert not ok and "Gmail connector" in why
    # even when the job itself is hosted on that host
    assert not at.url_allowed("https://mail.google.com/mail/u/0/", "https://mail.google.com/x", "workday")[0]


def test_allowed_domains_has_no_mail_entry_for_workday():
    assert not any("mail" in d for d in at.allowed_domains(JOB, "workday"))


def test_safe_key_has_no_collisions_and_is_short():
    a, b = at.safe_key("workday:acme:R_1"), at.safe_key("workday:acme:R1")
    assert a != b
    assert at.safe_key("x" * 500).__len__() <= 49 and at.safe_key("") .startswith("job_")
    assert at.safe_key("gh:123") == at.safe_key("gh:123")


def test_resolve_resume_must_be_pdf_inside_resumes_or_work(tmp_path):
    work = tmp_path / "work"
    ok = make_pdf(tmp_path / "resumes" / "a.pdf")
    assert at.resolve_resume(None, "resumes/a.pdf", False, work, tmp_path) == ok.resolve()
    inside_work = make_pdf(work / "base" / "b.pdf")
    assert at.resolve_resume(None, str(inside_work), False, work, tmp_path) == inside_work.resolve()
    outside = make_pdf(tmp_path / "other" / "c.pdf")
    for dry in (False, True):
        with pytest.raises(at.ToolError, match="must be inside"):
            at.resolve_resume(None, str(outside), dry, work, tmp_path)
        with pytest.raises(at.ToolError, match="must be inside"):
            at.resolve_resume(outside, "", dry, work, tmp_path)
    with pytest.raises(at.ToolError, match="must be inside"):
        at.resolve_resume(None, "resumes/../other/c.pdf", False, work, tmp_path)
    fixture = make_pdf(tmp_path / "tests" / "fixtures" / "f.pdf")
    assert at.resolve_resume(fixture, "", True, work, tmp_path) == fixture.resolve()
    with pytest.raises(at.ToolError, match="must be inside"):
        at.resolve_resume(fixture, "", False, work, tmp_path)  # tests/ only in dry mode
    txt = tmp_path / "resumes" / "a.txt"
    txt.write_text("x", encoding="utf-8")
    with pytest.raises(at.ToolError, match="not a .pdf"):
        at.resolve_resume(None, "resumes/a.txt", False, work, tmp_path)


def test_resolve_cover_suffix_and_location(tmp_path):
    work = tmp_path / "work"
    (work / "covers").mkdir(parents=True)
    for name in ("c.txt", "c.pdf", "c.docx"):
        (work / "covers" / name).write_text("x", encoding="utf-8")
    assert at.resolve_cover("work/covers/c.txt", tmp_path, work).name == "c.txt"
    assert at.resolve_cover("work/covers/c.pdf", tmp_path, work).name == "c.pdf"
    assert at.resolve_cover("", tmp_path, work) is None
    with pytest.raises(at.ToolError, match=r"\.pdf or \.txt"):
        at.resolve_cover("work/covers/c.docx", tmp_path, work)
    (tmp_path / "secret.txt").write_text("x", encoding="utf-8")
    with pytest.raises(at.ToolError, match="must be inside"):
        at.resolve_cover("secret.txt", tmp_path, work)
    with pytest.raises(at.ToolError, match="must be inside"):
        at.resolve_cover("work/../secret.txt", tmp_path, work)


def test_presubmit_truncation_keeps_checks_critical_and_generated():
    many = [{"question": f"q{i}", "answer": "a"} for i in range(60)]
    fields = [{"label": "Work authorization", "value": "Yes", "source": "profile"},
              {"label": "Salary expectation", "value": "100k", "source": "answer_bank"},
              {"label": "Why us", "value": "Because", "source": "generated"}]
    checks = {"pass": False, "problems": [f"p{i}" for i in range(5)], "warnings": ["w1"]}
    text = at.render_presubmit(at.validate_result(result(free_text=many, fields=fields)), checks)
    lines = text.splitlines()
    assert len(lines) <= 40 and lines[0] == "CHECKS: fail" and lines[-1].startswith("... ")
    assert all(f"problem: p{i}" in text for i in range(5)) and "warning: w1" in text
    assert "Work authorization: Yes" in text and "Salary expectation: 100k" in text and "! Why us: Because" in text
    assert text.index("CHECKS") < text.index("Work authorization: Yes") < text.index("! Why us") \
        < text.index("Free-text answers:")


def test_prepare_writes_current_json(tmp_path):
    make_pdf(tmp_path / "resumes" / "a.pdf")
    cf = claim_file(tmp_path)
    at.cmd_prepare(cf, tmp_path / "work", tmp_path, True, True)
    cur = json.loads((tmp_path / "work" / "apply" / "current.json").read_text(encoding="utf-8"))
    assert cur["dir"] == f"work/apply/{GH}" and cur["mode"] == "dry"
    assert Path(cur["resume"]).is_absolute() and cur["action_cap"] > 0 and cur["job_url"]


def test_check_url_accepts_the_job_dir_name(tmp_path, capsys):
    # the packet path shows the dir name; check-url must not hash it a second time
    make_pdf(tmp_path / "resumes" / "a.pdf")
    run(tmp_path, "prepare", str(claim_file(tmp_path)), "--allow-example", "--dry-run")
    capsys.readouterr()
    assert run(tmp_path, "check-url", GH, "https://boards.greenhouse.io/x") == 0
    assert capsys.readouterr().out.strip() == "allow"
