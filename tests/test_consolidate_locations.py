from __future__ import annotations

import pytest

from jobbot.companies import CompanyMatcher
from jobbot.sinks import sheet as sink
from scripts import consolidate_locations as cl

MATCHER = CompanyMatcher([{"name": "Deloitte", "category": "big", "priority": False}])


class FakeWS:
    def __init__(self, title, columns):
        self.title = title
        self.rows = [list(columns)]
        self.batches = []

    def get_all_values(self):
        return [list(r) for r in self.rows]

    def row_values(self, n):
        return list(self.rows[n - 1])

    def col_values(self, n):
        return [r[n - 1] if len(r) >= n else "" for r in self.rows]

    def batch_update(self, data, value_input_option=None):
        self.batches.append(data)
        for item in data:
            letters = "".join(c for c in item["range"] if c.isalpha())
            row = int("".join(c for c in item["range"] if c.isdigit()))
            col = 0
            for ch in letters:
                col = col * 26 + ord(ch) - 64
            self.rows[row - 1][col - 1] = item["values"][0][0]


class FakeSheet:
    def __init__(self):
        self.tabs = [FakeWS(t, c) for t, c in sink.TABS.items()]

    def worksheets(self):
        return self.tabs

    def ws(self, title):
        return next(w for w in self.tabs if w.title == title)

    def add(self, tab, **rec):
        ws = self.ws(tab)
        ws.rows.append([rec.get(c, "") for c in ws.rows[0]])

    def by_key(self, tab="Jobs"):
        ws = self.ws(tab)
        return {r[0]: dict(zip(ws.rows[0], r, strict=False)) for r in ws.rows[1:]}


def seed():
    sh = FakeSheet()
    sh.add("Jobs", job_key="a", company="Deloitte", title="Cyber AI Engineer", location="Austin, TX",
           status="rated", priority="0.5", scraped_at="2026-06-02")
    sh.add("Jobs", job_key="b", company="Deloitte LLP", title="Cyber AI Engineer - Denver, CO", location="Denver, CO",
           status="ready", priority="0.4", scraped_at="2026-06-03")
    sh.add("Jobs", job_key="c", company="Deloitte", title="Cyber AI Engineer (Remote)", location="Remote",
           status="new", scraped_at="2026-06-01")
    sh.add("Jobs", job_key="d", company="Deloitte", title="Cyber AI Engineer II", location="Austin, TX", status="ready")
    return sh


def test_plan_picks_most_advanced_keeper():
    sh = seed()
    ws = sh.ws("Jobs")
    from jobbot import jobqueue as q
    groups = cl.plan(q.Tab(ws).rows, MATCHER)
    assert len(groups) == 1
    g = groups[0]
    assert g["keeper"]["job_key"] == "b"  # ready beats rated and new
    assert {r["job_key"] for r in g["skip"]} == {"a", "c"}
    assert g["location"] == "Denver, CO; Austin, TX; Remote"


def test_priority_tiebreak_then_oldest():
    sh = FakeSheet()
    sh.add("Jobs", job_key="x", company="Deloitte", title="Analyst", status="ready", priority="0.5",
           scraped_at="2026-06-05")
    sh.add("Jobs", job_key="y", company="Deloitte", title="Analyst", status="ready", priority="0.9",
           scraped_at="2026-06-06")
    sh.add("Jobs", job_key="z", company="Deloitte", title="Analyst", status="ready", priority="0.9",
           scraped_at="2026-06-01")
    from jobbot import jobqueue as q
    assert cl.plan(q.Tab(sh.ws("Jobs")).rows, MATCHER)[0]["keeper"]["job_key"] == "z"


def test_dry_run_writes_nothing(capsys):
    sh = seed()
    assert cl.main(["--dry-run"], sh=sh, matcher=MATCHER) == 0
    assert cl.main([], sh=sh, matcher=MATCHER) == 0
    assert sh.ws("Jobs").batches == []
    assert "keep b" in capsys.readouterr().out


