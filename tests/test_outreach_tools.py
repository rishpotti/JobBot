from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from test_sheet_cli import NOW, FakeSheet, job

from jobbot import jobqueue as q
from scripts import outreach_tools as ot
from scripts import sheet as cli

EXAMPLE = Path(__file__).resolve().parent.parent / "candidate.example"
TODAY = date(2026, 6, 10)


@pytest.fixture(autouse=True)
def _candidate(monkeypatch):
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(EXAMPLE))


def write_todo(work: Path, rows):
    work.mkdir(parents=True, exist_ok=True)
    (work / "outreach_todo.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def make_brief(work: Path):
    todo = [{"job_key": "k1", "company": "Acme", "title": "ML Engineer R1234", "priority": 0.9}]
    write_todo(work, todo)
    assert ot.main(["--work-dir", str(work), "todo", "--allow-example", "--dry-run"]) == 0
    return work / "outreach" / "brief.md"


def good(**kw):
    return {"job_key": "k1", "company": "Acme", "name": "Pat Lee", "role": "ML Engineer R1234",
            "profile_url": "https://www.linkedin.com/in/pat-lee", "tie": "Both Example State University",
            "email": "pat@acme.com", "email_confidence": 90, "email_source": "pattern-cache", "priority": 0.9,
            "email_subject": "Example State alum, ML Engineer R1234", "draft_note": "Hi Pat, short note.",
            "linkedin_message": "Hi Pat", "connection_note": "", "draft_followup": "Following up.", **kw}


def validate(work, rows, *extra):
    f = work / "drafts.jsonl"
    f.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return ot.main(["--work-dir", str(work), "validate", str(f), *extra])


def test_todo_picks_top_companies_and_refuses_example(tmp_path, capsys):
    work = tmp_path / "work"
    rows = [{"job_key": f"k{i}", "company": f"Co{i}", "title": "Eng", "priority": 0.7 + i / 100} for i in range(7)]
    rows += [{"job_key": "dup", "company": "co6", "title": "Eng", "priority": 0.1},
             {"job_key": "full", "company": "Full", "title": "Eng", "priority": 0.99, "outreach_count": 2}]
    write_todo(work, rows)
    assert ot.main(["--work-dir", str(work), "todo"]) == 2
    assert "example" in capsys.readouterr().err
    assert ot.main(["--work-dir", str(work), "todo", "--allow-example"]) == 2  # needs --dry-run
    assert ot.main(["--work-dir", str(work), "todo", "--allow-example", "--dry-run"]) == 0
    todo = json.loads((work / "outreach" / "todo.json").read_text("utf-8"))
    assert [t["job_key"] for t in todo] == ["k6", "k5", "k4", "k3", "k2"]
    brief = (work / "outreach" / "brief.md").read_text("utf-8")
    assert "Alex Example" in brief and "Example State University" in brief and "Trained a gradient-boosted" in brief
    assert "## Guide" in brief and "Plain, polite" in brief
    assert ot.brief_schools(brief) == ["Example State University"]
    assert ot.main(["--work-dir", str(work), "todo", "--allow-example", "--dry-run", "--max-companies", "2"]) == 0
    assert len(json.loads((work / "outreach" / "todo.json").read_text("utf-8"))) == 2


def test_validate_accepts_good_row_and_writes_valid_file(tmp_path):
    work = tmp_path / "work"
    make_brief(work)
    assert validate(work, [good(), good(name="Sam Roe", email="", profile_url="https://uk.linkedin.com/in/sam")]) == 0
    rows = [json.loads(x) for x in (work / "outreach" / "drafts.valid.jsonl").read_text("utf-8").splitlines()]
    assert [r["channel"] for r in rows] == ["email", "linkedin"]
    assert rows[0]["drafted_on"] == q.local_date(q.now()).isoformat()


@pytest.mark.parametrize("change,needle", [
    ({"name": ""}, "needs a name"),
    ({"profile_url": "https://evil.com/in/x", "email": ""}, "linkedin.com/in"),
    ({"profile_url": "https://linkedin.com/company/acme"}, "linkedin.com/in"),
    ({"tie": "Both at Hogwarts"}, "tie must mention"),
    ({"draft_note": "word " * 91}, "91 words"),
    ({"draft_note": "see https://a.com and https://b.com"}, "more than one link"),
    ({"linkedin_message": "x" * 301}, "301 chars"),
    ({"connection_note": "x" * 201}, "201 chars"),
    ({"draft_followup": "w " * 61}, "61 words"),
    ({"draft_note": "I grew sales 400% last year"}, "not in the brief: 400"),
    ({"email": "bad"}, "valid address"),
])
def test_validate_rejects(tmp_path, capsys, change, needle):
    work = tmp_path / "work"
    make_brief(work)
    assert validate(work, [good(**change)]) == 2
    assert needle in capsys.readouterr().err
    assert (work / "outreach" / "drafts.valid.jsonl").read_text("utf-8") == ""


def test_validate_allows_brief_and_role_numbers(tmp_path):
    work = tmp_path / "work"
    make_brief(work)  # proof point mentions 2M and 12%; role mentions R1234
    note = "Hi Pat, I trained a churn model on 2M records and lifted recall 12% for R1234."
    assert validate(work, [good(draft_note=note)]) == 0


def test_validate_company_limits_and_monthly_note_cap(tmp_path, capsys):
    work = tmp_path / "work"
    make_brief(work)
    three = [good(name=f"P{i} Lee") for i in range(3)]
    assert validate(work, three) == 2 and "more than 2 contacts" in capsys.readouterr().err
    notes = [good(company=f"Co{i}", name=f"P{i} Lee", connection_note="Hi", priority=i / 10) for i in range(5)]
    assert validate(work, notes) == 2 and "monthly cap" in capsys.readouterr().err
    valid = (work / "outreach" / "drafts.valid.jsonl").read_text("utf-8").splitlines()
    kept = [json.loads(x)["priority"] for x in valid]
    assert sorted(kept) == [0.2, 0.3, 0.4]  # top three by priority keep their note
    assert validate(work, notes[:2], "--month-used", "2") == 2
    six = [good(company=f"Co{i}", name=f"P{i} Lee") for i in range(6)]
    assert validate(work, six) == 2 and "more than 5 companies" in capsys.readouterr().err


def test_validate_sheet_month_count_and_applied_claim(tmp_path, capsys):
    work = tmp_path / "work"
    make_brief(work)
    sh = FakeSheet()
    sh.add("Jobs", **job("k1", status="ready"))
    for i in range(3):
        sh.add("Outreach", job_key="x", name=f"N{i}", connection_note="hi", drafted_on="2026-06-02")
    sh.add("Outreach", job_key="x", name="Old", connection_note="hi", drafted_on="2026-05-30")
    f = work / "d.jsonl"
    f.write_text(json.dumps(good(connection_note="Hi")) + "\n", encoding="utf-8")
    rep = ot.cmd_validate(f, work, sh=sh, today=TODAY)
    assert "monthly cap" in rep["problems"][1][0]
    f.write_text(json.dumps(good(draft_note="Hi Pat, I applied last week.")) + "\n", encoding="utf-8")
    assert "applied" in ot.cmd_validate(f, work, sh=sh, today=TODAY)["problems"][1][0]
    assert ot.cmd_validate(f, work, sh=None, today=TODAY)["problems"] == {}  # status unknown: check skipped
    sh2 = FakeSheet()
    sh2.add("Jobs", **job("k1", status="applied"))
    assert ot.cmd_validate(f, work, sh=sh2, today=TODAY)["problems"] == {}


def test_pending_drafts_initial_and_followups(tmp_path, capsys):
    sh = FakeSheet()
    sh.add("Outreach", job_key="a", name="Pat", channel="email", email="p@a.com", status="drafted",
           email_subject="Hello", draft_note="body")
    sh.add("Outreach", job_key="b", name="Done", channel="email", email="d@a.com", status="drafted",
           gmail_draft_id="r1", draft_note="x")
    sh.add("Outreach", job_key="c", name="Li", channel="linkedin", status="drafted", draft_note="x")
    sh.add("Outreach", job_key="d", name="Due", channel="email", email="u@a.com", status="sent",
           follow_up_on="2026-06-09", email_subject="Hello", draft_followup="nudge")
    sh.add("Outreach", job_key="e", name="Soon", channel="email", email="s@a.com", status="sent",
           follow_up_on="2099-01-01", draft_followup="nudge")
    sh.add("Outreach", job_key="f", name="Drafted", channel="email", email="f@a.com", status="followup_drafted",
           follow_up_on="2026-06-09", draft_followup="nudge")
    items = ot.pending_drafts(sh, TODAY)
    assert [(i["name"], i["kind"]) for i in items] == [("Pat", "initial"), ("Due", "followup")]
    assert items[0]["subject"] == "Hello" and items[1]["subject"] == "Re: Hello" and items[1]["body"] == "nudge"
    out = tmp_path / "g.json"
    assert ot.main(["--work-dir", str(tmp_path), "pending-drafts", "--out", str(out)], sh=sh) == 0
    assert isinstance(json.loads(out.read_text("utf-8")), list)


# ── outreach-mark and export ─────────────────────────────────────────────────

def test_outreach_columns_appended_at_end():
    from jobbot.sinks import sheet as sink

    assert sink.OUTREACH_COLUMNS[-7:] == ["priority", "email_subject", "linkedin_message", "connection_note",
                                          "gmail_draft_id", "drafted_on", "followup_draft_id"]
    assert sink.OUTREACH_COLUMNS[:2] == ["job_key", "company"] and "follow_up_on" in sink.OUTREACH_COLUMNS[:15]


def test_import_maps_new_columns_by_live_header():
    sh = FakeSheet()
    ws = sh.ws("Outreach")
    ws.rows[0] = ["name", "job_key", "gmail_draft_id", "status", "email_subject"]  # reordered live header
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "x.jsonl"
        f.write_text(json.dumps({"job_key": "k", "name": "Pat", "profile_url": "u", "email_subject": "S"}) + "\n")
        assert q.outreach_import(sh, f, False)["added"] == 1
    assert ws.rows[1][:5] == ["Pat", "k", "", "drafted", "S"]
    assert "linkedin_message" in ws.rows[0][5:]  # columns the live header lacked are added at the end, not dropped
    assert ws.rows[0][:5] == ["name", "job_key", "gmail_draft_id", "status", "email_subject"]


def test_outreach_mark_sent_sets_follow_up_skipping_weekend():
    sh = FakeSheet()
    sh.add("Outreach", job_key="k", name="Pat", status="drafted")
    res = q.outreach_mark(sh, "k", "pat", gmail_draft_id="d1")
    assert res["changes"] == {"gmail_draft_id": "d1"}
    res = q.outreach_mark(sh, "k", "Pat", status="sent", today=NOW.date())  # NOW = Wed 2026-06-10 -> +7 = Wed 06-17
    assert res["changes"] == {"sent_on": "2026-06-10", "status": "sent", "follow_up_on": "2026-06-17"}
    q.outreach_mark(sh, "k", "Pat", status="sent", sent_on="2026-06-05")  # Fri -> Fri 06-12
    assert sh.ws("Outreach").rows[1][sink_col("follow_up_on")] == "2026-06-12"
    q.outreach_mark(sh, "k", "Pat", status="sent", sent_on="2026-06-06")  # Sat -> Sat 06-13 -> Mon 06-15
    assert sh.ws("Outreach").rows[1][sink_col("follow_up_on")] == "2026-06-15"
    q.outreach_mark(sh, "k", "Pat", status="replied")
    assert sh.ws("Outreach").rows[1][sink_col("follow_up_on")] == ""
    assert sh.ws("Outreach").rows[1][sink_col("gmail_draft_id")] == "d1"


def sink_col(name):
    from jobbot.sinks import sheet as sink

    return sink.OUTREACH_COLUMNS.index(name)


def test_outreach_mark_cli_errors_dry_run_and_followups_exclude_followup_drafted(capsys):
    sh = FakeSheet()
    sh.add("Outreach", job_key="k", name="Pat", status="sent", follow_up_on="2026-06-01", channel="email")
    assert cli.main(["outreach-mark", "k", "Pat", "--status", "followup_drafted", "--dry-run"], sh=sh) == 0
    assert sh.ws("Outreach").rows[1][sink_col("status")] == "sent"  # dry run wrote nothing
    assert len(q.followups(sh, NOW.date())) == 1
    assert cli.main(["outreach-mark", "k", "Pat", "--status", "followup_drafted"], sh=sh) == 0
    assert q.followups(sh, NOW.date()) == []
    capsys.readouterr()
    assert cli.main(["outreach-mark", "k", "Nobody", "--status", "sent"], sh=sh) == 2
    assert cli.main(["outreach-mark", "k", "Pat", "--sent-on", "garbage"], sh=sh) == 2


def test_outreach_export_includes_company_counts_and_writes_in_dry_run(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("hi", status="ready", priority=0.8, company="Acme"))
    sh.add("Outreach", job_key="old", company="Acme", name="X", status="sent")
    out = tmp_path / "t.jsonl"
    todo = q.outreach_export(sh, out, True, targets=q.DEFAULTS)
    assert todo[0]["outreach_count"] == 1 and out.is_file()
