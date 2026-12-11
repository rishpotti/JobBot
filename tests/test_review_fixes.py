from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from test_outreach_tools import EXAMPLE, good, make_brief, validate  # noqa: F401
from test_sheet_cli import NOW, TARGETS, FakeSheet, fake_guard, job, ready

from jobbot import jobqueue as q
from jobbot.sinks import sheet as sink
from scripts import outreach_tools as ot


@pytest.fixture(autouse=True)
def _candidate(monkeypatch):
    monkeypatch.setattr(q, "now", lambda: NOW)
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(EXAMPLE))


# 1. empty descriptions are deferred, then skipped after 5 days
def test_export_new_defers_empty_description_then_skips_when_old(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("fresh", description="", scraped_at="2026-06-09T08:00:00Z"))
    sh.add("Jobs", **job("old", description="", scraped_at="2026-06-01T08:00:00Z", posted_at="2026-06-02"))
    res = q.export_new(sh, 60, tmp_path / "o.jsonl", False, targets=TARGETS, guard=fake_guard)
    assert res["deferred_no_text"] == 1 and res["exported"] == []
    jobs = sh.jobs()
    assert jobs["fresh"]["status"] == "new" and jobs["fresh"]["fit_notes"] == ""
    assert jobs["old"]["status"] == "skip" and "no posting text" in jobs["old"]["fit_notes"]


# 2. expiry
def _row(url, ats):
    return {"url": url, "ats": ats}


def test_ashby_expiry_parses_json_ids_and_unknown_is_not_expired():
    row = _row("https://jobs.ashbyhq.com/acme/AAAAAAAA-1111-2222-3333-444444444444", "ashby")
    live = json.dumps({"jobs": [{"id": "aaaaaaaa-1111-2222-3333-444444444444"}]})
    gone = json.dumps({"jobs": [{"id": "bbbbbbbb-1111-2222-3333-444444444444"}]})
    assert q.is_expired(row, fetch=lambda u: (200, u, live)) is False
    assert q.is_expired(row, fetch=lambda u: (200, u, gone)) is True
    assert q.is_expired(row, fetch=lambda u: (200, u, gone[:30])) is False  # truncated / unparseable
    assert q.is_expired(row, fetch=lambda u: (200, u, json.dumps({"jobs": []}))) is False
    assert q.is_expired(row, fetch=lambda u: (500, u, gone)) is False

    def boom(u):
        raise OSError("x")

    assert q.is_expired(row, fetch=boom) is False


def test_ashby_uses_full_body_fetcher():
    row = _row("https://jobs.ashbyhq.com/acme/cccccccc-1111-2222-3333-444444444444", "ashby")
    big = json.dumps({"jobs": [{"id": "x" * 10} for _ in range(30000)]
                      + [{"id": "cccccccc-1111-2222-3333-444444444444"}]})
    assert len(big) > q.HTTP_CAP
    assert q.is_expired(row, fetch=lambda u: (200, u, big[: q.HTTP_CAP]), fetch_full=lambda u: (200, u, big)) is False


def test_closed_text_only_visible_and_needs_phrase():
    row = _row("https://x.com/jobs/1", "workday")
    script = "<html><head><script>var m='no longer accepting applications'</script></head><body>Apply now</body></html>"
    assert q.is_expired(row, fetch=lambda u: (200, u, script)) is False
    shown = "<html><body><p>This position has been filled.</p></body></html>"
    assert q.is_expired(row, fetch=lambda u: (200, u, shown)) is True
    assert q.is_expired(row, fetch=lambda u: (200, u, "<p>Page not found</p>")) is False
    assert q.is_expired(row, fetch=lambda u: (404, u, "")) is True


# 3. reclaim: any work/apply/<key>/ file means a possible submit
def test_reclaim_holds_rows_with_possible_submit(tmp_path, monkeypatch):
    from scripts import rating_tools

    monkeypatch.setattr(rating_tools, "safe_key", lambda k: k)
    sh = FakeSheet()
    for key in ("sub", "wait", "plain", "dry", "packet"):
        notes = "founder note | claimed:2026-06-09T09:00:00Z:ab12cd34"  # 27h old
        sh.add("Jobs", **job(key, status="applying", apply_notes=notes))
    for key, status in (("sub", "applied"), ("wait", "awaiting_go"), ("dry", "dry_done")):
        (tmp_path / key).mkdir()
        (tmp_path / key / "result.json").write_text(json.dumps({"status": status}), encoding="utf-8")
    (tmp_path / "packet").mkdir()
    (tmp_path / "packet" / "packet.md").write_text("x", encoding="utf-8")
    assert sorted(q.reclaim(sh, False, work_dir=tmp_path)) == ["dry", "packet", "plain", "sub", "wait"]
    jobs = sh.jobs()
    for key in ("sub", "wait", "dry", "packet"):
        assert jobs[key]["status"] == "needs_human"
        assert jobs[key]["needs_human_reason"] == "possible submit before crash; check"
    assert jobs["plain"]["status"] == "ready"
    assert jobs["plain"]["apply_notes"].startswith("founder note | reclaimed:")


