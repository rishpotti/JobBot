"""PgWorksheet / SyncCache / HybridSheet (jobbot/store/jobs_pg.py) against the shared test Postgres."""

from __future__ import annotations

import json
import threading
from datetime import timedelta

import pytest
from pgutil import add_auth_user, agent_dsn

from jobbot.companies import CompanyMatcher
from jobbot.sinks import sheet as sink
from jobbot.store import jobs_pg, pg
from jobbot.store.jobs_pg import HybridSheet, PgWorksheet, SyncCache

pytestmark = pytest.mark.pg

H = sink.JOBS_COLUMNS
MATCHER = CompanyMatcher([{"name": "Acme", "category": "big", "priority": False}])


def row(key: str, **kw) -> list[str]:
    base = {"job_key": key, "company": f"Co {key}", "title": f"Title {key}", "description": f"desc {key}",
            "status": "new", "scraped_at": "2026-06-10T08:00:00Z"}
    base.update(kw)
    return [base.get(c, "") for c in H]


@pytest.fixture
def env(pg_db, monkeypatch, tmp_path):
    owner = add_auth_user(pg_db, "owner@example.com")
    monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, owner))
    monkeypatch.setenv(jobs_pg.CACHE_ENV, "")  # no disk cache unless a test asks
    jobs_pg.reset_caches()
    yield pg_db
    pg.close_all()
    jobs_pg.reset_caches()


@pytest.fixture
def ws(env):
    return PgWorksheet("Jobs"), PgWorksheet("Archive")


def admin(env, sql: str, params=()):
    import psycopg

    with psycopg.connect(env, autocommit=True) as conn:
        return conn.execute(sql, params).fetchall() if sql.lstrip().lower().startswith("select") else conn.execute(
            sql, params)


def keys(w) -> list[str]:
    return [r[0] for r in w.get_all_values()[1:]]


# ── reads and appends ────────────────────────────────────────────────────────

def test_append_and_read_shapes(ws):
    jobs, arch = ws
    assert jobs.title == "Jobs" and jobs.col_count == len(H) and not hasattr(jobs, "id")
    assert not hasattr(jobs, "spreadsheet")
    assert jobs.get_all_values() == [H] and jobs.row_values(2) == [] and jobs.col_values(1) == ["job_key"]
    jobs.append_rows([row("a", title="T1", salary_min=85.0, is_priority=True), ["b", "", "", "Co", "T"][:5]])
    jobs.append_row(row("c"))
    grid = jobs.get_all_values()
    assert grid[0] == H and [r[0] for r in grid[1:]] == ["a", "b", "c"]
    assert all(len(r) == len(H) and all(isinstance(c, str) for c in r) for r in grid)
    assert grid[1][H.index("salary_min")] == "85" and grid[1][H.index("is_priority")] == "TRUE"
    assert jobs.row_values(1) == H and jobs.row_values(3)[0] == "b" and jobs.row_values(9) == []
    assert jobs.col_values(H.index("title") + 1) == ["title", "T1", "T", "Title c"]
    assert jobs.get_all_records(numericise_ignore=["all"])[1]["company"] == "Co"
    assert jobs.columns(["job_key", "title"]) == [["a", "T1"], ["b", "T"], ["c", "Title c"]]
    assert arch.get_all_values() == [H]
    with pytest.raises(ValueError):
        jobs.columns(["nope"])
    with pytest.raises(ValueError):
        jobs.col_values(0)
    with pytest.raises(ValueError):
        PgWorksheet("Outreach")


def test_append_errors_write_nothing(ws, env):
    jobs, _ = ws
    jobs.append_rows([row("a")])
    with pytest.raises(ValueError, match="already has"):
        jobs.append_rows([row("n1"), row("a")])
    with pytest.raises(ValueError, match="twice"):
        jobs.append_rows([row("x"), row("x")])
    with pytest.raises(ValueError, match="job_key"):
        jobs.append_rows([row("")])
    with pytest.raises(ValueError, match="cells"):
        jobs.append_rows([row("y") + ["extra"]])
    assert keys(jobs) == ["a"] and admin(env, "select count(*) from public.postings")[0][0] == 1
    jobs.append_rows([])  # nothing to do


