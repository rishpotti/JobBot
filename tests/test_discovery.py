"""Offline tests for board helpers, harvesting, and discovery."""

from __future__ import annotations

from datetime import date

from jobbot import boards
from scripts import discover_ats, harvest_boards

_real_load, _real_save = boards.load_all, boards.save_all


def test_board_from_url_shapes():
    f = boards.board_from_url
    assert f("https://job-boards.greenhouse.io/stripe/jobs/123")["slug_or_tenant"] == "stripe"
    assert f("https://job-boards.eu.greenhouse.io/agency/jobs/4844613101")["slug_or_tenant"] == "agency"
    assert f("https://boards.greenhouse.io/embed/job_app?for=x") is None
    assert f("https://jobs.lever.co/zoox/abc")["ats"] == "lever"
    assert f("https://jobs.ashbyhq.com/notion/uuid")["slug_or_tenant"] == "notion"
    assert f("https://jobs.smartrecruiters.com/WesternDigital/123-x")["slug_or_tenant"] == "WesternDigital"
    assert f("https://apply.workable.com/rokt/j/ABC/apply") == {"ats": "workable", "slug_or_tenant": "rokt", "site": ""}
    assert f("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/US-CA/x_JR1") == {
        "ats": "workday", "slug_or_tenant": "nvidia.wd5", "site": "NVIDIAExternalCareerSite"}
    assert f("https://capitalone.wd12.myworkdayjobs.com/Capital_One/job/x_R1")["site"] == "Capital_One"
    assert f("https://x.wd1.myworkdaysite.com/recruiting/x/site/job/y_R1") is None
    assert f("https://example.com/careers") is None


def test_upsert_and_record_check():
    rows = [boards.new_row("Stripe", "greenhouse", "Stripe")]
    assert boards.upsert(rows, boards.new_row("Stripe Inc", "greenhouse", "stripe")) is False
    assert boards.upsert(rows, boards.new_row("Lyft", "lever", "lyft")) is True and len(rows) == 2
    r = rows[0]
    boards.record_check(r, True, "2026-12-07")
    assert (r["active"], r["fail_count"], r["verified_date"]) == ("1", "0", "2026-12-07")
    boards.record_check(r, False)
    boards.record_check(r, False)
    assert r["active"] == "1" and r["fail_count"] == "2"
    boards.record_check(r, False)
    assert r["active"] == "0" and r["fail_count"] == "3"
    boards.record_check(r, True, "2026-12-14")
    assert r["active"] == "1" and r["fail_count"] == "0"


def test_save_load_roundtrip_stable_order(tmp_path):
    p = tmp_path / "b.csv"
    rows = [boards.new_row("Zed", "lever", "zed"), boards.new_row("Acme", "ashby", "acme"),
            boards.new_row("Beta", "ashby", "beta")]
    boards.save_all(rows, p)
    assert [r["company"] for r in boards.load_all(p)] == ["Acme", "Beta", "Zed"]
    assert b"\r\n" not in p.read_bytes()


def test_verify_uses_probe(monkeypatch):
    monkeypatch.setattr(boards, "probe", lambda b, want_name=False: (3, ""))
    assert boards.verify({"ats": "lever", "slug_or_tenant": "x"}) is True
    monkeypatch.setattr(boards, "probe", lambda b, want_name=False: (0, ""))
    assert boards.verify({"ats": "lever", "slug_or_tenant": "x"}) is False

    def boom(b, want_name=False):
        raise OSError("down")
    monkeypatch.setattr(boards, "probe", boom)
    assert boards.verify({"ats": "lever", "slug_or_tenant": "x"}) is False


def test_probe_greenhouse_and_workday(monkeypatch):
    class R:
        def __init__(self, d, s=200):
            self._d, self.status_code = d, s

        def json(self):
            return self._d

    calls = []
    monkeypatch.setattr(boards, "http_get", lambda url, **kw: calls.append(url) or (
        R({"jobs": [{"id": 1}]}) if url.endswith("/jobs") else R({"name": "Agency Co"})))
    assert boards.probe({"ats": "greenhouse", "slug_or_tenant": "agency"}, want_name=True) == (1, "Agency Co")
    assert calls[0] == "https://boards-api.greenhouse.io/v1/boards/agency/jobs"
    posted = []
    monkeypatch.setattr(boards, "http_post", lambda url, **kw: posted.append(url) or R({"total": 7, "jobPostings": []}))
    assert boards.probe({"ats": "workday", "slug_or_tenant": "nvidia.wd5", "site": "S"})[0] == 7
    assert posted == ["https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/S/jobs"]


