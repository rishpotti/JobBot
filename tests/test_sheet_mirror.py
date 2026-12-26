"""scripts/sheet_mirror: Postgres Jobs/Archive views -> a fake Google Sheet."""

from __future__ import annotations

import pytest
from pgutil import add_auth_user, agent_dsn

from jobbot.sinks.sheet import JOBS_COLUMNS
from scripts import sheet_mirror as mirror


class FakeWS:
    def __init__(self, title, rows=0):
        self.title = title
        self.row_count, self.col_count = rows, 5
        self.grid: dict[tuple[int, int], str] = {}
        self.updates: list[tuple[str, int]] = []
        self.cleared: list[str] = []

    def resize(self, rows, cols):
        self.row_count, self.col_count = rows, cols

    def update(self, values, range_name, value_input_option=None):
        assert value_input_option == "RAW"
        r0 = int("".join(ch for ch in range_name.split(":")[0] if ch.isdigit()))
        self.updates.append((range_name, len(values)))
        for i, row in enumerate(values):
            for j, v in enumerate(row):
                self.grid[(r0 + i, j + 1)] = v

    def batch_clear(self, ranges):
        self.cleared += ranges
        for rg in ranges:
            a, b = rg.split(":")
            first, last = int("".join(c for c in a if c.isdigit())), int("".join(c for c in b if c.isdigit()))
            for k in [k for k in self.grid if first <= k[0] <= last]:
                del self.grid[k]

    def col_values(self, col):
        n = max((r for (r, c) in self.grid if c == col and self.grid[(r, c)] != ""), default=0)
        return [self.grid.get((r, col), "") for r in range(1, n + 1)]

    def rows(self):
        n = max((r for r, _ in self.grid), default=0)
        return [[self.grid.get((r, c), "") for c in range(1, len(JOBS_COLUMNS) + 1)] for r in range(1, n + 1)]


class FakeSheet:
    def __init__(self):
        self.tabs = {"Jobs": FakeWS("Jobs", 9), "Archive": FakeWS("Archive", 3)}

    def worksheet(self, title):
        return self.tabs[title]


def test_col_letter_and_chunks():
    assert [mirror.col_letter(n) for n in (1, 26, 27, 47)] == ["A", "Z", "AA", "AU"]
    rows = [["x" * 10]] * 7
    assert [len(c) for c in mirror.chunks(rows, 3, 10**6)] == [3, 3, 1]
    assert [len(c) for c in mirror.chunks(rows, 100, 30)] == [2, 2, 2, 1]


def test_refuses_without_pg_or_force(capsys, monkeypatch):
    monkeypatch.setenv("JOBBOT_STORE_JOBS", "sheet")
    sh = FakeSheet()
    assert mirror.main([], sh=sh) == 2
    assert "refusing" in capsys.readouterr().err and sh.tabs["Jobs"].updates == []
    assert mirror.main(["--tabs", "Nope"], sh=sh) == 2


def seed(dsn):
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        for key, arch in (("a|1", False), ("b|2", True), ("c|3", False), ("d|4", True)):
            pid = conn.execute("insert into postings (job_key, company, description) values (%s, %s, %s) returning id",
                               (key, f"Co {key}", f"desc {key}")).fetchone()[0]
            conn.execute("insert into user_jobs (user_id, posting_id, status, archived_at) values "
                         "((select user_id from jobbot_private.agent_owners where role_name = 'jobbot_agent'), %s, %s, "
                         "case when %s then now() end)", (pid, key[0], arch))


@pytest.mark.pg
def test_mirror_rows_order_chunks_and_leftovers(pg_db, monkeypatch, capsys):
    owner = add_auth_user(pg_db, "m@example.com")
    monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, owner))
    monkeypatch.setenv("JOBBOT_STORE_JOBS", "pg")
    seed(pg_db)
    sh = FakeSheet()
    sh.tabs["Jobs"].grid = {(r, 1): "old" for r in range(1, 4)}  # 3 old rows; row_count 9
    assert mirror.main(["--dry-run"], sh=sh) == 0
    assert "Jobs: 2 rows, Archive: 2 rows" in capsys.readouterr().out and sh.tabs["Jobs"].updates == []
    assert mirror.main([], sh=sh) == 0
    assert capsys.readouterr().out.strip() == "mirrored Jobs: 2 rows (Sheet had 2), Archive: 2 rows (Sheet had 0)"
    jobs = sh.tabs["Jobs"].rows()
    assert jobs[0] == list(JOBS_COLUMNS) and [r[0] for r in jobs[1:]] == ["a|1", "c|3"]
    assert jobs[1][JOBS_COLUMNS.index("description")] == "desc a|1" and jobs[1][JOBS_COLUMNS.index("status")] == "a"
    assert sh.tabs["Jobs"].cleared == ["A4:AU9"] and sh.tabs["Jobs"].col_count == len(JOBS_COLUMNS)
    arch = sh.tabs["Archive"].rows()
    assert [r[0] for r in arch[1:]] == ["b|2", "d|4"] and arch[1][JOBS_COLUMNS.index("description")] == "desc b|2"
    assert sh.tabs["Archive"].row_count == 3 and sh.tabs["Archive"].cleared == []
    # chunking: one row per request
    sh2 = FakeSheet()
    assert mirror.write_tab(sh2.tabs["Jobs"], list(JOBS_COLUMNS), mirror.tab_rows("Jobs"), max_rows=1) is None
    assert [u[1] for u in sh2.tabs["Jobs"].updates] == [1, 1, 1] and sh2.tabs["Jobs"].rows() == jobs
    # --tabs
    sh3 = FakeSheet()
    assert mirror.main(["--tabs", "Archive"], sh=sh3) == 0
    assert sh3.tabs["Jobs"].updates == [] and sh3.tabs["Archive"].updates
    monkeypatch.setenv("JOBBOT_STORE_JOBS", "sheet")
    assert mirror.main(["--force"], sh=FakeSheet()) == 0


class MissingSheet(FakeSheet):
    def worksheet(self, title):
        raise KeyError(title)  # stands in for gspread WorksheetNotFound


@pytest.mark.pg
def test_guard_missing_tab_and_force(pg_db, monkeypatch, capsys):
    owner = add_auth_user(pg_db, "g@example.com")
    monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, owner))
    monkeypatch.setenv("JOBBOT_STORE_JOBS", "pg")
    # empty to empty is a no-op, not an error
    assert mirror.main(["--tabs", "Jobs"], sh=FakeSheet()) == 0
    # empty Postgres view vs a Sheet with data: refused, untouched
    sh = FakeSheet()
    sh.tabs["Jobs"].grid = {(r, 1): "old" for r in range(1, 6)}
    assert mirror.main(["--tabs", "Jobs"], sh=sh) == 2
    err = capsys.readouterr().err
    assert "ERROR:" in err and "0 rows" in err and "4" in err and sh.tabs["Jobs"].updates == []
    seed(pg_db)  # Jobs has 2 rows now; a Sheet with 11 data rows would shrink by more than 20%
    sh.tabs["Jobs"].grid = {(r, 1): "old" for r in range(1, 13)}
    assert mirror.main(["--tabs", "Jobs"], sh=sh) == 2
    assert "ERROR:" in capsys.readouterr().err and sh.tabs["Jobs"].updates == []
    assert mirror.main(["--tabs", "Jobs", "--force"], sh=sh) == 0
    assert sh.tabs["Jobs"].updates
    # missing tab: a clear error, no traceback
    assert mirror.main(["--tabs", "Jobs"], sh=MissingSheet()) == 2
    assert "ERROR: no tab named 'Jobs'" in capsys.readouterr().err