def test_append_reuses_an_existing_posting(ws, env):
    jobs, _ = ws
    admin(env, "insert into public.postings (job_key, company, title) values ('p1', 'Shared Co', 'Shared')")
    jobs.append_rows([row("p1", company="Mine", status="rated")])
    got = jobs.get_all_values()[1]
    assert got[H.index("company")] == "Shared Co" and got[H.index("status")] == "rated"  # posting columns untouched
    assert admin(env, "select count(*) from public.postings")[0][0] == 1


def test_batch_update_cells_and_errors(ws, env):
    jobs, _ = ws
    jobs.append_rows([row("a"), row("b")])
    jobs.batch_update([{"range": "V2", "values": [["ready"]]}, {"range": "D2", "values": [["NewCo"]]},
                       {"range": "W3", "values": [[7.0]]}, {"range": "X3", "values": [[None]]}],
                      value_input_option="RAW")  # no read yet: it reads the key column first
    grid = jobs.get_all_values()
    assert grid[1][H.index("status")] == "ready" and grid[1][H.index("company")] == "NewCo"
    assert grid[2][H.index("fit_score")] == "7" and grid[2][H.index("pay_score")] == ""
    before = jobs.get_all_values()
    for bad in ("A2", "A1", "V1", "V9", "ZZ2", "V2:W3", "nonsense"):
        with pytest.raises(ValueError):
            jobs.batch_update([{"range": "V2", "values": [["changed"]]}, {"range": bad, "values": [["x"]]}])
        assert jobs.get_all_values() == before  # atomic: the valid first cell was not written either
    with pytest.raises(ValueError):
        jobs.batch_update([{"range": "V2", "values": [["a", "b"]]}])
    jobs.batch_update([])


def test_batch_update_uses_the_last_read_row_map(ws):
    jobs, _ = ws
    jobs.append_rows([row("a"), row("b")])
    jobs.col_values(1)  # map: row 2 = a, row 3 = b
    jobs.append_rows([row("c")])
    other = PgWorksheet("Jobs")
    other.append_rows([row("d")])
    with pytest.raises(ValueError, match="beyond"):
        jobs.batch_update([{"range": "V4", "values": [["x"]]}])  # c is not in the map until the next read
    jobs.row_values(2)
    jobs.batch_update([{"range": "V4", "values": [["x"]]}])
    assert jobs.get_all_values()[3][H.index("status")] == "x"


def test_archive_move_and_delete_rules(ws, env):
    jobs, arch = ws
    jobs.append_rows([row("a", description="long text"), row("b"), row("c")])
    jobs.get_all_values()
    with pytest.raises(RuntimeError, match="still active"):
        jobs.delete_rows(3)
    arch.append_rows([row("b", status="skip"), row("z", status="expired", description="gone")])
    assert keys(arch) == ["b", "z"]  # (no Jobs re-read here: the delete uses the map of the last Jobs read)
    assert admin(env, "select count(*) from public.postings")[0][0] == 4
    jobs.delete_rows(3)  # b is archived: the delete is a no-op and the rows below shift up
    jobs.batch_update([{"range": "V3", "values": [["x"]]}])
    assert jobs.get_all_values()[2][H.index("status")] == "x" and keys(jobs) == ["a", "c"]
    assert all(r[H.index("description")] == "" for r in arch.get_all_values()[1:])
    assert admin(env, "select description from public.postings where job_key = 'z'")[0][0] == "gone"
    assert jobs.get_all_values()[1][H.index("description")] == "long text"
    with pytest.raises(RuntimeError, match="never deleted"):
        arch.delete_rows(2)
    with pytest.raises(ValueError):
        jobs.delete_rows(1)
    with pytest.raises(ValueError):
        jobs.delete_rows(9)
    assert admin(env, "select count(*) from public.user_jobs")[0][0] == 4  # nothing was ever deleted


def test_noops_and_header_update(ws):
    jobs, _ = ws
    jobs.update(values=[["job_key", "status"]], range_name="A1")
    jobs.add_cols(2)
    jobs.freeze(rows=1)
    for bad in ({"values": [["brand_new_col"]], "range_name": "A1"}, {"values": [["x"]], "range_name": "A5"},
                {"values": [["job_key"]]}):
        with pytest.raises(NotImplementedError):
            jobs.update(**bad)


# ── SyncCache ────────────────────────────────────────────────────────────────