def test_harvest_collects_and_runs(tmp_path, monkeypatch):
    class FakeList:
        def __init__(self, rows):
            self.rows = rows

        def fetch(self, log):
            return self.rows

    def row(company, url, ats="", board=""):
        return {"company": company, "url": url, "url_direct": "", "ats": ats, "board": board}

    lists = {
        "simplify": FakeList([
            row("Stripe", "https://job-boards.greenhouse.io/stripe/jobs/1"),
            row("Dead", "https://jobs.lever.co/dead/abc"),
            row("Nvidia", "https://nvidia.wd5.myworkdayjobs.com/en-US/Site/job/x_R1"),
        ]),
        "zapply": FakeList([
            row("Notion", "https://zapply.jobs/l/d/ashby-notion-uuid", "ashby", "notion"),
            row("Other", "https://example.com/x"),
        ]),
    }
    p = tmp_path / "boards.csv"
    boards.save_all([boards.new_row("Old", "lever", "old", "", "seed")], p)
    monkeypatch.setattr(boards, "load_all", lambda path=p: _real_load(path))
    monkeypatch.setattr(boards, "save_all", lambda rows, path=p: _real_save(rows, path))
    monkeypatch.setattr(harvest_boards, "_check", lambda row: row["slug_or_tenant"] != "dead")
    out = harvest_boards.run(lists=lists, today=date(2026, 12, 7))
    got = {(r["ats"], r["slug_or_tenant"]): r for r in out["rows"]}
    assert set(got) == {("lever", "old"), ("greenhouse", "stripe"), ("workday", "nvidia.wd5"), ("ashby", "notion")}
    assert got[("ashby", "notion")]["source"] == "zapply" and got[("ashby", "notion")]["active"] == "1"
    assert out["stats"]["lever"]["failed"] == 1 and out["stats"]["lever"]["rechecked_ok"] == 1


def test_slug_variants_and_name_match():
    assert discover_ats.slug_variants("Scale AI", "https://scale.com", "scale-ai")[:2] == ["scale", "scale-ai"]
    assert "acme" in discover_ats.slug_variants("Acme Technologies, Inc.")
    assert discover_ats.name_matches("Stripe, Inc.", "Stripe")
    assert not discover_ats.name_matches("Arc", "Arcadia Power")
    assert not discover_ats.name_matches("Box", "Boxer Holdings")
    assert discover_ats.domain_label("https://www.circuithub.com/") == "circuithub"
    assert discover_ats.domain_label("https://foo.co.uk") == "foo"


def test_find_boards_in_html_and_career_links():
    page = ('<a href="/careers">Careers</a> <a href="https://boards.greenhouse.io/acme">Jobs</a>'
            '<script src="https://boards.greenhouse.io/embed/job_board/js?for=embedco"></script>'
            '<a href="https://other.com/jobs">Jobs</a>')
    found = discover_ats.find_boards_in_html(page)
    assert {(b["ats"], b["slug_or_tenant"]) for b in found} == {("greenhouse", "acme"), ("greenhouse", "embedco")}
    assert discover_ats.career_links(page, "https://acme.com") == ["https://acme.com/careers"]


def test_discover_via_slugs_rejects_generic(monkeypatch):
    def probe(b, want_name=False):
        if b["ats"] == "greenhouse" and b["slug_or_tenant"] == "arc":
            return 5, "Arcadia Power"
        if b["ats"] == "lever" and b["slug_or_tenant"] == "box":
            return 9, ""
        return 0, ""
    monkeypatch.setattr(boards, "probe", probe)
    assert discover_ats.discover_via_slugs("Arc") is None          # name mismatch
    assert discover_ats.discover_via_slugs("Box") is None          # short slug, no name
    assert discover_ats.discover_via_slugs("Box", "https://box.com") == {
        "ats": "lever", "slug_or_tenant": "box", "site": ""}       # slug is the site's domain label


def test_cache_freshness():
    today = date(2026, 12, 7)
    assert discover_ats.fresh({"checked": "2026-11-20", "result": "none"}, today)
    assert not discover_ats.fresh({"checked": "2026-10-01", "result": "none"}, today)
    assert not discover_ats.fresh(None, today)


def test_discover_run_incremental(tmp_path, monkeypatch):
    p = tmp_path / "b.csv"
    boards.save_all([boards.new_row("Have", "lever", "have", "", "seed")], p)
    boards_rows = _real_load(p)
    boards_rows[0]["active"] = "1"
    saved = {}
    monkeypatch.setattr(discover_ats.boards, "load_all", lambda: boards_rows)
    monkeypatch.setattr(discover_ats.boards, "save_all", lambda rows, path=None: saved.setdefault("rows", rows))
    monkeypatch.setattr(discover_ats, "save_cache", lambda cache, path=None: saved.setdefault("cache", dict(cache)))
    monkeypatch.setattr(discover_ats, "load_cache", lambda: {"Fresh Co": {"checked": "2026-12-01", "result": "none"}})
    monkeypatch.setattr(discover_ats.yc, "load_companies", lambda: [
        {"name": "Have", "website": "", "slug": "have", "regions": "United States of America"},
        {"name": "Fresh Co", "website": "", "slug": "fresh", "regions": "United States of America"},
        {"name": "Newco", "website": "https://newco.io", "slug": "newco", "regions": "United States of America"},
    ])
    monkeypatch.setattr(discover_ats, "discover_one", lambda t: {"ats": "ashby", "slug_or_tenant": "newco", "site": ""})
    summary = discover_ats.run(only="yc", today=date(2026, 12, 7))
    assert summary["checked"] == 1 and summary["found"] == 1
    assert summary["yc_us_total"] == 3 and summary["yc_us_with_board"] == 2
    assert saved["cache"]["Newco"]["result"] == "found"
    assert any(r["slug_or_tenant"] == "newco" and r["source"] == "discovery" for r in saved["rows"])


def test_hosted_page_name(monkeypatch):
    monkeypatch.setattr(discover_ats, "_get_text", lambda url: "<html><title>Artisan Jobs</title></html>")
    assert discover_ats.hosted_page_name("ashby", "artisan") == "Artisan"
    monkeypatch.setattr(discover_ats, "_get_text", lambda url: "<title>Zoox</title>")
    assert discover_ats.hosted_page_name("lever", "zoox") == "Zoox"
    assert discover_ats.hosted_page_name("greenhouse", "x") == ""
