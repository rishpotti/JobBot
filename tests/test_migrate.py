"""scripts/migrate: copies questions, runs, accounts, events (memory target) and Jobs/Archive (pg) into a store."""

from __future__ import annotations

import json

import pytest
from pgutil import add_auth_user, agent_dsn

from jobbot.sinks.sheet import JOBS_COLUMNS, QUESTIONS_COLUMNS, RUNS_COLUMNS
from scripts import migrate


class WS:
    def __init__(self, title, cols, rows):
        self.title = title
        self.values = [list(cols), *[[str(r.get(c, "")) for c in cols] for r in rows]]

    def get_all_values(self):
        return self.values


class Sheet:
    def __init__(self, questions=(), runs=()):
        self.tabs = [WS("Questions", QUESTIONS_COLUMNS, questions), WS("Runs", RUNS_COLUMNS, runs)]

    def worksheets(self):
        return self.tabs


QUESTIONS = [
    {"asked_at": "2026-12-01T10:00:00Z", "job_key": "a|1", "company": "Acme", "question": "Why us?",
     "field_type": "text", "answer": "Because", "copied_to_bank": "TRUE"},
    {"asked_at": "2026-12-02T10:00:00Z", "job_key": "b|2", "company": "Beta", "question": "Visa?",
     "field_type": "select", "options": "yes|no"},
]
RUNS = [
    {"run_at": "2026-12-01T06:00:00Z", "mode": "ats", "slot": "am", "sources": "greenhouse:status=ok",
     "rows_written": "5", "duration_s": "42"},
    {"run_at": "2026-12-02T06:00:00Z", "mode": "ats", "slot": "am", "sources": "lever:status=error"},
    {"run_at": "2026-12-03T06:00:00Z", "mode": "jobspy", "slot": "pm", "errors": "boom"},
]


@pytest.fixture(autouse=True)
def _memory():
    from jobbot.store import reset_memory

    reset_memory()
    yield
    reset_memory()


@pytest.fixture
def files(tmp_path):
    work = tmp_path / "work"
    (work / "apply").mkdir(parents=True)
    (work / "apply" / "accounts.jsonl").write_text(
        json.dumps({"site": "Workday", "created_at": "2026-12-01T00:00:00Z"}) + "\n"
        + json.dumps({"site": "icims"}) + "\n", encoding="utf-8")
    (work / "apply" / "workday_accounts.jsonl").write_text(json.dumps({"tenant": "oldco"}) + "\n", encoding="utf-8")
    log = tmp_path / "log.jsonl"
    log.write_text("\n".join([
        json.dumps({"time": "2026-12-01T10:00:00Z", "action": "applied", "job_key": "a|1"}),
        json.dumps({"ts": "2026-12-01T11:00:00Z", "action": "skip", "job_key": "b|2"}),
        json.dumps({"action": "no_time", "job_key": "c|3"}),
        "not json",
        json.dumps({"time": "2026-12-01T12:00:00Z", "action": "start", "job_key": None}),
    ]) + "\n", encoding="utf-8")
    return work, log


def run(entity, sh, files, *extra):
    work, log = files
    return migrate.main([entity, "--to", "memory", *extra], sh=sh, work=work, events_path=log)


def target(entity):
    from jobbot.store import make_store

    return make_store(entity, "memory")


def test_questions(capsys, files):
    assert run("questions", Sheet(QUESTIONS), files) == 0
    assert capsys.readouterr().out.strip() == (
        "questions: 2 in Sheet, 2 inserted, 0 already there, 2 in memory, checksum ok")
    got = {q.job_key: q for q in target("questions").all()}
    assert got["a|1"].answer == "Because" and got["a|1"].copied_to_bank
    assert got["b|2"].options == "yes|no" and not got["b|2"].copied_to_bank


def test_runs_status_mapping(capsys, files):
    assert run("runs", Sheet(runs=RUNS), files) == 0
    assert "3 inserted" in capsys.readouterr().out
    by_at = {r.run_at: r for r in target("runs").recent(10)}
    assert by_at["2026-12-01T06:00:00Z"].status == "ok" and by_at["2026-12-01T06:00:00Z"].rows_written == 5
    assert by_at["2026-12-02T06:00:00Z"].status == "error"
    assert by_at["2026-12-03T06:00:00Z"].status == "error"