def test_delta_merges_other_writers(ws, env):
    jobs, arch = ws
    jobs.append_rows([row("a"), row("b")])
    assert keys(jobs) == ["a", "b"]
    sync = jobs.sync
    admin(env, "update public.user_jobs set status = 'rated' where posting_id = (select id from public.postings "
               "where job_key = 'a')")
    admin(env, "update public.postings set company = 'Renamed' where job_key = 'b'")
    owner = admin(env, "select user_id from public.user_jobs limit 1")[0][0]
    admin(env, "insert into public.postings (job_key, description) values ('n', 'x')")
    admin(env, "insert into public.user_jobs (user_id, posting_id, archived_at) select %s, id, now() from "
               "public.postings where job_key = 'n'", (str(owner),))
    grid = jobs.get_all_values()
    assert grid[1][H.index("status")] == "rated" and grid[2][H.index("company")] == "Renamed"
    assert keys(arch) == ["n"] and sync.high_water is not None
    full_at = sync.full_at
    assert keys(jobs) == ["a", "b"] and sync.full_at == full_at  # an unchanged delta is not a reload


def test_full_reload_after_24_hours(ws, env, monkeypatch):
    jobs, _ = ws
    jobs.append_rows([row("a")])
    jobs.get_all_values()
    sync = jobs.sync
    first = sync.full_at
    admin(env, "update public.user_jobs set status = 'x'")
    real = jobs_pg._utcnow
    monkeypatch.setattr(jobs_pg, "_utcnow", lambda: real() + timedelta(hours=25))
    assert jobs.get_all_values()[1][H.index("status")] == "x" and sync.full_at > first


def test_disk_cache_round_trip(ws, env, tmp_path, monkeypatch):
    monkeypatch.setenv(jobs_pg.CACHE_ENV, str(tmp_path / "cache"))
    jobs, _ = ws
    jobs.append_rows([row("a"), row("b")])
    jobs.get_all_values()
    files = list((tmp_path / "cache").glob("jobs-*.pkl"))
    assert len(files) == 1 and len(files[0].stem) == len("jobs-") + 12
    admin(env, "update public.user_jobs set status = 'later' where posting_id = (select id from public.postings "
               "where job_key = 'b')")
    fresh = SyncCache(pg._dsn())
    with monkeypatch.context() as m:
        m.setattr(SyncCache, "_full", lambda self: pytest.fail("a warm disk cache needs only a delta"))
        view = PgWorksheet("Jobs", fresh).get_all_values()
    assert [r[0] for r in view[1:]] == ["a", "b"] and view[2][H.index("status")] == "later"
    files[0].write_bytes(b"not a pickle")
    corrupt = SyncCache(pg._dsn())
    assert [r[0] for r in PgWorksheet("Jobs", corrupt).get_all_values()[1:]] == ["a", "b"]
    assert not list((tmp_path / "cache").glob("*.tmp"))


# ── HybridSheet and the sheet.py read paths ──────────────────────────────────

class RealWS:
    def __init__(self, title, rows):
        self.title, self.rows = title, rows


class RealSheet:
    def __init__(self, titles=("Jobs", "Questions", "Outreach", "Archive")):
        self.tabs = [RealWS(t, [[t, "from-google"]]) for t in titles]
        self.calls = []
        self.opened = 0

    def worksheets(self):
        return self.tabs

    def values_batch_get(self, ranges, **kw):
        self.calls.append(list(ranges))
        return {"valueRanges": [{"values": [[r.strip("'"), "real"]]} for r in ranges]}

    def add_worksheet(self, title, rows=None, cols=None):
        self.tabs.append(RealWS(title, []))
        return self.tabs[-1]

    custom = "attr"


def test_hybrid_sheet(env):
    real = RealSheet()
    calls = []

    def opener():
        calls.append(1)
        return real

    sh = HybridSheet(opener)
    assert not calls  # lazy
    tabs = sh.worksheets()
    assert [w.title for w in tabs] == ["Jobs", "Questions", "Outreach", "Archive"]
    assert isinstance(tabs[0], PgWorksheet) and isinstance(tabs[3], PgWorksheet) and tabs[1] is real.tabs[1]
    assert sh.worksheets()[0] is tabs[0] and sh.custom == "attr" and len(calls) == 1
    sh.worksheets()[0].append_rows([row("a")])
    got = sh.values_batch_get(["'Jobs'", "'Questions'", "'Archive'", "'Outreach'"], majorDimension="ROWS")
    vr = got["valueRanges"]
    assert vr[0]["values"][1][0] == "a" and vr[2]["values"] == [H]
    assert vr[1]["values"] == [["'Questions'".strip("'"), "real"]] and vr[3]["values"][0][0] == "Outreach"
    assert real.calls == [["'Questions'", "'Outreach'"]]
    assert sh.add_worksheet("Jobs", rows=10, cols=5) is tabs[0] and sh.add_worksheet("Extra").title == "Extra"
    assert sh.values_batch_get(["'Jobs'"])["valueRanges"][0]["values"][0] == H and len(real.calls) == 1
    with pytest.raises(AttributeError):
        sh._missing  # noqa: B018
    bare = HybridSheet(lambda: RealSheet(("Questions",)))
    assert [w.title for w in bare.worksheets()] == ["Questions", "Jobs", "Archive"]


