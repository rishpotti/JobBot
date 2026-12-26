"""One contract suite for every store backend: memory, sheet (fake gspread + tmp files) and pg (marked pg)."""

from __future__ import annotations

import re

import pytest
from pgutil import add_auth_user, agent_dsn

from jobbot import store
from jobbot.sinks import sheet as sink
from jobbot.store.base import MAX_ANSWER_CHARS, Question, Run

T1, T2, T3 = "2026-01-01T10:00:00Z", "2026-01-02T10:00:00Z", "2026-01-03T10:00:00Z"


class FakeWS:
    def __init__(self, title, columns):
        self.title = title
        self.rows = [list(columns)]

    def get_all_values(self):
        return [list(r) for r in self.rows]

    def row_values(self, n):
        return list(self.rows[n - 1]) if n <= len(self.rows) else []

    def col_values(self, col):
        return [r[col - 1] if col - 1 < len(r) else "" for r in self.rows]

    def append_rows(self, rows, value_input_option=None, table_range=None):
        self.rows.extend([list(r) for r in rows])

    def append_row(self, row, value_input_option=None, table_range=None):
        self.rows.append(list(row))

    def batch_update(self, updates, value_input_option=None):
        for u in updates:
            m = re.fullmatch(r"([A-Z]+)(\d+)", u["range"])
            col = 0
            for ch in m.group(1):
                col = col * 26 + ord(ch) - 64
            self.rows[int(m.group(2)) - 1][col - 1] = u["values"][0][0]


class FakeSheet:
    def __init__(self):
        self.tabs = [FakeWS(t, cols) for t, cols in sink.TABS.items()]

    def worksheets(self):
        return self.tabs


@pytest.fixture(params=["memory", "sheet", pytest.param("pg", marks=pytest.mark.pg)])
def backend(request, tmp_path, monkeypatch):
    name = request.param
    if name == "memory":
        store.reset_memory()
        yield name
        store.reset_memory()
    elif name == "sheet":
        yield name
    else:
        from jobbot.store import pg

        pg_db = request.getfixturevalue("pg_db")
        monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, add_auth_user(pg_db, "owner@example.com")))
        yield name
        pg.close_all()


@pytest.fixture
def stores(backend, tmp_path):
    kw = {"sh": FakeSheet(), "work": tmp_path / "work", "events_path": tmp_path / "logs" / "events.jsonl"}
    return store.Stores(**{e: store.make_store(e, backend, **kw) for e in store.ENTITIES})


def q(key="k1", text="Why us?", **kw):
    return Question(job_key=key, question=text, company="Acme", field_type="text", **kw)


# ── questions ────────────────────────────────────────────────────────────────

def test_question_add_all_dedupe_and_dry_run(stores, backend):
    s = stores.questions
    assert s.add(q(), dry_run=True) is True
    assert s.all() == []
    assert s.add(q(asked_at=T2, options="a; b")) is True
    assert s.add(q(text="  Why us?  ")) is False  # same job_key, same text after strip
    assert s.add(q(key="k2")) is True  # another job: allowed
    assert s.add(q(text="Salary?", asked_at=T1)) is True
    got = s.all()
    # memory/pg: oldest asked_at first; the Sheet keeps tab (insertion) order, exactly as before
    assert got[0].question == ("Why us?" if backend == "sheet" else "Salary?")
    first = next(x for x in got if x.question == "Why us?" and x.job_key == "k1")
    assert (first.company, first.field_type, first.options, first.asked_at) == ("Acme", "text", "a; b", T2)
    assert first.answer == "" and first.copied_to_bank is False
    assert all(x.asked_at for x in got)  # "" asked_at became now


def test_question_answer(stores):
    s = stores.questions
    s.add(q(text="Why   us?"))
    done = s.answer("k1", " Why us? ", "  Because.  ", dry_run=True)
    assert done.answer == "Because." and s.all()[0].answer == ""  # dry run writes nothing
    done = s.answer("k1", "Why us?", "  Because.  ")
    assert done.answer == "Because." and done.job_key == "k1"
    assert s.all()[0].answer == "Because."
    for bad, exc in [("", ValueError), ("   ", ValueError), ("x" * (MAX_ANSWER_CHARS + 1), ValueError),
                     ("again", ValueError)]:  # empty, blank, too long, already answered
        with pytest.raises(exc):
            s.answer("k1", "Why us?", bad)
    with pytest.raises(LookupError):
        s.answer("k1", "Other?", "x")
    with pytest.raises(LookupError):
        s.answer("nope", "Why us?", "x")
    assert s.all()[0].answer == "Because."


def test_question_answer_limit_is_inclusive(stores):
    stores.questions.add(q())
    assert len(stores.questions.answer("k1", "Why us?", "x" * MAX_ANSWER_CHARS).answer) == MAX_ANSWER_CHARS