# 4. claim stamps
def test_claim_stamp_is_unique_and_preserves_notes_and_tags():
    sh = FakeSheet()
    ready(sh, "a", 0.9, apply_notes="founder: hi | manual:2026-06-09")
    q.claim(sh, None, False, targets=TARGETS)
    notes = sh.jobs()["a"]["apply_notes"]
    first, *rest = notes.split(" | ")
    assert first.startswith("claimed:2026-06-10T12:00:00Z:") and len(first.rsplit(":", 1)[1]) == 8
    assert rest == ["founder: hi", "manual:2026-06-09"]
    q.finish(sh, "a", "needs_human", "captcha", "", "", "later", False)
    assert sh.jobs()["a"]["apply_notes"] == "founder: hi | manual:2026-06-09 | later"
    ready(sh, "b", 0.5, apply_notes="keep me")
    q.claim(sh, None, False, targets=TARGETS)
    q.release(sh, "b", "", False)
    assert "keep me" in sh.jobs()["b"]["apply_notes"]


# 5. timezone and rate cap
def test_daily_cap_uses_local_date(monkeypatch):
    # 2026-06-11 02:00 UTC is still 2026-06-10 in New York
    monkeypatch.setattr(q, "now", lambda: datetime(2026, 6, 11, 2, 0, tzinfo=UTC))
    sh = FakeSheet()
    sh.add("Jobs", **job("x", status="applied", company="Z", applied_at="2026-06-10T10:00:00Z"))
    ready(sh, "a", 0.9)
    t = {**TARGETS, "apply_max_per_day": 1}
    assert q.claim(sh, None, False, targets=t) is None  # 10:00Z is 06:00 local, same local day as now
    assert q.claim(sh, None, False, targets={**t, "timezone": "Asia/Tokyo"})["job_key"] == "a"
    tag = q.reserve_manual(sh, True, targets=TARGETS)
    assert tag["already_today"] == 0


def test_manual_tag_uses_local_date(monkeypatch):
    monkeypatch.setattr(q, "now", lambda: datetime(2026, 6, 11, 2, 0, tzinfo=UTC))
    sh = FakeSheet()
    ready(sh, "a", 0.9)
    q.reserve_manual(sh, False, targets=TARGETS)
    assert sh.jobs()["a"]["apply_notes"] == "manual:2026-06-10"


def test_export_new_enforces_rate_cap_per_local_day(tmp_path):
    sh = FakeSheet()
    for i in range(2):
        sh.add("Jobs", **job(f"r{i}", status="rated", rated_at="2026-06-10T09:00:00Z"))
    sh.add("Jobs", **job("yesterday", status="rated", rated_at="2026-06-09T09:00:00Z"))
    for i in range(5):
        sh.add("Jobs", **job(f"n{i}"))
    out = tmp_path / "o.jsonl"
    t4 = {**TARGETS, "rate_max_per_day": 4}
    res = q.export_new(sh, 60, out, False, targets=t4, guard=fake_guard)
    assert len(res["exported"]) == 2 and res["export_limit"] == 2
    res = q.export_new(sh, 60, out, False, targets={**TARGETS, "rate_max_per_day": 2}, guard=fake_guard)
    assert res["exported"] == []


def test_import_ratings_stamps_rated_at(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("a"))
    f = tmp_path / "r.jsonl"
    f.write_text(json.dumps({"job_key": "a", "fit_score": 7}) + "\n", encoding="utf-8")
    q.import_ratings(sh, f, False, targets=TARGETS)
    assert sh.jobs()["a"]["rated_at"] == "2026-06-10T12:00:00Z"


def test_targets_timezone_default_and_validation(tmp_path, monkeypatch):
    from jobbot import candidate

    assert candidate.TARGET_DEFAULTS["timezone"] == "America/New_York"
    assert candidate.load_targets()["timezone"] == "America/New_York"
    (tmp_path / "targets.yaml").write_text("timezone: Mars/Base\n", encoding="utf-8")
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(tmp_path))
    with pytest.raises(candidate.CandidateError):
        candidate.load_targets()