def test_apply_marks_others_skip_and_merges_locations():
    sh = seed()
    assert cl.main(["--apply"], sh=sh, matcher=MATCHER) == 0
    rows = sh.by_key()
    assert rows["b"]["location"] == "Denver, CO; Austin, TX; Remote" and rows["b"]["status"] == "ready"
    for k in ("a", "c"):
        assert rows[k]["status"] == "skip" and rows[k]["apply_notes"] == "dup-of:b"
    assert rows["d"]["status"] == "ready"  # different title (level II) untouched
    assert len(sh.ws("Jobs").rows) == 5  # nothing deleted


def test_applied_rows_never_touched_unless_keeper():
    sh = FakeSheet()
    sh.add("Jobs", job_key="p", company="Deloitte", title="Analyst", location="NYC", status="applied")
    sh.add("Jobs", job_key="q", company="Deloitte", title="Analyst", location="Boston, MA", status="applied")
    sh.add("Jobs", job_key="r", company="Deloitte", title="Analyst", location="Reston, VA", status="ready")
    assert cl.main(["--apply"], sh=sh, matcher=MATCHER) == 0
    rows = sh.by_key()
    assert rows["q"]["status"] == "applied" and rows["q"]["apply_notes"] == "" and rows["q"]["location"] == "Boston, MA"
    assert rows["r"]["status"] == "skip" and rows["r"]["apply_notes"] == "dup-of:p"
    assert rows["p"]["status"] == "applied" and "Reston, VA" in rows["p"]["location"]


def test_refuses_while_lock_is_live(monkeypatch, capsys):
    from scripts import runlock
    monkeypatch.setattr(runlock, "lock_is_live", lambda path=None: True)
    sh = seed()
    assert cl.main(["--apply"], sh=sh, matcher=MATCHER) == 3
    assert cl.main([], sh=sh, matcher=MATCHER) == 3
    assert sh.ws("Jobs").batches == []
    assert "rating.lock" in capsys.readouterr().err


@pytest.fixture(autouse=True)
def _free_lock(monkeypatch):
    from scripts import runlock
    monkeypatch.setattr(runlock, "lock_is_live", lambda path=None: False)


def test_drop_known_roles_against_jobs_and_archive():
    sh = FakeSheet()
    sh.add("Jobs", job_key="a", company="Deloitte", title="Cyber AI Engineer", location="Austin, TX", status="rated")
    sh.add("Jobs", job_key="ap", company="Deloitte", title="Data Scientist", location="NYC", status="applied")
    sh.add("Archive", job_key="old", company="Deloitte", title="ML Engineer", location="Reston, VA", status="skip")
    new = [
        {"job_key": "n1", "company": "Deloitte LLP", "title": "Cyber AI Engineer - Denver, CO",
         "location": "Denver, CO"},
        {"job_key": "n2", "company": "Deloitte", "title": "ML Engineer", "location": "Boston, MA"},
        {"job_key": "n3", "company": "Deloitte", "title": "Data Scientist", "location": "Boston, MA"},
        {"job_key": "n4", "company": "Deloitte", "title": "Cyber AI Engineer II", "location": "Denver, CO"},
    ]
    kept, dropped = sink.drop_known_roles(sh, new, MATCHER)
    assert [j["job_key"] for j in kept] == ["n4"] and dropped == 3
    rows = sh.by_key()
    assert rows["a"]["location"] == "Austin, TX; Denver, CO"
    assert rows["ap"]["location"] == "NYC"  # applied rows are not edited
    assert sh.by_key("Archive")["old"]["location"] == "Reston, VA"


def test_drop_known_roles_dry_run_writes_nothing():
    sh = seed()
    kept, dropped = sink.drop_known_roles(
        sh, [{"job_key": "n", "company": "Deloitte", "title": "Cyber AI Engineer", "location": "Reno, NV"}],
        MATCHER, dry_run=True)
    assert kept == [] and dropped == 1 and sh.ws("Jobs").batches == []