def test_accounts(capsys, files):
    assert run("accounts", None, files) == 0
    assert "3 in ledger, 3 inserted" in capsys.readouterr().out
    assert target("accounts").sites() == {"workday", "icims", "oldco"}


def test_events_ts_and_missing_time(capsys, files):
    assert run("events", None, files) == 0
    out = capsys.readouterr().out
    assert "3 in log, 3 inserted" in out and "2 skipped" in out
    times = {e["time"] for e in target("events").recent(10)}
    assert times == {"2026-12-01T10:00:00Z", "2026-12-01T11:00:00Z", "2026-12-01T12:00:00Z"}


def test_all_idempotent_and_source_untouched(capsys, files):
    sh = Sheet(QUESTIONS, RUNS)
    before = (files[1].read_text(), [list(t.values) for t in sh.tabs])
    assert run("all", sh, files) == 0
    capsys.readouterr()
    assert run("all", sh, files) == 0
    out = capsys.readouterr().out
    assert out.count("0 inserted") == 4 and "checksum ok" in out
    assert len(target("questions").all()) == 2 and len(target("runs").recent(10)) == 3
    assert (files[1].read_text(), [list(t.values) for t in sh.tabs]) == before


def test_dry_run_writes_nothing(capsys, files):
    assert run("all", Sheet(QUESTIONS, RUNS), files, "--dry-run") == 0
    assert "dry run" in capsys.readouterr().out
    assert target("questions").all() == [] and target("runs").recent(10) == []
    assert target("accounts").sites() == set() and target("events").recent(10) == []


def test_checksum_mismatch_exits_1(capsys, files, monkeypatch):
    store = target("questions")
    real = store.import_many
    monkeypatch.setattr(type(store), "import_many", lambda self, items, dry_run=False: real(items[:1], dry_run))
    assert run("questions", Sheet(QUESTIONS), files) == 1
    assert "MISMATCH" in capsys.readouterr().out


@pytest.mark.pg
def test_pg_target(pg_db, files, monkeypatch, capsys):
    owner = add_auth_user(pg_db, "m@example.com")
    monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, owner))
    work, log = files
    assert migrate.main(["all"], sh=Sheet(QUESTIONS, RUNS), work=work, events_path=log) == 0
    assert capsys.readouterr().out.count("checksum ok") == 5


def test_bad_run_at_and_event_time_skipped(capsys, files):
    runs = [*RUNS, {"run_at": "", "mode": "ats"}, {"run_at": "garbage", "mode": "ats"}]
    assert run("runs", Sheet(runs=runs), files) == 0
    out = capsys.readouterr().out
    assert "3 inserted" in out and "2 skipped" in out and "MISMATCH" not in out
    log = files[1]
    log.write_text(log.read_text() + json.dumps({"time": "bad", "action": "x", "job_key": "z"}) + "\n")
    assert run("events", None, files) == 0
    out = capsys.readouterr().out
    assert "3 inserted" in out and "3 skipped" in out and "MISMATCH" not in out


def test_load_env_runs_for_accounts(files, monkeypatch):
    from jobbot import config

    calls = []
    monkeypatch.setattr(config, "load_env", lambda: calls.append(1))
    assert run("accounts", None, files) == 0
    assert calls


# ---- jobs (pg) ---------------------------------------------------------------------------------------------------

def jrow(key, **kw):
    row = {"job_key": key, "company": f"Co {key}", "title": "Engineer", "url": f"https://x/{key}", "status": "new",
           "description": f"desc {key} é", **kw}
    return {c: row.get(c, "") for c in JOBS_COLUMNS}


class JobsSheet:
    def __init__(self, jobs=(), archive=()):
        self.tabs = [WS("Jobs", JOBS_COLUMNS, jobs), WS("Archive", JOBS_COLUMNS, archive)]

    def worksheets(self):
        return self.tabs