def test_sheet_read_paths_use_columns_only(env, monkeypatch):
    sh = HybridSheet(RealSheet)
    jobs = sh.worksheets()[0]
    jobs.append_rows([row("a", company="Acme", title="ML Engineer", location="Austin, TX", status="rated"),
                      row("b", company="Acme", title="Data Scientist", location="NYC", status="applied")])
    sh.worksheets()[3].append_rows([row("old", company="Acme", title="Old Role", status="skip")])
    new = [{"job_key": "n1", "company": "Acme", "title": "ML Engineer", "location": "Denver, CO"},
           {"job_key": "n2", "company": "Acme", "title": "Data Scientist", "location": "Boston, MA"},
           {"job_key": "n3", "company": "Acme", "title": "Fresh", "location": "X"}]
    with monkeypatch.context() as m:
        m.setattr(PgWorksheet, "get_all_values", lambda self: pytest.fail("whole-tab download"))
        assert sink.existing_keys(sh) == {"a", "b", "old"}
        found = sink.existing_title_keys(sh, MATCHER)
        kept, dropped = sink.drop_known_roles(sh, new, MATCHER)
    assert {v[2]: (v[0], v[1], v[3]) for v in found.values()} == {
        "a": ("Jobs", 2, "rated"), "b": ("Jobs", 3, "applied"), "old": ("Archive", 2, "skip")}
    assert [j["job_key"] for j in kept] == ["n3"] and dropped == 2
    rows = {r[0]: r[H.index("location")] for r in jobs.get_all_values()[1:]}
    assert rows == {"a": "Austin, TX; Denver, CO", "b": "NYC"}  # applied rows keep their location


# ── fix round 1 ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("sql,col,want", [
    ("update public.user_jobs set status = 'late' where posting_id = (select id from public.postings "
     "where job_key = 'a')", "status", "late"),
    ("update public.postings set description = 'backfilled' where job_key = 'a'", "description", "backfilled")])
def test_late_commit_is_caught_by_the_consistency_check(ws, env, monkeypatch, sql, col, want):
    import psycopg

    monkeypatch.setattr(jobs_pg, "OVERLAP", timedelta(0))  # the stamp falls outside any overlap, as after minutes
    jobs, _ = ws
    jobs.append_rows([row("a"), row("b")])
    jobs.get_all_values()
    with psycopg.connect(env) as slow:  # commits on exit
        slow.execute(sql)  # stamped now, committed after another row's later stamp was read
        admin(env, "update public.user_jobs set status = 'b2' where posting_id = (select id from public.postings "
                   "where job_key = 'b')")
        grid = jobs.get_all_values()
        assert grid[2][H.index("status")] == "b2" and grid[1][H.index(col)] != want
    assert jobs.get_all_values()[1][H.index(col)] == want


def test_archive_append_applies_the_rows_values(ws):
    jobs, arch = ws
    jobs.append_rows([row("a", status="ready")])
    arch.append_rows([row("a", status="expired", my_notes="changed")])
    got = arch.get_all_values()[1]
    assert got[H.index("status")] == "expired" and got[H.index("my_notes")] == "changed"
    arch.append_rows([row("a", status="other")])  # already archived: left alone
    assert arch.get_all_values()[1][H.index("status")] == "expired"


