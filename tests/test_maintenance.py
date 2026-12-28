"""Phase 3c M: scripts.maintenance (orchestration with fakes, lease use, the lean Jobs view against Postgres), the
runlock lease helpers, the workflow file and run_rating.ps1's skip logic. No network."""

from __future__ import annotations

import re
from pathlib import Path

import psycopg
import pytest
from pgutil import add_auth_user, scraper_dsn

from scripts import maintenance, runlock

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "4242")
    monkeypatch.setattr("jobbot.config.load_env", lambda *a, **k: None)


class FakeLease:
    def __init__(self, free=True):
        self.free, self.taken, self.released = free, [], []

    def install(self, monkeypatch):
        monkeypatch.setattr(runlock, "take_lease", lambda holder, minutes=0, **k: self.taken.append((holder, minutes))
                            or self.free)
        monkeypatch.setattr(runlock, "release_lease", lambda holder, **k: self.released.append(holder))


def fake_runners(calls, fail=()):
    def make(name):
        def run(sh, dry, minutes):
            calls.append((name, dry))
            if name in fail:
                raise RuntimeError("boom")
            return f"{name} done\nmore"
        return run
    return {n: make(n) for n in maintenance.STEPS}


@pytest.fixture
def pg_mode(monkeypatch):
    monkeypatch.setenv("JOBBOT_STORE_JOBS", "pg")
    recorded = []
    monkeypatch.setattr(
        maintenance, "record",
        lambda status, note, dur, append=None, mode=maintenance.MODE: recorded.append((status, note, mode)))
    return recorded


def test_skips_when_not_pg(monkeypatch, capsys):
    calls = []
    assert maintenance.main([], runners=fake_runners(calls)) == 0
    assert calls == [] and "not pg" in capsys.readouterr().out


def test_runs_steps_in_order_under_lease(monkeypatch, pg_mode):
    fl = FakeLease()
    fl.install(monkeypatch)
    calls = []
    assert maintenance.main(["--only", "archive,backfill"], sheet_factory=lambda: object(),
                            runners=fake_runners(calls)) == 0
    assert calls == [("backfill", False), ("archive", False)]
    assert fl.taken == [("actions:4242", maintenance.LEASE_MINUTES)] and fl.released == ["actions:4242"]
    assert pg_mode == [("ok", "backfill: backfill done; archive: archive done", "maintenance-partial")]


def test_busy_lease_skips_with_exit_zero(monkeypatch, pg_mode, capsys):
    fl = FakeLease(free=False)
    fl.install(monkeypatch)
    calls = []
    assert maintenance.main([], runners=fake_runners(calls)) == 0
    assert calls == [] and fl.released == [] and pg_mode == []
    assert "busy" in capsys.readouterr().out


def test_failed_step_continues_exits_nonzero_and_records_error(monkeypatch, pg_mode):
    fl = FakeLease()
    fl.install(monkeypatch)
    calls = []
    rc = maintenance.main([], sheet_factory=lambda: object(), runners=fake_runners(calls, fail={"links"}))
    assert rc == 1
    assert [c[0] for c in calls] == list(maintenance.STEPS)       # the rest still ran
    assert fl.released == ["actions:4242"]                         # and the lease was released
    assert pg_mode[0][0] == "error" and "links: FAILED RuntimeError" in pg_mode[0][1]
    assert pg_mode[0][2] == "maintenance-partial"                  # links failed: the laptop must not skip it


def test_record_mode_is_maintenance_only_when_backfill_and_links_ran_ok(monkeypatch, pg_mode):
    assert maintenance.record_mode(list(maintenance.STEPS), []) == "maintenance"
    assert maintenance.record_mode(["backfill", "links"], []) == "maintenance"
    assert maintenance.record_mode(["archive"], []) == "maintenance-partial"
    assert maintenance.record_mode(["backfill", "archive"], []) == "maintenance-partial"
    assert maintenance.record_mode(list(maintenance.STEPS), ["backfill"]) == "maintenance-partial"
    assert maintenance.record_mode(list(maintenance.STEPS), ["archive"]) == "maintenance"
    fl = FakeLease()
    fl.install(monkeypatch)
    assert maintenance.main([], sheet_factory=lambda: object(), runners=fake_runners([])) == 0
    assert pg_mode[0][2] == "maintenance"


