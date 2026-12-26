"""Backend selection (env parsing, overrides, bad values) and the no-psycopg-at-import rule."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from jobbot import store
from jobbot.store import memory, pg, sheet

ROOT = Path(__file__).resolve().parent.parent


def test_defaults_to_sheet(monkeypatch):
    monkeypatch.setenv("JOBBOT_STORE", "")
    assert [store.backend_for(e) for e in store.ENTITIES] == ["sheet"] * 4
    monkeypatch.delenv("JOBBOT_STORE")
    assert store.backend_for("questions") == "sheet"


def test_global_and_per_entity_override(monkeypatch):
    monkeypatch.setenv("JOBBOT_STORE", " PG ")
    monkeypatch.setenv("JOBBOT_STORE_EVENTS", "memory")
    assert {e: store.backend_for(e) for e in store.ENTITIES} == {
        "questions": "pg", "runs": "pg", "accounts": "pg", "events": "memory"}
    monkeypatch.setenv("JOBBOT_STORE_EVENTS", "")  # empty = not set
    assert store.backend_for("events") == "pg"


@pytest.mark.parametrize("var", ["JOBBOT_STORE", "JOBBOT_STORE_RUNS"])
def test_bad_values(monkeypatch, var):
    monkeypatch.setenv(var, "postgres")
    with pytest.raises(ValueError, match="postgres"):
        store.backend_for("runs")
    with pytest.raises(ValueError):
        store.get_stores()


def test_bad_entity_and_backend():
    with pytest.raises(ValueError):
        store.backend_for("jobs")
    with pytest.raises(ValueError):
        store.make_store("jobs", "memory")
    with pytest.raises(ValueError):
        store.make_store("runs", "oracle")


def test_make_store_types_and_override(monkeypatch, tmp_path):
    assert isinstance(store.make_store("questions", "memory"), memory.MemoryQuestions)
    assert isinstance(store.make_store("runs", "pg"), pg.PgRuns)  # building one never connects
    assert isinstance(store.make_store("accounts", work=tmp_path), sheet.SheetAccounts)
    monkeypatch.setenv("JOBBOT_STORE", "memory")
    assert isinstance(store.make_store("events"), memory.MemoryEvents)
    assert isinstance(store.make_store("events", "sheet", events_path=tmp_path / "e.jsonl"), sheet.SheetEvents)
    s = store.get_stores(work=tmp_path)
    assert isinstance(s.questions, memory.MemoryQuestions) and isinstance(s.accounts, memory.MemoryAccounts)
    for proto, obj in ((store.QuestionStore, s.questions), (store.RunStore, s.runs), (store.AccountStore, s.accounts),
                       (store.EventStore, s.events)):
        assert isinstance(obj, proto)


def test_memory_is_shared_per_process(monkeypatch):
    monkeypatch.setenv("JOBBOT_STORE", "memory")
    store.reset_memory()
    store.get_stores().accounts.add("site")
    assert store.get_stores().accounts.sites() == {"site"}
    store.reset_memory()
    assert store.get_stores().accounts.sites() == set()


def test_sheet_callable_is_opened_lazily_once():
    calls = []

    class Sh:
        def worksheets(self):
            return []

    def opener():
        calls.append(1)
        return Sh()

    s = store.get_stores(sh=opener)
    assert calls == []  # building the stores does not open the Sheet
    for _ in range(2):
        with pytest.raises(RuntimeError, match="not set up"):  # SheetNotSetUp: the fake Sheet has no tabs
            s.questions.all()
    assert calls == [1]


def test_sheet_backend_without_sh_fails_on_use_only():
    s = store.get_stores()  # accounts/events do not need a Sheet
    with pytest.raises(RuntimeError, match="needs a Sheet"):
        s.runs.recent()


def test_pg_without_dsn_names_the_setup_command(monkeypatch):
    monkeypatch.setenv("JOBBOT_PG_DSN", "")
    with pytest.raises(RuntimeError, match=r"scripts\.db setup"):
        store.make_store("accounts", "pg").sites()


def test_psycopg_not_imported_for_sheet_or_memory():
    code = ("import sys\nfrom jobbot import store\n"
            "for b in ('sheet', 'memory'):\n"
            "    for e in store.ENTITIES:\n"
            "        store.make_store(e, b)\n"
            "store.make_store('runs', 'pg')\n"
            "assert 'psycopg' not in sys.modules, 'psycopg imported'\n")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
