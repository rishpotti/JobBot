"""Regression tests for the third review round: tailor backlog, reclaim, scorer attempts, stale work files, ntfy,
UTF-8 stdout, locks, backfill budget, local dates, header upgrades, run logging, dry claims, ready rows."""

from __future__ import annotations

import io
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_sheet_cli import NOW, TARGETS, FakeSheet, fake_guard, job, ready

from jobbot import config
from jobbot import jobqueue as q
from jobbot.sinks import sheet as sink
from scripts import backfill_text as bf
from scripts import dashboard as dash
from scripts import find_emails, notify, runlock
from scripts import rating_tools as rt
from scripts import sheet as cli

LOW_TAILOR = {**TARGETS, "min_fit_tailor": 6}  # these tests predate min_fit_tailor (default 8)

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(q, "now", lambda: NOW)


def rated(sh, key, fit=8, prio=0.7, notes="good fit | variant=ml", **kw):
    sh.add("Jobs", **job(key, status="rated", fit_score=fit, priority=prio, fit_notes=notes,
                         must_haves="Python; Kubernetes", nice_to_haves="Spark", missing_reqs="Rust", **kw))


# ── 1. tailor backlog ────────────────────────────────────────────────────────

def test_export_tailor_backlog_selects_and_reconstructs_fields(tmp_path):
    sh = FakeSheet()
    rated(sh, "a", fit=8, prio=0.6, notes="solid | variant=swe | pay_est=$150000")
    rated(sh, "b", fit=9, prio=0.9, hot="2026-06-10T10:00:00Z")
    rated(sh, "low", fit=5, prio=0.99)  # below min_fit_ready
    rated(sh, "dq", fit=8, notes="DQ: PhD | variant=ml")
    rated(sh, "done", fit=8, resume_file="resumes/x.pdf")
    sh.add("Jobs", **job("rdy", status="ready", fit_score=9, priority=0.99))
    out = tmp_path / "backlog.jsonl"
    res = q.export_tailor_backlog(sh, 10, out, False, targets=TARGETS, guard=fake_guard)
    recs = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]
    assert [r["job_key"] for r in recs] == ["b", "a"]  # by priority
    a = recs[1]
    assert a["best_variant"] == "swe" and a["fit"] == 8 and a["must_haves"] == ["Python", "Kubernetes"]
    assert a["nice_to_haves"] == ["Spark"] and a["missing"] == ["Rust"] and a["description"]
    assert res["candidates"] == 2
    q.export_tailor_backlog(sh, 10, out, True, targets=TARGETS, guard=fake_guard, hot_only=True)
    hot = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]
    assert [r["job_key"] for r in hot] == ["b"]
    assert len(q.export_tailor_backlog(sh, 1, out, False, targets=TARGETS, guard=fake_guard)["exported"]) == 1


