from __future__ import annotations

from datetime import date

import pytest

from jobbot.companies import CompanyMatcher
from jobbot.sinks import supabase as sb

MATCHER = CompanyMatcher([{"name": "Acme", "category": "x", "priority": "0"}])
TODAY = date(2026, 12, 7)


def hist(rows):
    h = sb.History()
    for r in rows:
        h.add_row(r, MATCHER)
    return h


def job(**kw):
    base = {"job_key": "linkedin:9", "company": "Acme", "title": "ML Engineer",
            "location": "Boston, MA", "url": "https://x.com/a", "url_direct": ""}
    return {**base, **kw}


def test_seen_by_key():
    h = hist([{"job_key": "linkedin:9", "scraped_date": "2026-01-01"}])
    assert h.is_seen(job(), MATCHER, TODAY)
    assert not h.is_seen(job(job_key="linkedin:10"), MATCHER, TODAY)


def test_seen_by_url_canonical_and_direct():
    h = hist([{"job_key": "x:1", "job_url": "https://X.com/a/?utm_source=z",
               "scraped_date": "2026-01-01"}])
    assert h.is_seen(job(job_key="n:1"), MATCHER, TODAY)
    assert h.is_seen(job(job_key="n:2", url="https://other.com/q", url_direct="https://x.com/a"),
                     MATCHER, TODAY)


def test_merge_key_window():
    row = {"job_key": "old:1", "company": "Acme", "title": "ML Engineer",
           "location": "Boston, MA", "scraped_date": "2026-11-20"}
    h = hist([row])
    other = job(job_key="n:3", url="https://y.com/b")
    assert h.is_seen(other, MATCHER, TODAY)  # 17 days
    row2 = {**row, "scraped_date": "2026-10-01"}
    assert not hist([row2]).is_seen(other, MATCHER, TODAY)  # 67 days


def test_merge_key_keeps_latest_date():
    h = hist([
        {"job_key": "a", "company": "Acme", "title": "ML Engineer", "location": "Boston, MA",
         "scraped_date": "2026-10-01"},
        {"job_key": "b", "company": "Acme", "title": "ML Engineer", "location": "Boston, MA",
         "scraped_date": "2026-12-01"},
    ])
    assert h.is_seen(job(job_key="n:4", url="https://z.com/"), MATCHER, TODAY)


class FakeLog:
    def __init__(self):
        self.stages = []

    def stage(self, name, n):
        self.stages.append((name, n))


def test_drop_seen_logs_stage():
    h = hist([{"job_key": "linkedin:9", "scraped_date": "2026-01-01"}])
    log = FakeLog()
    kept = sb.drop_seen([job(), job(job_key="n:1", title="Other", url="https://q.com/")], h,
                        MATCHER, log)
    assert [j["job_key"] for j in kept] == ["n:1"]
    assert log.stages == [("after_history", 1)]


class FakeQuery:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def select(self, *_):
        return self

    def order(self, col):
        self.store.setdefault("orders", []).append(col)
        return self

    def range(self, a, b):
        self.store["ranges"].append((a, b))
        self.page = self.store["pages"][len(self.store["ranges"]) - 1]
        return self

    def upsert(self, recs, **kw):
        self.store["upserts"].append((recs, kw))
        return self

    def execute(self):
        class R:
            pass

        r = R()
        r.data = getattr(self, "page", None)
        return r


class FakeClient:
    def __init__(self, pages=()):
        self.store = {"ranges": [], "upserts": [], "pages": list(pages)}

    def table(self, name):
        return FakeQuery(self.store, name)


def test_load_history_paginates():
    full = [{"job_key": f"k:{i}"} for i in range(1000)]
    c = FakeClient([full, [{"job_key": "last"}]])
    h = sb.load_history(c, MATCHER)
    assert c.store["ranges"] == [(0, 999), (1000, 1999)]
    assert c.store["orders"] == ["job_key", "job_key"]  # stable paging
    assert len(h.keys) == 1001



class FlakyQuery:
    def __init__(self, errors):
        self.errors, self.calls = list(errors), 0

    def execute(self):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return "ok"


def test_history_read_retries_a_timeout_then_succeeds(monkeypatch):
    import httpx

    waits = []
    monkeypatch.setattr(sb, "_sleep", waits.append)
    q = FlakyQuery([httpx.ReadTimeout("The read operation timed out"), httpx.ConnectError("reset")])
    assert sb._execute_retrying(q) == "ok"
    assert q.calls == 3 and waits == [10.0, 30.0]


def test_history_read_gives_up_after_the_last_wait(monkeypatch):
    import httpx

    monkeypatch.setattr(sb, "_sleep", lambda s: None)
    q = FlakyQuery([httpx.ReadTimeout("t")] * 5)
    with pytest.raises(httpx.ReadTimeout):
        sb._execute_retrying(q)
    assert q.calls == 3


def test_history_read_does_not_retry_a_client_error(monkeypatch):
    class APIError(Exception):
        code = "42501"

    monkeypatch.setattr(sb, "_sleep", lambda s: pytest.fail("slept"))
    q = FlakyQuery([APIError("permission denied")])
    with pytest.raises(APIError):
        sb._execute_retrying(q)
    assert q.calls == 1

def test_write_history_chunks_and_conflict():
    c = FakeClient()
    jobs = [job(job_key=f"k:{i}", source="linkedin", description="d" * 50000) for i in range(501)]
    sb.write_history(c, jobs)
    ups = c.store["upserts"]
    assert [len(r) for r, _ in ups] == [500, 1]
    assert ups[0][1] == {"on_conflict": "job_key", "ignore_duplicates": True}
    rec = ups[0][0][0]
    assert rec["source"] == "scraper" and rec["status"] == "pending" and rec["site"] == "linkedin"
    assert len(rec["description"]) == 45000