def test_question_mark_copied_and_signature(stores):
    s = stores.questions
    sigs = [s.signature()]
    s.add(q())
    s.add(q(text="B?"))
    sigs.append(s.signature())
    s.answer("k1", "B?", "yes")
    sigs.append(s.signature())
    s.mark_copied([q(text=" B? ")], dry_run=True)
    assert s.signature() == sigs[-1]
    s.mark_copied([q(text="B?"), q(text="unknown")])
    sigs.append(s.signature())
    assert len(set(sigs)) == 4  # empty, added, answered, copied: every step changed it
    assert {x.question: x.copied_to_bank for x in s.all()} == {"Why us?": False, "B?": True}
    s.mark_copied([q(text="B?")])
    assert s.signature() == sigs[-1]  # nothing new: unchanged
    assert s.signature() == s.signature()


def test_question_import_is_idempotent_and_fills_answers(stores):
    s = stores.questions
    items = [q(text="A?", asked_at=T1, answer="yes", copied_to_bank=True), q(text="B?", asked_at=T2)]
    assert s.import_many(items, dry_run=True) == 2
    assert s.all() == []
    assert s.import_many(items) == 2
    assert s.import_many(items) == 0
    got = {x.question: x for x in s.all()}
    assert (got["A?"].answer, got["A?"].asked_at, got["A?"].copied_to_bank) == ("yes", T1, True)
    assert got["B?"].answer == "" and got["B?"].copied_to_bank is False
    # an existing question with an empty answer is filled from the item; an answered one is left alone
    assert s.import_many([q(text="B?", answer="later"), q(text="A?", answer="other")]) == 1
    got = {x.question: x for x in s.all()}
    assert (got["B?"].answer, got["A?"].answer) == ("later", "yes")
    assert s.import_many([q(text=" A? ")]) == 0  # stripped match
    assert len(s.all()) == 2


# ── runs ─────────────────────────────────────────────────────────────────────

def test_run_append_recent(stores):
    s = stores.runs
    rec = s.append(Run(mode="rating", status="ok", note="rated 5", rows_written=5, duration_s=7, run_at=T1))
    assert rec["run_at"] == T1 and rec["mode"] == "rating" and rec["rows_written"] == 5 and rec["duration_s"] == 7
    assert rec["filters"] == "rated 5" and rec["errors"] == "" and rec["sources"] == "status=ok"
    assert rec["status"] == "ok" and rec["note"] == "rated 5" and rec["slot"] == ""
    err = s.append(Run(mode="contacts", status="error", note="boom", run_at=T2, slot="am"))
    assert err["errors"] == "boom" and err["filters"] == "" and "status=error" in err["sources"]
    assert s.append(Run(mode="x", status="ok", run_at=T3), dry_run=True)["run_at"] == T3
    auto = s.append(Run(mode="auto", status="ok"))
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", auto["run_at"])
    got = s.recent()
    assert [r.mode for r in got] == ["auto", "contacts", "rating"]  # newest first, dry run not recorded
    assert [r.mode for r in s.recent(2)] == ["auto", "contacts"]
    by = {r.mode: r for r in got}
    assert (by["rating"].status, by["rating"].note, by["rating"].rows_written, by["rating"].duration_s) == \
        ("ok", "rated 5", 5, 7)
    assert (by["contacts"].status, by["contacts"].note, by["contacts"].slot) == ("error", "boom", "am")
    with pytest.raises(ValueError):
        s.append(Run(mode="x", status="maybe"))


def test_run_import_is_idempotent(stores):
    s = stores.runs
    items = [Run(mode="ats", status="ok", run_at=T1, slot="am", sources="a: 3", rows_written=3),
             Run(mode="ats", status="error", run_at=T2, errors="bad", sources="status=error")]
    assert s.import_many(items, dry_run=True) == 2
    assert s.recent() == []
    assert s.import_many(items) == 2
    assert s.import_many(items) == 0
    assert s.import_many(items + [Run(mode="ats", status="ok", run_at=T1, slot="pm")]) == 1
    got = s.recent()
    assert len(got) == 3 and got[0].run_at == T2 and got[0].status == "error" and got[0].errors == "bad"
    assert next(r for r in got if r.slot == "am").sources == "a: 3"


# ── accounts ─────────────────────────────────────────────────────────────────

def test_accounts(stores):
    s = stores.accounts
    assert s.sites() == set()
    assert s.add("Acme.Wd5:Jobs", dry_run=True) is True
    assert s.sites() == set()
    assert s.add(" Acme.Wd5:Jobs ") is True
    assert s.add("acme.wd5:jobs") is False
    for bad in ("", "me@example.com", "has space", "-lead"):
        with pytest.raises(ValueError):
            s.add(bad)
    assert s.sites() == {"acme.wd5:jobs"}
    assert s.import_many([("acme.wd5:jobs", T1), ("Other", T1), ("third", "")], dry_run=True) == 2
    assert s.import_many([("acme.wd5:jobs", T1), ("Other", T1), ("third", "")]) == 2
    assert s.import_many([("other", T2)]) == 0
    assert s.sites() == {"acme.wd5:jobs", "other", "third"}


# ── events ───────────────────────────────────────────────────────────────────

