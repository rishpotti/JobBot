from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import apply_tools as at

EXAMPLE = Path(__file__).resolve().parent.parent / "candidate.example"


@pytest.fixture(autouse=True)
def _candidate(monkeypatch):
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(EXAMPLE))


def run(tmp_path: Path, *argv: str) -> int:
    return at.main(["--work-dir", str(tmp_path / "work"), "--apps-dir", str(tmp_path / "applications"), *argv])


def make_eligible(tmp_path, ats="greenhouse", n=10, start=0):
    log = tmp_path / "work" / "apply" / "reviews.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as fh:
        for i in range(start, start + n):
            fh.write(json.dumps({"job_key": f"{ats}:{i}", "ats": ats, "mode": "live", "verdict": "go",
                                 "fields_total": 10, "fields_fixed": [], "critical_errors": [],
                                 "checks_pass": True}) + "\n")


def prepare(tmp_path, targets, **claim_kw):
    from jobbot import candidate

    (tmp_path / "resumes").mkdir(exist_ok=True)
    (tmp_path / "resumes" / "a.pdf").write_bytes(b"%PDF-1.4")
    claim = {"job_key": "gh:123", "url": "https://boards.greenhouse.io/acme/jobs/123", "ats": "greenhouse",
             "apply_channel": "ats", "resume_file": "resumes/a.pdf", "cover_letter_file": "", "fit_notes": "",
             "company": "Acme", "title": "ML Engineer", "region": "us", **claim_kw}
    cf = tmp_path / "claim.json"
    cf.write_text(json.dumps(claim), encoding="utf-8")
    profile = candidate.load_profile()
    profile["name"] = "Jo Real"
    rep = at.cmd_prepare(cf, tmp_path / "work", tmp_path, False, False,
                         loaders=(lambda: profile, lambda: "## Q\nA", lambda: targets))
    return rep, (tmp_path / "work" / "apply" / at.safe_key(claim["job_key"]) / "packet.md").read_text("utf-8")


def test_targets_defaults_have_action_cap_and_audit_rate():
    from jobbot import candidate
    from jobbot import jobqueue as q

    t = candidate.load_targets()
    assert t["action_cap"] == {"default": 40, "workday": 70} and t["audit_rate"] == 0.1
    assert q.DEFAULTS["action_cap"]["workday"] == 70 and q.DEFAULTS["audit_rate"] == 0.1


def test_prepare_writes_action_cap_per_ats(tmp_path):
    rep, text = prepare(tmp_path, {"action_cap": {"default": 33}})
    assert rep["action_cap"] == 33 and "- Action cap: 33" in text
    rep, text = prepare(tmp_path, {}, ats="workday", job_key="wd:1",
                        url="https://acme.wd5.myworkdayjobs.com/en-US/careers/job/x_R1")
    assert rep["action_cap"] == 70 and "- Action cap: 70" in text
    assert "- Workday tenant: acme (account: none)" in text


def test_workday_never_auto_submits_even_if_configured(tmp_path):
    rep, text = prepare(tmp_path, {"auto_submit_ats": ["workday", "greenhouse"]}, ats="workday", job_key="wd:2",
                        url="https://acme.wd5.myworkdayjobs.com/x")
    assert rep["auto_submit"] is False and "auto_submit: false" in text
    make_eligible(tmp_path, "workday")
    make_eligible(tmp_path, "greenhouse")
    rep, _ = prepare(tmp_path, {"auto_submit_ats": ["workday", "greenhouse"]})
    assert rep["auto_submit"] is True


def test_auto_submit_requires_scorecard_eligibility(tmp_path, capsys):
    rep, text = prepare(tmp_path, {"auto_submit_ats": ["greenhouse"]})
    assert rep["auto_submit"] is False and "auto_submit: false" in text
    assert "auto-submit not eligible yet for greenhouse" in capsys.readouterr().err
    make_eligible(tmp_path, "greenhouse", n=9)  # one short of min_n
    assert prepare(tmp_path, {"auto_submit_ats": ["greenhouse"]})[0]["auto_submit"] is False
    make_eligible(tmp_path, "greenhouse", n=1, start=9)
    assert prepare(tmp_path, {"auto_submit_ats": ["greenhouse"]})[0]["auto_submit"] is True


@pytest.mark.parametrize("url,tenant", [
    ("https://acme.wd5.myworkdayjobs.com/en-US/careers/job/x", "acme"),
    ("https://Globex.wd1.myworkdayjobs.com/x", "globex"),
    ("https://wd3.myworkdaysite.com/recruiting/Initech/External/job/1", "initech"),
    ("https://wd3.myworkdaysite.com/en-US/recruiting/initech/External", "initech"),
    ("https://myworkdayjobs.com/x", ""),
    ("https://example.com/acme", ""),
])
def test_workday_tenant(url, tenant):
    assert at.workday_tenant(url) == tenant


def test_workday_account_ledger(tmp_path, capsys):
    assert run(tmp_path, "workday-account", "acme") == 6
    assert capsys.readouterr().out.strip() == "none"
    assert run(tmp_path, "workday-account", "acme", "--created", "--dry-run") == 0
    assert not (tmp_path / "work" / "apply" / "workday_accounts.jsonl").exists()
    assert run(tmp_path, "workday-account", "acme", "--created") == 0
    assert run(tmp_path, "workday-account", "ACME", "--created") == 0  # idempotent
    lines = (tmp_path / "work" / "apply" / "workday_accounts.jsonl").read_text("utf-8").splitlines()
    assert len(lines) == 1 and set(json.loads(lines[0])) == {"tenant", "created_at"}
    capsys.readouterr()
    assert run(tmp_path, "workday-account", "acme") == 0
    assert capsys.readouterr().out.strip() == "exists"
    assert run(tmp_path, "workday-account", "bad tenant!") == 2
    _, text = prepare(tmp_path, {}, ats="workday", job_key="wd:3", url="https://acme.wd5.myworkdayjobs.com/x")
    assert "- Workday tenant: acme (account: exists)" in text