def test_dry_run_takes_no_lease_and_records_nothing(monkeypatch, pg_mode):
    fl = FakeLease()
    fl.install(monkeypatch)
    calls = []
    assert maintenance.main(["--dry-run"], sheet_factory=lambda: object(), runners=fake_runners(calls)) == 0
    assert all(dry for _, dry in calls) and len(calls) == 4
    assert fl.taken == [] and fl.released == [] and pg_mode == []


def test_bad_only_is_a_usage_error(monkeypatch, pg_mode):
    assert maintenance.main(["--only", "nope"]) == 2


def test_recent_ok_query_and_cli(monkeypatch, capsys):
    seen = []
    assert maintenance.recent_ok(6, run=lambda sql, params=(): seen.append(params) or [{"ok": 1}])
    assert seen[0][0] == "maintenance"
    assert not maintenance.recent_ok(6, run=lambda sql, params=(): [])
    monkeypatch.setenv("JOBBOT_STORE_JOBS", "pg")
    monkeypatch.setattr(maintenance, "recent_ok", lambda hours: hours == 3)
    assert maintenance.main(["recent", "--hours", "3"]) == 0
    assert maintenance.main(["recent"]) == 1
    monkeypatch.setenv("JOBBOT_STORE_JOBS", "")
    assert maintenance.main(["recent", "--hours", "3"]) == 1       # Sheet backend: never "recent"
    assert "none" in capsys.readouterr().out


def test_reprioritize_is_skipped_without_targets(monkeypatch, tmp_path):
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(tmp_path))
    assert "skipped" in maintenance.step_reprioritize(object(), False, 1)


# ── runlock lease helpers ──────────────────────────────────────────────────────────────────────────────────────────

def test_take_and_release_lease_use_the_sql_functions():
    sql = []
    assert runlock.take_lease("h", 30, run=lambda s, p=(): sql.append((s, p)) or [{"ok": True}])
    assert sql[0][1] == ("jobs-writer", "h", 30) and "take_lease" in sql[0][0]
    assert not runlock.take_lease("h", 30, run=lambda s, p=(): [{"ok": False}])
    runlock.release_lease("h", run=lambda s, p=(): sql.append((s, p)) or [])
    assert sql[-1][1] == ("jobs-writer", "h")


def test_release_never_raises(capsys):
    def boom(*a):
        raise RuntimeError("db down")
    runlock.release_lease("h", run=boom)
    assert "could not release" in capsys.readouterr().err


def test_lease_cli_sheet_backend_is_a_noop(monkeypatch, capsys):
    monkeypatch.setattr("jobbot.config.load_env", lambda *a, **k: None)
    assert runlock.main(["lease-take", "--holder", "laptop:x:1"]) == 0
    assert "not needed" in capsys.readouterr().out
    assert runlock.main(["lease-release", "--holder", "laptop:x:1"]) == 0