def test_events(stores):
    s = stores.events
    assert s.last_for("j1") is None and s.recent() == []
    b = s.append({"action": "skip", "job_key": "j2", "time": T1})  # an explicit time is kept (and sorts first)
    assert b["time"] == T1
    a = s.append({"action": "applied", "job_key": "j1", "prior": {"status": "ready"}})
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", a["time"]) and a["prior"] == {"status": "ready"}
    c = s.append({"action": "start_session", "job_key": None, "n": 3})
    d = s.append({"action": "undo", "job_key": "j1", "after_status": "ready"})
    assert s.last_for("j1") == d and s.last_for("j2") == b and s.last_for("nobody") is None
    assert [e["action"] for e in s.recent()] == ["undo", "start_session", "applied", "skip"]
    assert s.recent(2) == [d, c]
    with pytest.raises(ValueError):
        s.append({"job_key": "j1"})


def test_same_event_twice_in_one_second(stores):
    s = stores.events
    s.append({"action": "applied", "job_key": "j1", "n": 1})
    second = s.append({"action": "applied", "job_key": "j1", "n": 2})
    assert s.last_for("j1") == second and len(s.recent()) == 2


def test_event_import_is_idempotent(stores):
    s = stores.events
    items = [{"time": T1, "action": "applied", "job_key": "j1"}, {"ts": T2, "action": "skip", "job_key": "j2"},
             {"ts": T3, "action": "note", "job_key": None}, {"action": "no-time", "job_key": "j3"}]
    assert s.import_many(items, dry_run=True) == 3
    assert s.recent() == []
    assert s.import_many(items) == 3  # the line without a time is skipped
    assert s.import_many(items) == 0
    assert s.import_many([{"time": T2, "action": "skip", "job_key": "j2", "extra": 1}]) == 0
    assert {e["time"] for e in s.recent()} == {T1, T2, T3}
    assert all("ts" not in e for e in s.recent())
    assert s.last_for("j2")["action"] == "skip"
    # a live append after an import is still recorded, and an import after it does not duplicate it
    live = s.append({"action": "applied", "job_key": "j1"})
    assert s.import_many([live]) == 0
    assert s.last_for("j1") == live


# ── sheet-only details ───────────────────────────────────────────────────────

def test_sheet_layout_is_unchanged(tmp_path):
    sh = FakeSheet()
    qs, rs = store.make_store("questions", "sheet", sh=sh), store.make_store("runs", "sheet", sh=sh)
    qs.add(q(asked_at=T1))
    qs.answer("k1", "Why us?", "yes")
    qs.mark_copied([q()])
    row = dict(zip(sh.tabs[2].rows[0], sh.tabs[2].rows[1], strict=True))
    assert row == {"asked_at": T1, "job_key": "k1", "company": "Acme", "question": "Why us?", "field_type": "text",
                   "options": "", "answer": "yes", "copied_to_bank": "TRUE"}
    assert qs.all()[0].answered_at == ""  # not a Sheet column
    rs.append(Run(mode="rating", status="ok", note="n", run_at=T1))
    run = dict(zip(sh.tabs[3].rows[0], sh.tabs[3].rows[1], strict=True))
    assert run == {"run_at": T1, "mode": "rating", "slot": "", "sources": "status=ok", "filters": "n",
                   "rows_written": 0, "errors": "", "duration_s": 0}


def test_sheet_accounts_read_both_ledgers(tmp_path):
    apply_dir = tmp_path / "apply"
    apply_dir.mkdir()
    (apply_dir / "workday_accounts.jsonl").write_text('{"tenant": "Old"}\nnot json\n', encoding="utf-8")
    (apply_dir / "accounts.jsonl").write_text('{"site": "new", "created_at": "x"}\n{"site": ""}\n', encoding="utf-8")
    s = store.make_store("accounts", "sheet", work=tmp_path)
    assert s.sites() == {"old", "new"}
    assert s.add("third") and not s.add("OLD")
    assert (apply_dir / "accounts.jsonl").read_text(encoding="utf-8").splitlines()[-1].startswith('{"site": "third"')


def test_sheet_events_skip_unreadable_lines(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text('{"action": "a", "job_key": "j", "time": "t"}\ngarbage\n[1]\n', encoding="utf-8")
    s = store.make_store("events", "sheet", events_path=path)
    assert s.last_for("j")["action"] == "a" and len(s.recent()) == 1


@pytest.mark.pg
def test_pg_answer_records_an_event_and_reconnects(pg_db, monkeypatch):
    from jobbot.store import pg

    monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, add_auth_user(pg_db, "owner@example.com")))
    qs, ev = store.make_store("questions", "pg"), store.make_store("events", "pg")
    qs.add(q())
    qs.answer("k1", "Why us?", "yes")
    last = ev.last_for("k1")
    assert last["action"] == "answer" and last["time"]  # written by public.answer_question, time from `at`
    for conn in list(pg._conns.values()):  # a dropped connection: the next call reconnects once
        conn.close()
    assert qs.all()[0].answer == "yes"
    pg.close_all()