def test_check_uses_packet_action_cap(tmp_path):
    packet = tmp_path / "packet.md"
    packet.write_text("## Job\n- ATS: workday\n\n## Mode\n- Action cap: 70\n", encoding="utf-8")
    base = {"job_key": "k", "status": "needs_human", "reason": "x", "resume": "", "actions": 60}
    res = at.validate_result(base)
    assert not [p for p in at.run_checks(res, packet)["problems"] if "cap" in p]
    res = at.validate_result({**base, "actions": 71})
    assert any("cap of 70" in p for p in at.run_checks(res, packet)["problems"])
    packet.write_text("## Mode\n", encoding="utf-8")  # no cap line: fall back to 40
    res = at.validate_result({**base, "actions": 41})
    assert any("cap of 40" in p for p in at.run_checks(res, packet)["problems"])


def test_auto_submitted_validated_and_recorded():
    base = {"job_key": "k", "status": "applied", "confirmation": "ok", "company": "Acme", "title": "T"}
    assert at.validate_result(base)["auto_submitted"] is False
    assert at.validate_result({**base, "auto_submitted": True})["auto_submitted"] is True
    with pytest.raises(at.ToolError):
        at.validate_result({**base, "auto_submitted": "yes"})
    assert "- Auto-submitted: true" in at.render_record(at.validate_result({**base, "auto_submitted": True}))


def make_auto(tmp_path, n, ats="greenhouse", **kw):
    for i in range(n):
        d = tmp_path / "work" / "apply" / at.safe_key(f"k{i}")
        d.mkdir(parents=True, exist_ok=True)
        res = {"job_key": f"k{i}", "status": "applied", "confirmation": "ok", "ats": ats, "company": f"Co{i}",
               "title": "Eng", "auto_submitted": True, "actions": 10,
               "fields": [{"label": "Require sponsorship?", "value": "No", "source": "profile"},
                          {"label": "First name", "value": "Jo", "source": "profile"}],
               "free_text": [{"question": "Why us?", "answer": "Because."}], **kw}
        (d / "result.json").write_text(json.dumps(res), encoding="utf-8")


def test_audit_samples_deterministically_and_skips_reviewed(tmp_path, capsys):
    make_auto(tmp_path, 20)
    assert run(tmp_path, "audit", "--seed", "1") == 0  # default rate 0.1 from example targets -> 2 of 20
    first = capsys.readouterr().out
    assert "Sampled 2 of 20" in first and "Require sponsorship?" in first and "First name" not in first
    assert "Why us?" in first and "applications/k" in first
    audit = (tmp_path / "work" / "apply" / "audit.md").read_text("utf-8")
    run(tmp_path, "audit", "--seed", "1")
    assert capsys.readouterr().out == first
    assert audit.startswith("# Post-submit audit")
    picked = [ln.split(": ")[1] for ln in audit.splitlines() if ln.startswith("- Job key")]
    assert run(tmp_path, "review", picked[0], "--verdict", "go", "--post-submit") == 0
    capsys.readouterr()
    assert run(tmp_path, "audit", "--rate", "1") == 0
    assert "Sampled 19 of 19" in capsys.readouterr().out
    assert run(tmp_path, "audit", "--rate", "2") == 2


def test_audit_minimum_one_and_nothing_to_audit(tmp_path, capsys):
    assert run(tmp_path, "audit") == 0
    assert "Nothing to audit" in capsys.readouterr().out
    make_auto(tmp_path, 3)
    assert run(tmp_path, "audit", "--rate", "0.01", "--seed", "3") == 0
    assert "Sampled 1 of 3" in capsys.readouterr().out
    (tmp_path / "work" / "apply" / at.safe_key("k0") / "result.json").unlink()  # supervised results are never sampled
    make_auto(tmp_path, 1, auto_submitted=False)
    run(tmp_path, "audit", "--rate", "1")
    assert "of 2 auto" in capsys.readouterr().out


def test_scorecard_audit_columns_and_at_risk(tmp_path, capsys):
    make_auto(tmp_path, 3)
    run(tmp_path, "review", "k0", "--verdict", "fix", "--fixed", "a;b", "--critical", "Sponsorship", "--post-submit")
    run(tmp_path, "review", "k1", "--verdict", "go", "--post-submit")
    capsys.readouterr()
    card = at.scorecard(tmp_path / "work", 10, 0.95, ["greenhouse"])
    gh = card["ats"]["greenhouse"]
    assert gh["auto_submitted"] == 3 and gh["audited"] == 2 and gh["audit_wrong"] == 3 and gh["at_risk"] is True
    assert at.scorecard(tmp_path / "work", 10, 0.95, [])["ats"]["greenhouse"]["at_risk"] is False
    assert "AUTO-SUBMIT AT RISK" in at.render_scorecard(card)
    rec = json.loads((tmp_path / "work" / "apply" / "reviews.jsonl").read_text("utf-8").splitlines()[0])
    assert rec["post_submit"] is True and rec["auto_submitted"] is True
    assert run(tmp_path, "scorecard") == 0
    assert "AUTO-SUBMIT AT RISK" not in capsys.readouterr().out  # example targets have no auto_submit_ats