def test_disk_cache_is_per_owner_and_database(ws, env, tmp_path, monkeypatch):
    monkeypatch.setenv(jobs_pg.CACHE_ENV, str(tmp_path / "cache"))
    jobs, _ = ws
    jobs.append_rows([row("a")])
    jobs.get_all_values()
    first = SyncCache(pg._dsn())
    first.refresh()
    assert first.identity().count("/") == 2 and first.identity() == jobs.sync.identity()
    other = add_auth_user(env, "second@example.com")
    admin(env, "update jobbot_private.agent_owners set user_id = %s where role_name = 'jobbot_agent'", (other,))
    pg.close_all()
    relinked = SyncCache(pg._dsn())
    assert relinked.identity() != first.identity()
    relinked.refresh()
    assert relinked.rows == {} and len(list((tmp_path / "cache").glob("jobs-*.pkl"))) == 2
    mine, theirs = relinked._path(), first._path()
    assert mine != theirs and theirs.exists()
    mine.write_bytes(theirs.read_bytes())  # the other owner's snapshot under this owner's file name
    forged = SyncCache(pg._dsn())
    assert not forged._load_disk() and forged.rows == {}


def test_row_map_is_per_thread(ws, env):
    jobs, arch = ws
    jobs.append_rows([row("a"), row("b"), row("c")])
    read, shifted, errors = threading.Event(), threading.Event(), []

    def writer():
        try:
            jobs.get_all_values()  # this thread's map: a, b, c
            read.set()
            shifted.wait(5)
            jobs.batch_update([{"range": "V2", "values": [["mine"]]}])
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    t = threading.Thread(target=writer)
    t.start()
    read.wait(5)
    arch.append_rows([row("a")])
    assert [r[0] for r in jobs.get_all_values()[1:]] == ["b", "c"]  # this thread's map has shifted
    shifted.set()
    t.join(10)
    assert not errors
    status = dict(admin(env, "select p.job_key, u.status from public.user_jobs u join public.postings p "
                              "on p.id = u.posting_id"))
    assert status["a"] == "mine" and status["b"] == "new"


def test_fresh_process_never_downloads_other_descriptions(ws, env, monkeypatch):
    jobs, _ = ws
    jobs.append_rows([row(f"old{i}", description="BIGTEXT" * 50, scraped_at="2026-01-01T00:00:00Z", company="Acme",
                          title=f"Role {i}") for i in range(5)])
    jobs_pg.reset_caches()
    returned: list = []
    real_run, real_tx = pg._run, jobs_pg._transaction

    def spy_run(*a, **kw):
        out = real_run(*a, **kw)
        returned.append(out)
        return out

    class Cur:
        def __init__(self, cur):
            self.cur = cur

        def fetchall(self):
            out = self.cur.fetchall()
            returned.append(out)
            return out

        def __getattr__(self, name):
            return getattr(self.cur, name)

    monkeypatch.setattr(pg, "_run", spy_run)
    monkeypatch.setattr(jobs_pg, "_transaction", lambda fn: real_tx(lambda cur: fn(Cur(cur))))
    sh = HybridSheet(RealSheet)
    new = {"job_key": "new1", "company": "Fresh", "title": "Brand new", "location": "NYC", "description": "NEWTEXT",
           "scraped_at": "2026-06-10T08:00:00Z"}
    assert sink.existing_keys(sh) == {f"old{i}" for i in range(5)}
    assert sink.append_jobs(sh, [new]) == 1
    kept, dropped = sink.drop_known_roles(sh, [{"job_key": "x", "company": "Acme", "title": "Role 1",
                                               "location": "Rome"}], MATCHER)
    recent = sink.read_jobs_since(sh, "2026-06-01")
    assert dropped == 1 and [r["job_key"] for r in recent] == ["new1"] and recent[0]["description"] == "NEWTEXT"
    assert "BIGTEXT" not in json.dumps(returned, default=str)
    assert not jobs.sync._loaded and not sh.worksheets()[0].sync._loaded


def test_own_write_is_not_downloaded_again(ws, monkeypatch):
    jobs, _ = ws
    jobs.append_rows([row("w1", description="BIGTEXT" * 50, company="Acme", title="T")])
    jobs.get_all_values()
    fetched: list[str] = []
    real_run = pg._run

    def spy_run(sql, *a, **kw):
        fetched.append(str(sql))
        return real_run(sql, *a, **kw)

    monkeypatch.setattr(pg, "_run", spy_run)
    from scripts.sheet_mirror import col_letter

    jobs.batch_update([{"range": f"{col_letter(jobs_pg.HEADER.index('status') + 1)}2", "values": [["mine"]]}])
    jobs.get_all_values()
    assert not any("p.id = any" in q for q in fetched)