def test_tailor_plan_merges_backlog_after_chunk_rows_and_caps(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    rt.write_jsonl(work / "to_rate.jsonl", [{"job_key": "c1", "company": "C1", "title": "ML", "description": "d"}])
    rt.write_jsonl(work / "ratings_full.jsonl", [{
        "job_key": "c1", "fit": 7, "must_haves": ["Python"], "nice_to_haves": [], "missing": [], "best_variant": "ml",
        "reason": "", "disqualifiers_confirmed": [], "company": "C1", "title": "ML", "disqualified": False,
        "priority": 0.2}])
    rt.write_jsonl(work / "backlog.jsonl", [
        {"job_key": "b1", "company": "B1", "title": "ML", "description": "d", "fit": 9, "must_haves": ["Python"],
         "nice_to_haves": [], "missing": [], "best_variant": "ml", "priority": 0.95},
        {"job_key": "b2", "company": "B2", "title": "ML", "description": "d", "fit": 9, "must_haves": ["Python"],
         "nice_to_haves": [], "missing": [], "best_variant": "ml", "priority": 0.5}])

    class R:
        def __call__(self, v, out_dir, work_dir):
            out_dir.mkdir(parents=True, exist_ok=True)
            p = out_dir / f"{v}.pdf"
            p.write_bytes(b"%PDF")
            return p

    res = rt.cmd_tailor_plan(work, 2, False, LOW_TAILOR, base_root=tmp_path, renderer=R(), text_fn=lambda p: "Python")
    plan = rt.read_jsonl(work / "tailor_plan.jsonl")
    assert [p["job_key"] for p in plan] == ["c1", "b1"]  # chunk rows first, then backlog by priority, capped at 2
    assert res["from_backlog"] == 1
    only = rt.cmd_tailor_plan(work, 5, False, LOW_TAILOR, base_root=tmp_path, renderer=R(), text_fn=lambda p: "Python",
                              only=["b2"])
    assert only["rows"] == 1 and rt.read_jsonl(work / "tailor_plan.jsonl")[0]["job_key"] == "b2"


def test_backlog_only_chunk_decides_collects_and_lists_notes(tmp_path):
    from jobbot import candidate

    os.environ[candidate.ENV_VAR] = str(REPO / "candidate.example")
    work = tmp_path / "work"
    work.mkdir()  # no to_rate.jsonl / ratings_full.jsonl at all
    rt.write_jsonl(work / "backlog.jsonl", [
        {"job_key": "b1", "company": "Acme", "title": "ML", "description": "Requirements: Python", "fit": 9,
         "must_haves": ["Python"], "nice_to_haves": [], "missing": [], "best_variant": "ml", "priority": 0.95,
         "apply_channel": "waas", "url": "https://x/b1"}])

    def render(v, out_dir, work_dir):
        out_dir.mkdir(parents=True, exist_ok=True)
        p = out_dir / f"{v}.pdf"
        p.write_bytes(b"%PDF")
        return p

    rt.cmd_tailor_plan(work, 5, False, TARGETS, base_root=tmp_path, renderer=render, text_fn=lambda p: "Python")
    res = rt.cmd_decide(work, work / "judgments.json", False, TARGETS, resumes_dir=tmp_path / "resumes",
                        profile=candidate.load_profile(), variants=candidate.load_variants(),
                        text_fn=lambda p: "Python")
    assert res["counts"] == {"as_is": 1}
    assert rt.cmd_collect(work)["ready"] == 1
    assert rt.cmd_notes_list(work, TARGETS)["founder_notes"] == 1  # apply_channel comes from the backlog row


def test_decide_unknown_plan_key_is_a_clear_tool_error(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    rt.write_jsonl(work / "tailor_plan.jsonl", [{"job_key": "ghost", "variant": "ml", "base_pdf": "x.pdf"}])
    rt.write_jsonl(work / "ratings_full.jsonl", [])
    with pytest.raises(rt.ToolError, match="ghost"):
        rt.cmd_decide(work, work / "judgments.json", True, TARGETS, resumes_dir=tmp_path, profile={}, variants={},
                      text_fn=lambda p: "")


# ── 3. scorer attempts ───────────────────────────────────────────────────────

def test_finalize_records_attempt_for_rows_the_scorer_dropped(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    rt.write_jsonl(work / "to_rate.jsonl", [{"job_key": "a", "company": "A", "title": "ML"},
                                            {"job_key": "b", "company": "B", "title": "ML"}])
    rt.write_jsonl(work / "ratings_pass1.jsonl", [{
        "job_key": "a", "fit": 8, "must_haves": [], "nice_to_haves": [], "disqualifiers_confirmed": [],
        "missing": [], "best_variant": "ml", "reason": "", "pay_estimate_usd": None}])
    res = rt.cmd_finalize(work, TARGETS)
    assert res["failed_attempts"] == 1 and res["rated"] == 1
    assert {"job_key": "b", "rate_attempt": True} in rt.read_jsonl(work / "ratings.jsonl")


def test_rate_attempts_accumulate_and_skip_after_three(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("bad"))
    f = tmp_path / "r.jsonl"
    f.write_text(json.dumps({"job_key": "bad", "rate_attempt": True}) + "\n", encoding="utf-8")
    for n in (1, 2, 3):
        res = q.import_ratings(sh, f, False, targets=TARGETS)
        assert res["failed_attempts"] == 1 and res["rejected"] == []
        assert sh.jobs()["bad"]["apply_notes"] == f"rate-attempt:{n}:2026-06-10"
        assert sh.jobs()["bad"]["status"] == "new"
    ex = q.export_new(sh, 60, tmp_path / "o.jsonl", False, targets=TARGETS, guard=fake_guard)
    assert ex["exported"] == [] and "scorer failed 3x" in sh.jobs()["bad"]["fit_notes"]
    assert sh.jobs()["bad"]["status"] == "skip"


def test_failed_attempts_today_count_toward_the_daily_cap(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("t1", apply_notes="rate-attempt:1:2026-06-10"))
    sh.add("Jobs", **job("t2"))
    ex = q.export_new(sh, 60, tmp_path / "o.jsonl", False, targets={**TARGETS, "rate_max_per_day": 2},
                      guard=fake_guard)
    assert ex["export_limit"] == 1 and len(ex["exported"]) == 1


# ── 4. stale work files ──────────────────────────────────────────────────────

def test_batches_and_reset_clear_stale_stage_files_but_keep_backlog(tmp_path):
    work = tmp_path / "work"
    (work / "plans").mkdir(parents=True)
    (work / "diffs").mkdir()
    (work / "diffs" / "x.txt").write_text("old")
    for name in rt.STAGE_FILES:
        (work / name).write_text("stale")
    rt.write_jsonl(work / "to_rate.jsonl", [{"job_key": "a", "company": "A", "title": "T"}])
    rt.write_jsonl(work / "backlog.jsonl", [{"job_key": "b"}])
    rt.cmd_batches(work, 10, loaders=(lambda: {"name": "Real"}, lambda: {}, lambda: {}, lambda: {}),
                   guide_text="g")
    assert all(not (work / n).exists() for n in rt.STAGE_FILES)
    assert not (work / "diffs").exists() and not (work / "plans").exists()
    assert (work / "backlog.jsonl").exists() and (work / "to_rate.jsonl").exists()
    rt.cmd_reset(work)
    assert not (work / "backlog.jsonl").exists() and not (work / "to_rate.jsonl").exists()


def test_importing_missing_notes_file_is_a_noop(tmp_path, capsys):
    sh = FakeSheet()
    assert cli.main(["import-ratings", str(tmp_path / "notes.jsonl")], sh=sh, ensure=lambda s: None) == 0
    assert "no notes to import" in capsys.readouterr().out


# ── 5. notify ────────────────────────────────────────────────────────────────

def hot(sh, key, **kw):
    sh.add("Jobs", **job(key, status="ready", hot="2026-06-10T10:00:00Z", fit_score=8, priority=0.5, **kw))


def test_notify_stamps_each_row_right_after_its_push(monkeypatch):
    sh = FakeSheet()
    for k in "abc":
        hot(sh, k)
    stamped = []
    pushes = []

    def fake_push(title, message, url=None, dry_run=False):
        if len(pushes) == 2:
            raise RuntimeError("crash mid-run")
        pushes.append(message)
        return True

    real = q.mark_notified
    monkeypatch.setattr(notify, "push", fake_push)

    def spy(sh_, keys, dry):
        stamped.append(list(keys))
        return real(sh_, keys, dry)

    monkeypatch.setattr(q, "mark_notified", spy)
    with pytest.raises(RuntimeError):
        notify.notify_hot(sh, False, max_pushes=5)
    assert len(stamped) == 2
    assert sum(1 for r in sh.jobs().values() if r["hot_notified"]) == 2  # nothing is re-pushed next run


def test_notify_caps_pushes_and_summarizes_the_rest(monkeypatch):
    sh = FakeSheet()
    for i in range(8):
        hot(sh, f"k{i}")
    sent = []
    monkeypatch.setattr(notify, "push", lambda t, m, url=None, dry_run=False: sent.append((t, m)) or True)
    res = notify.notify_hot(sh, False, max_pushes=5)
    assert len(sent) == 6 and sent[-1] == ("Hot jobs", "3 more hot jobs (see the dashboard)")
    assert res["pushed"] == 8 and res["summary_push"] is True
    assert all(r["hot_notified"] for r in sh.jobs().values())


def test_click_url_is_percent_encoded_and_headers_stay_latin1(monkeypatch):
    assert notify.click_url("https://x.test/jobs/caf\u00e9?a=b&c=d#frag") == "https://x.test/jobs/caf%C3%A9?a=b&c=d#frag"
    monkeypatch.setenv("NTFY_TOPIC", "secret-topic")
    seen = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=0):
        seen["headers"] = dict(req.header_items())
        seen["body"] = req.data
        return Resp()

    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)
    assert notify.push("Hot job \u2014 Caf\u00e9", "Caf\u00e9 \u2014 ML", "https://x.test/caf\u00e9")
    for v in seen["headers"].values():
        v.encode("latin-1")  # would raise on a raw non-latin-1 header
    assert "Caf\u00e9".encode() in seen["body"]


# ── 6. utf-8 stdout ──────────────────────────────────────────────────────────

def test_utf8_stdio_reconfigures_both_streams(monkeypatch):
    class Stream:
        calls = None

        def reconfigure(self, **kw):
            self.calls = kw

    out, err = Stream(), Stream()
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr("sys.stderr", err)
    config.utf8_stdio()
    assert out.calls == err.calls == {"encoding": "utf-8", "errors": "replace"}
    monkeypatch.setattr("sys.stdout", io.StringIO())  # no reconfigure: no crash
    config.utf8_stdio()


def test_scheduler_scripts_set_utf8_and_marker():
    for name in ("run_rating.ps1", "run_contacts.ps1"):
        text = (REPO / "scripts" / name).read_text(encoding="utf-8")
        for needle in ("$env:PYTHONUTF8 = '1'", "$env:PYTHONIOENCODING = 'utf-8'", "[Console]::OutputEncoding",
                       "$OutputEncoding", "$env:JOBBOT_SCHEDULED = '1'", "Enter-JobBotLock"):
            assert needle in text, (name, needle)
    rating = (REPO / "scripts" / "run_rating.ps1").read_text(encoding="utf-8")
    assert "RUN_STATUS: nothing_to_rate" in rating and "-match 'nothing to rate'" not in rating
    assert "export-tailor-backlog" in rating and "--max-minutes" in rating
    lock = (REPO / "scripts" / "runlock.ps1").read_text(encoding="utf-8")
    assert "'CreateNew'" in lock and "ToFileTimeUtc" in lock


# ── 7. locks, dashboard apply guard ──────────────────────────────────────────

def test_lock_is_live_needs_matching_pid_and_start_time(tmp_path):
    lock = tmp_path / "rating.lock"
    assert runlock.lock_is_live(lock) is False  # no file
    start = runlock.process_start(os.getpid())
    assert start is not None
    lock.write_text(f"{os.getpid()}|{start}", encoding="ascii")
    assert runlock.lock_is_live(lock) is True
    if os.name == "nt":  # FILETIME start times only exist on Windows
        lock.write_text(f"{os.getpid()}|{start + 10 * 10_000_000}", encoding="ascii")  # reused PID, other start
        assert runlock.lock_is_live(lock) is False
    lock.write_text("999999999|1", encoding="ascii")
    assert runlock.lock_is_live(lock) is False
    lock.write_text("garbage", encoding="ascii")
    assert runlock.lock_is_live(lock) is False


@pytest.fixture
def dash_env(tmp_path, monkeypatch):
    monkeypatch.setattr(dash.pause, "PAUSE_FILE", tmp_path / "PAUSE")
    monkeypatch.setattr(runlock, "LOCK_FILE", tmp_path / "rating.lock")
    monkeypatch.setattr(dash, "_is_windows", lambda: True)
    monkeypatch.setattr(dash.shutil, "which", lambda name: f"C:/bin/{name}.exe")
    return tmp_path


def test_dashboard_apply_refuses_when_paused_locked_or_already_running(dash_env, monkeypatch):
    state = dash.DashboardState(FakeSheet(), root=dash_env, log_path=dash_env / "log.jsonl")
    launched = []

    class Proc:
        alive = True

        def poll(self):
            return None if self.alive else 0

    proc = Proc()
    monkeypatch.setattr(dash.subprocess, "Popen", lambda *a, **k: launched.append(a) or proc)
    dash.pause.pause_on()
    with pytest.raises(dash.ActionError) as e:
        state._do_apply(2, False)
    assert e.value.status == 409 and "paused" in e.value.message
    dash.pause.pause_off()
    (dash_env / "rating.lock").write_text(f"{os.getpid()}|{runlock.process_start(os.getpid())}", encoding="ascii")
    with pytest.raises(dash.ActionError) as e:
        state._do_apply(2, False)
    assert e.value.status == 409 and "run is active" in e.value.message
    (dash_env / "rating.lock").unlink()
    assert state._do_apply(2, False) == {"started": True}
    with pytest.raises(dash.ActionError) as e:
        state._do_apply(2, False)  # the first session is still open
    assert e.value.status == 409 and "still running" in e.value.message
    proc.alive = False
    assert state._do_apply(2, False) == {"started": True} and len(launched) == 2


# ── 8. backfill budget, flush, JSON-LD company check ─────────────────────────

def test_backfill_flushes_every_batch_and_stops_on_time_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(bf, "_sleep", lambda s: None)
    monkeypatch.setattr(bf, "HOST_DELAY", 0)
    monkeypatch.setattr(bf, "FLUSH_EVERY", 2)
    flushes = []
    sh = FakeSheet()
    for i in range(5):
        sh.add("Jobs", **job(f"k{i}", url=f"https://h{i}.test/p", description=""))
    monkeypatch.setattr(bf, "fetch_one", lambda j, label: {**j, "description": "Real posting text " * 30})
    real_flush = q.Tab.flush

    def counting_flush(self, dry=False):
        flushes.append(len(self.updates))
        return real_flush(self, dry)

    monkeypatch.setattr(q.Tab, "flush", counting_flush)
    ticks = iter([0, 0, 0, 0, 100000, 100000])  # deadline, rows 1-3 in budget, then it is gone
    res = bf.run(sh, 10, False, targets=TARGETS, state_path=tmp_path / "s.json", max_minutes=1,
                 clock=lambda: next(ticks))
    assert res["out_of_time"] is True and res["attempted"] == 3
    assert sum(1 for r in sh.jobs().values() if r["description"]) == 3  # what was fetched is kept
    assert (tmp_path / "s.json").exists() and len(flushes) >= 2  # a mid-run flush plus the final one


def test_backfill_saves_progress_when_interrupted(tmp_path, monkeypatch):
    monkeypatch.setattr(bf, "_sleep", lambda s: None)
    monkeypatch.setattr(bf, "HOST_DELAY", 0)
    sh = FakeSheet()
    sh.add("Jobs", **job("one", url="https://a.test/p", description=""))
    sh.add("Jobs", **job("two", url="https://b.test/p", description=""))

    def fetch(j, label):
        if j["job_key"] == "two":
            raise KeyboardInterrupt
        return {**j, "description": "Real posting text " * 30}

    monkeypatch.setattr(bf, "fetch_one", fetch)
    with pytest.raises(KeyboardInterrupt):
        bf.run(sh, 10, False, targets=TARGETS, state_path=tmp_path / "s.json")
    assert sh.jobs()["one"]["description"]


def test_jsonld_posting_must_name_the_company(monkeypatch):
    def page(org):
        return ('<html><head><script type="application/ld+json">' + json.dumps({
            "@type": "JobPosting", "title": "ML Engineer", "description": "<p>" + "Build models. " * 40 + "</p>",
            "hiringOrganization": {"@type": "Organization", "name": org}}) + "</script></head><body></body></html>")

    class Resp:
        status_code = 200

        def __init__(self, text, url):
            self.text, self.url = text, url

    monkeypatch.setattr(bf, "http_get", lambda u, **k: Resp(page("Globex Inc"), u))
    row = {**job("1", company="Acme Robotics"), "url": "https://aggregator.test/job/1"}
    wrong = bf.fetch_generic(row, "aggregator.test")
    assert wrong is None or "Build models" not in str(wrong.get("description", ""))
    monkeypatch.setattr(bf, "http_get", lambda u, **k: Resp(page("Acme Robotics"), u))
    right = bf.fetch_generic(row, "aggregator.test")
    assert right and "Build models" in right["description"]


# ── 9. local dates ───────────────────────────────────────────────────────────

# 02:00Z on Dec 11 is 21:00 on Dec 10 in New York.
LATE = datetime(2026, 12, 11, 2, 0, tzinfo=UTC)


def test_date_only_values_are_local_midnight():
    ts = q.parse_ts("2026-12-11")
    assert ts == datetime(2026, 12, 11, 5, 0, tzinfo=UTC)  # NY midnight, not UTC midnight
    assert q.parse_ts("2026-12-11T10:00:00Z") == datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
    assert q.parse_ts("2026-06-11") == datetime(2026, 6, 11, 4, 0, tzinfo=UTC)  # DST


def test_within_hours_compares_local_dates_for_date_only_posted_at():
    # At 21:00 NY on Dec 10: a posting dated Dec 10 (today) and Dec 9 (yesterday) are fresh; Dec 8 is not.
    for posted, expected in (("2026-12-11", True), ("2026-12-10", True), ("2026-12-09", True), ("2026-12-08", False)):
        assert q.within_hours({"posted_at": posted}, 24, LATE) is expected, posted
    assert q.within_hours({"posted_at": "2026-12-08"}, 48, LATE) is True
    assert q.within_hours({"posted_at": "2026-12-07"}, 48, LATE) is False
    assert q.within_hours({"posted_at": "2026-12-10T10:00:00Z"}, 24, LATE) is True  # timestamps stay exact
    assert q.within_hours({"posted_at": "2026-12-09T01:00:00Z"}, 24, LATE) is False


def test_fresh_export_and_hot_use_local_dates_at_9pm_new_york(tmp_path, monkeypatch):
    monkeypatch.setattr(q, "now", lambda: LATE)
    sh = FakeSheet()
    sh.add("Jobs", **job("today", posted_at="2026-12-10", scraped_at="2026-12-10T20:00:00Z"))
    sh.add("Jobs", **job("yday", posted_at="2026-12-09", scraped_at="2026-12-09T20:00:00Z"))
    sh.add("Jobs", **job("old", posted_at="2026-12-07", scraped_at="2026-12-07T20:00:00Z"))
    ex = q.export_new(sh, 60, tmp_path / "o.jsonl", False, targets=TARGETS, guard=fake_guard, fresh_hours=24)
    assert {r["job_key"] for r in ex["exported"]} == {"today", "yday"}
    row = {"posted_at": "2026-12-09", "hot": ""}
    assert q._becomes_hot(row, 8, "rated", False, TARGETS) is True
    assert q._becomes_hot({"posted_at": "2026-12-07"}, 8, "rated", False, TARGETS) is False


def test_outreach_dates_use_new_york_local_date(monkeypatch):
    monkeypatch.setattr(q, "now", lambda: LATE)
    sh = FakeSheet()
    sh.add("Outreach", job_key="k", name="Pat", status="drafted")
    res = q.outreach_mark(sh, "k", "Pat", status="sent")
    assert res["changes"]["sent_on"] == "2026-12-10"  # not the UTC date 2026-12-11
    sh.add("Outreach", job_key="k2", name="Sam", status="sent", follow_up_on="2026-12-10")
    assert [r["job_key"] for r in q.followups(sh)] == ["k2"]  # due today in New York


def test_find_emails_credit_key_is_the_local_date(tmp_path):
    cache = tmp_path / "c.json"
    res = find_emails.lookup([], cache, {}, "", at=LATE, dry=True)
    assert res["credits_today"] == 0
    cache.write_text(json.dumps({"_credits": {"2026-12-10": 4, "2026-12-11": 9}}), encoding="utf-8")
    assert find_emails.stats(cache, at=LATE)["credits_today"] == 4


# ── 10. header upgrades ──────────────────────────────────────────────────────

def test_append_rows_adds_missing_columns_instead_of_dropping_fields():
    sh = FakeSheet()
    ws = sh.ws("Questions")
    ws.rows[0] = ["asked_at", "job_key", "question"]
    sh.add("Jobs", **job("k", status="applying"))
    q.add_question(sh, "k", "Why us?", "text", "", False)
    assert ws.rows[0][:3] == ["asked_at", "job_key", "question"]
    assert ws.rows[0][3:] == [c for c in sink.QUESTIONS_COLUMNS if c not in ws.rows[0][:3]]
    row = dict(zip(ws.rows[0], ws.rows[1], strict=False))
    assert row["question"] == "Why us?" and row["copied_to_bank"] == "FALSE" and row["field_type"] == "text"


def test_sheet_main_upgrades_headers_before_writes_only(tmp_path):
    sh = FakeSheet()
    calls = []
    sh.add("Jobs", **job("a", status="ready"))
    cli.main(["hot"], sh=sh, ensure=calls.append)
    cli.main(["export-new", "--dry-run", "--out", str(tmp_path / "x.jsonl")], sh=sh, ensure=calls.append)
    assert calls == []  # read-only and dry-run commands never touch the header
    cli.main(["not-interested", "a"], sh=sh, ensure=calls.append)
    assert calls == [sh]


# ── 11. run logging ──────────────────────────────────────────────────────────

def test_log_run_unless_scheduled(monkeypatch, capsys):
    sh = FakeSheet()
    args = ["log-run", "--status", "ok", "--note", "n", "--unless-scheduled"]
    monkeypatch.setenv("JOBBOT_SCHEDULED", "1")
    assert cli.main(args, sh=sh, ensure=lambda s: None) == 0
    assert len(sh.ws("Runs").rows) == 1  # header only
    monkeypatch.delenv("JOBBOT_SCHEDULED")
    cli.main(args, sh=sh, ensure=lambda s: None)
    assert len(sh.ws("Runs").rows) == 2


def test_skills_log_only_when_not_scheduled_and_use_the_marker():
    rate = (REPO / ".claude" / "skills" / "rate-jobs" / "SKILL.md").read_text(encoding="utf-8")
    assert rate.count("--unless-scheduled") == 2 and "RUN_STATUS: nothing_to_rate" in rate
    assert "sheet reclaim" not in rate.replace("Never run `reclaim`", "")
    assert "export-tailor-backlog" in rate
    contacts = (REPO / ".claude" / "skills" / "find-contacts" / "SKILL.md").read_text(encoding="utf-8")
    assert contacts.count("--unless-scheduled") == 2
    apply_ = (REPO / ".claude" / "skills" / "apply-batch" / "SKILL.md").read_text(encoding="utf-8")
    assert "reclaim" in apply_ and "--exclude" in apply_ and "session-start" in apply_
    start = (REPO / "scripts" / "apply_start.py").read_text(encoding="utf-8")
    assert "q.reclaim(" in start and "q.expire(" in start and "q.bank_sync(" in start


# ── 12. dry claim ────────────────────────────────────────────────────────────

def test_dry_claim_exclude_walks_down_the_queue():
    sh = FakeSheet()
    ready(sh, "a", 0.9)
    ready(sh, "b", 0.8)
    ready(sh, "c", 0.7)
    assert q.claim(sh, None, True, targets=TARGETS)["job_key"] == "a"
    assert q.claim(sh, None, True, targets=TARGETS)["job_key"] == "a"  # a dry claim writes nothing
    assert q.claim(sh, None, True, targets=TARGETS, exclude=["a"])["job_key"] == "b"
    assert q.claim(sh, None, True, targets=TARGETS, exclude=["a", "b", "c"]) is None
    assert cli.build_parser().parse_args(["claim", "--exclude", "a", "b"]).exclude == ["a", "b"]


# ── 13. finish clears the stale reason ───────────────────────────────────────

def test_finish_applied_clears_stale_needs_human_reason():
    sh = FakeSheet()
    sh.add("Jobs", **job("a", status="needs_human", needs_human_reason="captcha"))
    q.finish(sh, "a", "applied", "", "conf-1", "", "", False)
    row = sh.jobs()["a"]
    assert row["status"] == "applied" and row["needs_human_reason"] == ""
    sh.add("Jobs", **job("b", status="applying"))
    q.finish(sh, "b", "needs_human", "stuck", "", "", "", False)
    assert sh.jobs()["b"]["needs_human_reason"] == "stuck"


# ── 14. ready rows are never downgraded by import ────────────────────────────

def test_import_never_downgrades_a_ready_row(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("r", status="ready", fit_score=9, resume_file="resumes/r.pdf"))
    sh.add("Jobs", **job("n", status="new"))
    f = tmp_path / "r.jsonl"
    f.write_text("\n".join(json.dumps(x) for x in (
        {"job_key": "r", "status": "rated", "fit_score": 7},
        {"job_key": "r", "status": "skip", "fit_score": 0, "disqualified": True},
        {"job_key": "n", "status": "rated", "fit_score": 7},
        {"job_key": "r", "status": "ready", "tailor_decision": "as_is", "resume_file": "resumes/r.pdf"},
    )) + "\n", encoding="utf-8")
    res = q.import_ratings(sh, f, False, targets=TARGETS)
    assert [why for _, why in res["rejected"]] == ["row is ready; a rated/skip record cannot downgrade it"] * 2
    assert res["rated"] == 2  # the other records still import
    jobs = sh.jobs()
    assert jobs["r"]["status"] == "ready" and jobs["r"]["resume_file"] == "resumes/r.pdf"
    assert jobs["n"]["status"] == "rated"


def test_add_question_rejects_unknown_job_key():
    sh = FakeSheet()
    sh.add("Jobs", **job("workday:acme:R1", status="applying"))
    with pytest.raises(LookupError):
        q.add_question(sh, "workdayacmeR1", "Why us?", "text", "", False)  # the folder name, not the key
    assert cli.main(["add-question", "workdayacmeR1", "--question", "Why us?"], sh=sh) == 2
    assert cli.main(["add-question", "workday:acme:R1", "--question", "Why us?"], sh=sh) in (0, None)


def test_backlog_adds_outdated_resumes_after_untailored_rows(tmp_path):
    import os

    res_dir = tmp_path / "resumes"
    res_dir.mkdir()
    old, new = res_dir / "old.pdf", res_dir / "new.pdf"
    old.write_bytes(b"%PDF")
    new.write_bytes(b"%PDF")
    os.utime(old, (1000, 1000))
    os.utime(new, (3000, 3000))
    sh = FakeSheet()
    rated(sh, "fresh", fit=7, prio=0.1)
    sh.add("Jobs", **job("stale", status="ready", fit_score=9, priority=0.99, resume_file="resumes/old.pdf"))
    sh.add("Jobs", **job("man", status="manual", fit_score=8, priority=0.5, resume_file="resumes/old.pdf"))
    sh.add("Jobs", **job("gone", status="ready", fit_score=8, priority=0.4, resume_file="resumes/missing.pdf"))
    sh.add("Jobs", **job("ok", status="ready", fit_score=9, priority=0.9, resume_file="resumes/new.pdf"))
    sh.add("Jobs", **job("appl", status="applied", fit_score=9, priority=0.9, resume_file="resumes/old.pdf"))
    out = tmp_path / "backlog.jsonl"
    kw = {"targets": LOW_TAILOR, "guard": fake_guard, "sources_mtime": 2000.0, "root": tmp_path}
    q.export_tailor_backlog(sh, 10, out, False, **kw)
    keys = [json.loads(x)["job_key"] for x in out.read_text(encoding="utf-8").splitlines()]
    assert keys == ["fresh", "stale", "man", "gone"]  # never-tailored first, then outdated by priority
    q.export_tailor_backlog(sh, 10, out, False, include_stale=False, **kw)
    assert [json.loads(x)["job_key"] for x in out.read_text(encoding="utf-8").splitlines()] == ["fresh"]
    q.export_tailor_backlog(sh, 10, out, False, job_keys=["man", "ok"], **kw)
    assert [json.loads(x)["job_key"] for x in out.read_text(encoding="utf-8").splitlines()] == ["man"]
    q.export_tailor_backlog(sh, 10, out, False, job_keys=["man", "ok", "appl"], force=True, **kw)  # Re-tailor button
    assert [json.loads(x)["job_key"] for x in out.read_text(encoding="utf-8").splitlines()] == ["ok", "man"]
    q.export_tailor_backlog(sh, 10, out, False, force=True, **kw)  # force without job_keys changes nothing
    assert "ok" not in [json.loads(x)["job_key"] for x in out.read_text(encoding="utf-8").splitlines()]
    assert q.resume_is_stale({"resume_file": "resumes/old.pdf"}, 2000.0, tmp_path)
    assert not q.resume_is_stale({"resume_file": "resumes/new.pdf"}, 2000.0, tmp_path)
    assert not q.resume_is_stale({"resume_file": ""}, 2000.0, tmp_path)


def test_retailored_manual_row_stays_manual(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("man", status="manual", fit_score=8, apply_notes="manual:user", resume_file="resumes/a.pdf"))
    f = tmp_path / "ready.jsonl"
    f.write_text(json.dumps({"job_key": "man", "status": "ready", "tailor_decision": "swap", "coverage": "9/10",
                             "missing_reqs": [], "resume_file": "resumes/b.pdf", "cover_letter_file": ""}) + "\n",
                 encoding="utf-8")
    res = q.import_ratings(sh, f, False, targets=TARGETS)
    assert res["rated"] == 1 and not res["rejected"]
    row = sh.jobs()["man"]
    assert row["status"] == "manual" and row["resume_file"] == "resumes/b.pdf"


def test_profile_resume_fields_make_resumes_outdated_but_form_answers_do_not(tmp_path):
    import os

    from jobbot import jobqueue as jq

    cand = tmp_path / "cand"
    cand.mkdir()
    (cand / "resume_master.yaml").write_text("a: 1\n", encoding="utf-8")
    os.utime(cand / "resume_master.yaml", (1000, 1000))
    prof = cand / "profile.yaml"

    def write(text, t):
        prof.write_text(text, encoding="utf-8")
        os.utime(prof, (t, t))

    write("name: A\nresume_header: {links: [{label: LinkedIn, url: old}]}\nhow_heard: x\n", 2000)
    assert jq.resume_sources_mtime(cand) == 1000  # first call only records the fingerprint
    write("name: A\nresume_header: {links: [{label: LinkedIn, url: old}]}\nhow_heard: y\n", 3000)
    assert jq.resume_sources_mtime(cand) == 1000  # a form answer changed: resumes stay current
    write("name: A\nresume_header: {links: [{label: LinkedIn, url: new}]}\nhow_heard: y\n", 4000)
    assert jq.resume_sources_mtime(cand) == 4000  # the header changed: resumes older than this are outdated
    write("name: A\nresume_header: {links: [{label: LinkedIn, url: new}]}\nhow_heard: z\n", 5000)
    assert jq.resume_sources_mtime(cand) == 4000  # the header change keeps its time