def test_lease_cli_busy_exit_code_and_outage(monkeypatch, capsys):
    monkeypatch.setenv("JOBBOT_STORE_JOBS", "pg")
    monkeypatch.setattr(runlock, "take_lease", lambda holder, minutes=0, **k: False)
    assert runlock.main(["lease-take", "--holder", "laptop:x:1"]) == runlock.LEASE_BUSY_EXIT == 11

    def down(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(runlock, "take_lease", down)
    assert runlock.main(["lease-take", "--holder", "laptop:x:1"]) == 0   # an outage never blocks the laptop
    assert "unavailable" in capsys.readouterr().out
    assert runlock.main(["lease-take", "--holder", "laptop:x:1", "--dry-run"]) == 0


def test_status_still_works(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(runlock, "LOCK_FILE", tmp_path / "rating.lock")
    assert runlock.main(["status"]) == 0
    assert capsys.readouterr().out.strip() == "free"
    assert runlock.main(["bogus"]) == 2


# ── workflow and ps1 text ──────────────────────────────────────────────────────────────────────────────────────────

def test_workflow_file():
    text = (ROOT / ".github" / "workflows" / "maintenance.yml").read_text(encoding="utf-8")
    assert "cron: '40 10,14,18,22 * * *'" in text and "workflow_dispatch" in text
    assert re.search(r"concurrency:\s+group: jobbot-writer\s+cancel-in-progress: false", text)
    assert "if: ${{ vars.JOBBOT_CLOUD_STORE == 'pg' }}" in text
    assert "JOBBOT_PG_DSN:        ${{ secrets.JOBBOT_SCRAPER_PG_DSN }}" in text
    assert "JOBBOT_STORE_JOBS:    pg" in text and 'JOBBOT_PG_CACHE_DIR:  ""' in text
    assert "python -m scripts.maintenance" in text
    assert "GOOGLE_SERVICE_ACCOUNT" not in text           # the steps never touch the Sheet
    assert "SUPABASE_SERVICE_KEY" not in text and "EMAIL_PASS" not in text


def test_run_rating_ps1_uses_lease_and_recent_maintenance():
    text = (ROOT / "scripts" / "run_rating.ps1").read_text(encoding="utf-8")
    assert "scripts.runlock lease-take --holder $LeaseHolder" in text
    assert "scripts.runlock lease-release --holder $LeaseHolder" in text
    assert "scripts.maintenance recent --hours 6" in text
    assert text.index("lease-take") > text.index("Enter-JobBotLock $LockFile")
    assert text.index("lease-release") > text.index("} finally {")
    assert "Start-Sleep -Seconds 60" in text and "-lt 30" in text      # waits out a busy lease (R1-03)
    assert text.count("lease-take --holder $LeaseHolder") >= 3          # first take, its poll, per-chunk renewal


def test_workflow_lease_matches_timeout_and_releases_always():
    text = (ROOT / ".github" / "workflows" / "maintenance.yml").read_text(encoding="utf-8")
    assert "timeout-minutes: 25" in text and maintenance.LEASE_MINUTES == 30
    assert "if: ${{ always() }}" in text
    assert 'lease-release --holder "actions:${GITHUB_RUN_ID}"' in text


# ── against Postgres: the scraper role, as Actions runs it ─────────────────────────────────────────────────────────

@pytest.mark.pg
def test_archive_and_lean_view_as_scraper_role(pg_db, monkeypatch, tmp_path):
    from jobbot.store import jobs_pg, pg

    owner = add_auth_user(pg_db, "o@example.com")
    dsn = scraper_dsn(pg_db, owner)
    with psycopg.connect(pg_db, autocommit=True) as admin:
        for key, status, desc in (("old", "skip", "BIG DESCRIPTION"), ("keep", "ready", "text"), ("blank", "new", "")):
            pid = admin.execute("insert into public.postings (job_key, company, title, description, scraped_at) "
                                "values (%s, 'Acme', 'Role', %s, '2020-01-01T00:00:00+00:00') returning id",
                                (key, desc)).fetchone()[0]
            admin.execute("insert into public.user_jobs (user_id, posting_id, status) values (%s, %s, %s)",
                          (owner, pid, status))
    monkeypatch.setenv("JOBBOT_STORE_JOBS", "pg")
    monkeypatch.setenv("JOBBOT_PG_DSN", dsn)
    monkeypatch.setenv("JOBBOT_PG_CACHE_DIR", "")
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(tmp_path))
    pg.close_all()
    jobs_pg.reset_caches()
    try:
        rows = maintenance.PgOnlySheet().worksheets()[0].get_all_records()
        by_key = {r["job_key"]: r for r in rows}
        assert by_key["old"]["description"] == "1" and by_key["blank"]["description"] == ""   # flag, never the text
        assert "BIG DESCRIPTION" not in repr(rows)
        assert maintenance.PgOnlySheet().worksheets()[1].get_all_records() == []              # Archive: not downloaded

        assert maintenance.main(["--only", "archive,reprioritize"]) == 0
        with psycopg.connect(pg_db, autocommit=True) as admin:
            state = dict(admin.execute("select p.job_key, u.archived_at is not null from public.user_jobs u "
                                       "join public.postings p on p.id = u.posting_id").fetchall())
            assert state == {"old": True, "keep": False, "blank": False}
            assert admin.execute("select count(*) from public.runs where mode = 'maintenance-partial' and status = 'ok'"
                                 ).fetchone()[0] == 1
            assert admin.execute("select count(*) from jobbot_private.leases").fetchone()[0] == 0   # released
        assert not maintenance.recent_ok(1)      # archive/reprioritize only: the laptop still does backfill/links
    finally:
        pg.close_all()
        jobs_pg.reset_caches()