# 7a. floats survive
def test_append_rows_keeps_floats_but_jobs_rows_still_round():
    sh = FakeSheet()
    q.append_rows(sh, "Outreach", [{"job_key": "k", "email_confidence": 0.83, "priority": 0.9}],
                  sink.OUTREACH_COLUMNS, False)
    row = sh.ws("Outreach").rows[1]
    assert row[sink.OUTREACH_COLUMNS.index("email_confidence")] == 0.83
    assert sink._cell_value(50.6) == 51 and sink._cell_value(0.83, keep_float=True) == 0.83


# 7b/c. follow-up draft id and weekend shifting on import
def test_followup_draft_id_separate_and_pending_excludes(tmp_path):
    sh = FakeSheet()
    sh.add("Outreach", job_key="k", name="Pat", status="sent", channel="email", email="p@a.com",
           gmail_draft_id="d1", draft_followup="Following up", follow_up_on="2026-06-01", email_subject="S")
    assert [d["kind"] for d in ot.pending_drafts(sh, NOW.date())] == ["followup"]
    q.outreach_mark(sh, "k", "Pat", followup_draft_id="f1")
    row = sh.ws("Outreach").rows[1]
    assert row[sink.OUTREACH_COLUMNS.index("gmail_draft_id")] == "d1"
    assert row[sink.OUTREACH_COLUMNS.index("followup_draft_id")] == "f1"
    assert ot.pending_drafts(sh, NOW.date()) == []


def test_outreach_import_follow_up_skips_weekend(tmp_path):
    sh = FakeSheet()
    f = tmp_path / "c.jsonl"
    f.write_text(json.dumps({"job_key": "k", "name": "Pat", "profile_url": "u", "status": "sent",
                             "sent_on": "2026-06-06"}) + "\n", encoding="utf-8")  # Sat -> +7 Sat -> Mon
    q.outreach_import(sh, f, False)
    assert sh.ws("Outreach").rows[1][sink.OUTREACH_COLUMNS.index("follow_up_on")] == "2026-06-15"


# 7d. validate: company domain and existing cap
def test_validate_email_domain_must_match_company(tmp_path, capsys):
    work = tmp_path / "work"
    make_brief(work)
    (work / "outreach" / "todo.json").write_text(
        json.dumps([{"job_key": "k1", "company": "Acme", "url": "https://acme.com/careers/1"}]), encoding="utf-8")
    assert validate(work, [good(email="pat@mail.acme.com")]) == 0
    capsys.readouterr()
    assert validate(work, [good(email="pat@gmail.com")]) == 2
    assert "email domain not company" in capsys.readouterr().err
    (work / "outreach" / "todo.json").write_text(
        json.dumps([{"job_key": "k1", "company": "Acme", "domain": "acme.io", "url": "https://boards.greenhouse.io/a/jobs/1"}]),
        encoding="utf-8")
    assert validate(work, [good(email="pat@acme.com")]) == 2
    assert ot.registrable("x.acme.co.uk") == "acme.co.uk" and ot.registrable("pat@acme.com") == "acme.com"


def test_validate_counts_existing_outreach_rows(tmp_path, capsys):
    work = tmp_path / "work"
    make_brief(work)
    sh = FakeSheet()
    sh.add("Outreach", job_key="old1", company="Acme", name="A", status="sent")
    sh.add("Outreach", job_key="old2", company="Acme", name="B", status="sent")
    f = work / "d.jsonl"
    f.write_text(json.dumps(good()) + "\n", encoding="utf-8")
    assert ot.main(["--work-dir", str(work), "validate", str(f), "--sheet"], sh=sh) == 2
    assert "already in the Outreach tab" in capsys.readouterr().err
    sh2 = FakeSheet()
    sh2.add("Outreach", job_key="old1", company="Acme", name="A", status="sent")
    assert ot.main(["--work-dir", str(work), "validate", str(f), "--sheet"], sh=sh2) == 0


def test_cli_finish_refuses_applied_without_force(capsys):
    from scripts import sheet as cli

    sh = FakeSheet()
    sh.add("Jobs", **job("a", status="applied"))
    assert cli.main(["finish", "a", "--status", "needs_human"], sh=sh) == 2
    assert cli.main(["finish", "a", "--status", "needs_human", "--force"], sh=sh) == 0