@pytest.fixture
def pg_owner(pg_db, monkeypatch):
    import psycopg

    owner = add_auth_user(pg_db, "j@example.com")
    monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, owner))
    yield pg_db
    from jobbot.store import pg

    pg.close_all()
    assert psycopg  # keep import used for clarity of the dependency


def pg_rows(dsn):
    import psycopg

    with psycopg.connect(dsn) as conn:
        return conn.execute("select p.job_key, u.archived_at, p.description, u.status from user_jobs u join postings p "
                            "on p.id = u.posting_id order by u.seq").fetchall()


@pytest.mark.pg
def test_jobs_migration_scenario(pg_owner, capsys):
    jobs = [jrow("a|1", status="ready"), jrow("b|2"), jrow("a|1", status="dup"), jrow("")]
    archive = [jrow("c|3", status="applied"), jrow("b|2", status="old"), jrow("d|4")]
    sh = JobsSheet(jobs, archive)
    assert migrate.main(["jobs"], sh=sh) == 0
    assert capsys.readouterr().out.strip() == (
        "jobs: 3 in Jobs + 3 in Archive, 4 inserted, 0 updated, 0 already there, 2 duplicates, "
        "4 in Postgres (2 active, 2 archived), checksum ok")
    rows = pg_rows(pg_owner)
    assert [(r[0], r[1] is not None, r[3]) for r in rows] == [
        ("c|3", True, "applied"), ("d|4", True, "new"), ("a|1", False, "ready"), ("b|2", False, "new")]
    assert len({r[1] for r in rows if r[1]}) == 1 and rows[0][2] == "desc c|3 é"
    # re-run: a no-op; a changed Sheet value is left alone without --update
    sh.tabs[0].values[1][JOBS_COLUMNS.index("status")] = "rated"
    assert migrate.main(["jobs"], sh=sh) == 0
    assert "0 inserted, 0 updated, 4 already there" in capsys.readouterr().out
    assert pg_rows(pg_owner)[2][3] == "ready"
    # --update overwrites it
    sh.tabs[1].values[1][JOBS_COLUMNS.index("status")] = "ignored"
    assert migrate.main(["jobs", "--update"], sh=sh) == 0
    assert "0 inserted, 2 updated, 2 already there" in capsys.readouterr().out
    assert [(r[0], r[3]) for r in pg_rows(pg_owner)][:3] == [("c|3", "ignored"), ("d|4", "new"), ("a|1", "rated")]
    sh2 = JobsSheet([jrow("a|1", status="rated"), jrow("b|2")], [jrow("c|3", status="ignored"), jrow("e|5")])
    assert migrate.main(["jobs", "--update", "--dry-run"], sh=sh2) == 0
    assert "1 would be inserted" in capsys.readouterr().out and len(pg_rows(pg_owner)) == 4
    assert migrate.main(["jobs", "--update"], sh=JobsSheet([jrow("a|1", status="rated")], [jrow("c|3")])) == 0
    assert [r[1] is not None for r in pg_rows(pg_owner)][:3] == [True, True, False]  # untouched keys stay put


@pytest.mark.pg
def test_jobs_dry_run_and_mismatch(pg_owner, capsys, monkeypatch):
    sh = JobsSheet([jrow("a|1")], [jrow("c|3")])
    assert migrate.main(["jobs", "--dry-run"], sh=sh) == 0
    assert "2 would be inserted" in capsys.readouterr().out and pg_rows(pg_owner) == []
    real = migrate.pg_jobs_state
    calls = []

    def tampered():
        state = real()
        if calls:
            for r in state.values():
                r["h_chk"] = "0" * 64
        calls.append(1)
        return state

    monkeypatch.setattr(migrate, "pg_jobs_state", tampered)
    assert migrate.main(["jobs"], sh=sh) == 1
    assert "MISMATCH" in capsys.readouterr().out


def test_jobs_not_to_memory(capsys):
    assert migrate.main(["jobs", "--to", "memory"], sh=JobsSheet()) == 2
