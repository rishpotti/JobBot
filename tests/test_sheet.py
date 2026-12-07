from __future__ import annotations

from jobbot import config
from jobbot.sinks import sheet


class FakeWS:
    def __init__(self, title, rows=None):
        self.title = title
        self.rows = rows or []
        self.col_count = 26
        self.appended = []
        self.frozen = None

    def update_title(self, t):
        self.title = t

    def get_all_values(self):
        return self.rows

    def row_values(self, n):
        return list(self.rows[n - 1]) if len(self.rows) >= n else []

    def col_values(self, n):
        return [r[n - 1] for r in self.rows if len(r) >= n]

    def update(self, values, range_name):
        if range_name == "A1":
            row = list(values[0])
            if self.rows:
                self.rows[0] = row
            else:
                self.rows.append(row)
        else:  # append columns to header row
            self.rows[0] = self.rows[0] + list(values[0])

    def add_cols(self, n):
        self.col_count += n

    def freeze(self, rows):
        self.frozen = rows

    def append_rows(self, rows, value_input_option=None, **kw):
        self.appended.append((rows, value_input_option))
        self.rows.extend(rows)

    def get_all_records(self, **kw):
        head = self.rows[0]
        return [dict(zip(head, r, strict=False)) for r in self.rows[1:]]


class FakeSheet:
    def __init__(self, tabs):
        self.tabs = tabs

    def worksheets(self):
        return list(self.tabs)

    def add_worksheet(self, title, rows, cols):
        ws = FakeWS(title)
        ws.col_count = cols
        self.tabs.append(ws)
        return ws


def tab(sh, title):
    return next(w for w in sh.tabs if w.title == title)


def test_scraper_columns_prefix():
    assert sheet.SCRAPER_COLUMNS[0] == "job_key"
    assert sheet.SCRAPER_COLUMNS[-1] == "description"
    assert sheet.JOBS_COLUMNS[: len(sheet.SCRAPER_COLUMNS)] == sheet.SCRAPER_COLUMNS


def test_job_to_row_maps_by_header():
    job = {
        "job_key": "greenhouse:1", "company": "Acme", "title": "ML Engineer",
        "is_priority": True, "flags": ["clearance", "citizenship"],
        "salary_min": 120000.0, "salary_max": None, "description": "x" * 50000,
    }
    row = sheet.job_to_row(job, ["title", "job_key", "is_priority", "flags", "salary_min",
                                 "salary_max", "status", "description", "unknown_col"])
    assert row[:7] == ["ML Engineer", "greenhouse:1", "TRUE", "clearance, citizenship",
                       120000, "", "new"]
    assert isinstance(row[4], int)
    assert len(row[7]) == config.DESCRIPTION_MAX_CHARS
    assert row[8] == ""
    assert sheet.job_to_row({"is_priority": False}, ["is_priority"]) == ["FALSE"]


def test_ensure_tabs_renames_sheet1_and_creates_others():
    sh = FakeSheet([FakeWS("Sheet1")])
    sheet.ensure_tabs(sh)
    assert [w.title for w in sh.tabs] == ["Jobs", "Outreach", "Questions", "Runs", "Archive"]
    assert tab(sh, "Jobs").rows[0] == sheet.JOBS_COLUMNS
    assert tab(sh, "Runs").rows[0] == sheet.RUNS_COLUMNS
    assert tab(sh, "Runs").frozen == 1


def test_ensure_tabs_keeps_nonempty_sheet1():
    sh = FakeSheet([FakeWS("Sheet1", [["a"]])])
    sheet.ensure_tabs(sh)
    assert "Sheet1" in [w.title for w in sh.tabs]
    assert "Jobs" in [w.title for w in sh.tabs]


def test_ensure_tabs_appends_missing_columns_without_reordering():
    jobs = FakeWS("Jobs", [["job_key", "my_extra", "company"]])
    sh = FakeSheet([jobs])
    sheet.ensure_tabs(sh)
    head = jobs.rows[0]
    assert head[:3] == ["job_key", "my_extra", "company"]
    assert set(sheet.JOBS_COLUMNS) <= set(head)
    assert len(head) == len(set(head))


def test_append_jobs_skips_existing_and_uses_raw():
    sh = FakeSheet([])
    sheet.ensure_tabs(sh)
    jobs_ws = tab(sh, "Jobs")
    tab(sh, "Archive").rows.append(["greenhouse:2"])
    jobs_ws.rows.append(["greenhouse:1"])
    new = [
        {"job_key": "greenhouse:1", "title": "dup"},
        {"job_key": "greenhouse:2", "title": "archived"},
        {"job_key": "lever:3", "title": "T", "description": "=HYPERLINK(1)"},
        {"job_key": "lever:3", "title": "dup in batch"},
    ]
    assert sheet.append_jobs(sh, new) == 1
    rows, opt = jobs_ws.appended[0]
    assert opt == "RAW"
    h = sheet.JOBS_COLUMNS
    assert rows[0][h.index("job_key")] == "lever:3"
    assert rows[0][h.index("status")] == "new"
    assert rows[0][h.index("scraped_at")]


def test_append_jobs_chunks_by_rows(monkeypatch):
    monkeypatch.setattr(config, "SHEET_CHUNK_ROWS", 3)
    sh = FakeSheet([])
    sheet.ensure_tabs(sh)
    jobs = [{"job_key": f"k:{i}"} for i in range(7)]
    assert sheet.append_jobs(sh, jobs) == 7
    assert [len(r) for r, _ in tab(sh, "Jobs").appended] == [3, 3, 1]


def test_append_jobs_chunks_by_bytes(monkeypatch):
    monkeypatch.setattr(config, "SHEET_CHUNK_BYTES", 1000)
    sh = FakeSheet([])
    sheet.ensure_tabs(sh)
    jobs = [{"job_key": f"k:{i}", "description": "d" * 400} for i in range(5)]
    assert sheet.append_jobs(sh, jobs) == 5
    sizes = [len(r) for r, _ in tab(sh, "Jobs").appended]
    assert sum(sizes) == 5 and max(sizes) < 5


def test_read_jobs_since():
    sh = FakeSheet([])
    sheet.ensure_tabs(sh)
    ws = tab(sh, "Jobs")
    h = sheet.JOBS_COLUMNS
    for key, ts in (("a", "2026-12-01T00:00:00Z"), ("b", "2026-12-06T00:00:00Z")):
        r = [""] * len(h)
        r[0], r[1] = key, ts
        ws.rows.append(r)
    got = sheet.read_jobs_since(sh, "2026-12-05T00:00:00Z")
    assert [r["job_key"] for r in got] == ["b"]
