"""scripts/migrate: copies questions, runs, accounts and events into a target store (memory here; one pg test)."""

from __future__ import annotations

import json

import pytest
from pgutil import add_auth_user, agent_dsn

from jobbot.sinks.sheet import QUESTIONS_COLUMNS, RUNS_COLUMNS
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
    assert capsys.readouterr().out.count("checksum ok") == 4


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
