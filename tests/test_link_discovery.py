"""--resolve-links: board discovery by company name, title matching, board cache, probe cap, ordering (all mocked)."""

from __future__ import annotations

import json

import pytest
from test_sheet_cli import NOW, FakeSheet, job

from scripts import backfill_text as b

INDEED = "https://www.indeed.com/viewjob?jk=abc"


class JR:
    def __init__(self, data=None, code=200, text="", url=""):
        self._d, self.status_code, self.text, self.url = data, code, text, url

    def json(self):
        return self._d


class Net:
    """Routes mocked GET/POST by exact URL; anything else is a 404. Records every URL requested."""

    def __init__(self):
        self.get_map: dict[str, JR] = {}
        self.post_map: dict[str, JR] = {}
        self.calls: list[str] = []

    def get(self, url, **kw):
        self.calls.append(url)
        return self.get_map.get(url, JR(None, 404))

    def post(self, url, **kw):
        self.calls.append(url)
        return self.post_map.get(url, JR(None, 404))


@pytest.fixture
def net(tmp_path, monkeypatch):
    n = Net()
    monkeypatch.setattr(b.q, "now", lambda: NOW)
    monkeypatch.setattr(b, "_sleep", lambda s: None)
    monkeypatch.setattr(b, "HOST_DELAY", 0)
    monkeypatch.setattr(b, "LINK_STATE_FILE", tmp_path / "links.json")
    monkeypatch.setattr(b, "BOARD_CACHE_FILE", tmp_path / "board_cache.json")
    monkeypatch.setattr(b, "_load_known", lambda: {})
    monkeypatch.setattr(b, "http_get", n.get)
    monkeypatch.setattr(b, "http_post", n.post)
    return n


def indeed(key, company, title, **kw):
    return job(key, company=company, title=title, url=INDEED, status="ready", **{"ats": "", **kw})


GH_LIST = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"


def gh_board(net, posts, slug="acme"):
    net.get_map[f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"] = JR({"jobs": posts})
    for p in posts:
        net.get_map[f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{p['id']}"] = JR(
            {"absolute_url": p["absolute_url"], "title": p["title"], "content": "<p>Acme Corp builds things</p>"})


def post(pid, title, loc="New York, NY", slug="acme"):
    return {"id": pid, "title": title, "location": {"name": loc},
            "absolute_url": f"https://boards.greenhouse.io/{slug}/jobs/{pid}"}


# ── slug candidates ──────────────────────────────────────────────────────────

def test_slug_candidates_strip_suffixes_and_add_first_word():
    c = b.slug_candidates("Acme Data Labs, Inc.")
    assert c[:3] == ["acmedata", "acme-data", "acme"]
    assert b.slug_candidates("Stripe")[0] == "stripe"
    assert b.slug_candidates("Foo & Bar LLC")[:2] == ["fooandbar", "foo-and-bar"]
    assert b.slug_candidates("") == []
    assert b.is_weak_slug("American Express", "american")
    assert not b.is_weak_slug("Acme Corp", "acme")


# ── matching ─────────────────────────────────────────────────────────────────

def test_titles_match_and_seniority_guard():
    assert b.titles_match("Software Engineer", "Software Engineer (Remote)")
    assert b.titles_match("Data Scientist, ML", "ML Data Scientist")
    assert not b.titles_match("Senior Software Engineer", "Software Engineer")
    assert not b.titles_match("Sr. Analyst", "Analyst")
    assert b.titles_match("Sr. Analyst", "Senior Analyst")
    assert not b.titles_match("Analyst II", "Analyst")
    assert not b.titles_match("Software Engineer", "Product Designer")


def test_match_posting_unique_ambiguous_and_location():
    row = {"title": "Software Engineer", "location": "Austin, TX"}
    one = [{"id": "1", "title": "Software Engineer", "location": "Austin, Texas"},
           {"id": "2", "title": "Senior Software Engineer", "location": "Austin, Texas"}]
    assert b.match_posting(row, one)["id"] == "1"
    two = [{"id": "1", "title": "Software Engineer", "location": "New York, NY"},
           {"id": "2", "title": "Software Engineer", "location": "Austin, TX"}]
    assert b.match_posting(row, two)["id"] == "2"  # location breaks the tie
    both = [{"id": "1", "title": "Software Engineer", "location": "Austin, TX"},
            {"id": "2", "title": "Software Engineer", "location": "Austin, TX"}]
    assert b.match_posting(row, both) is None  # still ambiguous
    nowhere = [{"id": "1", "title": "Software Engineer", "location": "Paris"},
               {"id": "2", "title": "Software Engineer", "location": "Berlin"}]
    assert b.match_posting(row, nowhere) is None
    assert b.match_posting(row, [{"id": "9", "title": "Senior Software Engineer", "location": ""}]) is None


# ── discovery per ATS ────────────────────────────────────────────────────────

def test_indeed_row_resolves_through_greenhouse_title_match(net):
    gh_board(net, [post("11", "Software Engineer"), post("12", "Senior Software Engineer")])
    sh = FakeSheet()
    sh.add("Jobs", **indeed("indeed:aaa", "Acme Corp", "Software Engineer"))
    res = b.run_links(sh)
    assert res["resolved"] == 1 and res["probes"] == 1
    row = sh.jobs()["indeed:aaa"]
    assert row["url"] == "https://boards.greenhouse.io/acme/jobs/11" and row["source_url"] == INDEED
    assert row["status"] == "ready"
    assert not any("indeed" in u for u in net.calls)


def test_seniority_mismatch_and_ambiguity_are_rejected(net):
    gh_board(net, [post("12", "Senior Software Engineer"), post("13", "Data Analyst"), post("14", "Data Analyst")])
    sh = FakeSheet()
    sh.add("Jobs", **indeed("indeed:a", "Acme Corp", "Software Engineer"))
    sh.add("Jobs", **indeed("indeed:b", "Acme Corp", "Data Analyst", location="Remote"))
    res = b.run_links(sh)
    assert res["resolved"] == 0 and res["failed"] == 2
    assert res["probes"] == 1  # one company, one probe


def test_lever_ashby_smartrecruiters_workable_discovery(net):
    net.get_map["https://api.lever.co/v0/postings/leverco"] = JR(
        [{"id": "AAAA-1", "text": "Backend Engineer", "hostedUrl": "https://jobs.lever.co/leverco/aaaa-1",
          "categories": {"location": "Remote"}}])
    net.get_map["https://api.ashbyhq.com/posting-api/job-board/ashbyco"] = JR(
        {"jobs": [{"id": "BBBB-2", "title": "ML Engineer", "location": "NYC",
                   "jobUrl": "https://jobs.ashbyhq.com/ashbyco/bbbb-2"}]})
    net.get_map["https://jobs.ashbyhq.com/ashbyco/bbbb-2"] = JR(text="Ashbyco jobs")
    net.get_map["https://api.smartrecruiters.com/v1/companies/srco/postings"] = JR(
        {"content": [{"id": "77", "name": "Account Executive", "company": {"name": "SRCo Inc"},
                      "location": {"fullLocation": "Boston, MA"}}]})
    net.get_map["https://jobs.smartrecruiters.com/srco/77"] = JR(text="page")
    net.post_map["https://apply.workable.com/api/v3/accounts/wkco/jobs"] = JR(
        {"results": [{"shortcode": "WK1", "title": "Support Specialist", "location": {"city": "Denver"}}]})
    net.get_map["https://apply.workable.com/wkco/j/WK1/"] = JR(text="Wkco is hiring")
    rs = b.Resolver({}, {}, NOW, 40, known={})
    assert [p["id"] for p in rs.postings({"ats": "lever", "slug": "leverco"})] == ["aaaa-1"]
    assert rs.postings({"ats": "ashby", "slug": "ashbyco"})[0]["url"].endswith("/bbbb-2")
    sr = rs.postings({"ats": "smartrecruiters", "slug": "srco"})[0]
    assert sr["url"] == "https://jobs.smartrecruiters.com/srco/77" and sr["company"] == "SRCo Inc"
    assert rs.postings({"ats": "workable", "slug": "wkco"})[0]["url"] == "https://apply.workable.com/wkco/j/WK1/"
    assert rs.postings({"ats": "greenhouse", "slug": "nothere"}) is None


def test_discover_any_uses_hint_order_and_stops_at_first_slug(net):
    net.get_map["https://api.ashbyhq.com/posting-api/job-board/acmedata"] = JR(
        {"jobs": [{"id": "x", "title": "Engineer", "location": ""}]})
    rs = b.Resolver({}, {}, NOW, 40, known={})
    found = b._discover_any(rs, {"company": "Acme Data Inc"}, "ashby")
    assert found == [{"ats": "ashby", "slug": "acmedata", "site": "", "weak": False}]
    assert net.calls[0].startswith("https://api.ashbyhq.com/")  # hinted ATS first
    assert not any("acme-data" in u or u.endswith("/acme/jobs") for u in net.calls)  # stopped at first slug


# ── workday ──────────────────────────────────────────────────────────────────

def test_workday_default_site_from_redirect(net):
    net.get_map["https://acme.wd5.myworkdayjobs.com/"] = JR(text="", url="https://acme.wd5.myworkdayjobs.com/en-US/Ext")
    rs = b.Resolver({}, {}, NOW, 40, known={})
    assert b.discover_workday(rs, "acme") == ("acme.wd5", "Ext")
    # wd1 and wd3 were tried first and are absent
    assert net.calls[:2] == ["https://acme.wd1.myworkdayjobs.com/", "https://acme.wd3.myworkdayjobs.com/"]


def test_workday_falls_back_to_cxs_site_guess_when_root_gives_no_redirect(net):
    net.get_map["https://acme.wd12.myworkdayjobs.com/"] = JR(None, 406)
    net.post_map["https://acme.wd12.myworkdayjobs.com/wday/cxs/acme/External/jobs"] = JR(
        {"jobPostings": [], "total": 0})
    rs = b.Resolver({}, {}, NOW, 40, known={})
    assert b.discover_workday(rs, "acme") == ("acme.wd12", "External")
    assert b.discover_workday(b.Resolver({}, {}, NOW, 40, known={}), "nope") is None


def test_workday_row_with_unknown_tenant_resolves_by_req_and_caches(net, tmp_path):
    net.get_map["https://acme.wd5.myworkdayjobs.com/"] = JR(text="", url="https://acme.wd5.myworkdayjobs.com/en-US/Ext")
    base = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Ext"
    path = "/job/NY/Analyst_R-1"
    net.post_map[f"{base}/jobs"] = JR({"jobPostings": [{"externalPath": path, "title": "Analyst"}]})
    ext = "https://acme.wd5.myworkdayjobs.com/en-US/Ext" + path
    net.get_map[base + path] = JR({"jobPostingInfo": {"externalUrl": ext, "title": "Analyst",
                                                      "jobDescription": "<p>Acme Corp</p>"}})
    sh = FakeSheet()
    sh.add("Jobs", **indeed("workday:acme:R-1", "Acme Corp", "Analyst", ats="workday"))
    res = b.run_links(sh)
    assert res["resolved"] == 1 and res["probes"] == 1
    assert sh.jobs()["workday:acme:R-1"]["url"] == ext
    cache = json.loads(b.BOARD_CACHE_FILE.read_text(encoding="utf-8"))
    assert cache["wd:acme"]["boards"][0]["slug"] == "acme.wd5"


def test_workday_indeed_key_title_match(net):
    net.get_map["https://acme.wd1.myworkdayjobs.com/"] = JR(text="", url="https://acme.wd1.myworkdayjobs.com/Careers")
    base = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Careers"
    net.post_map[f"{base}/jobs"] = JR({"jobPostings": [
        {"externalPath": "/job/x_R-5", "title": "Financial Analyst", "locationsText": "Chicago"},
        {"externalPath": "/job/y_R-6", "title": "Senior Financial Analyst", "locationsText": "Chicago"}]})
    net.get_map[base + "/job/x_R-5"] = JR({"jobPostingInfo": {
        "externalUrl": "https://acme.wd1.myworkdayjobs.com/en-US/Careers/job/x_R-5", "jobDescription": "Acme Corp"}})
    sh = FakeSheet()
    sh.add("Jobs", **indeed("indeed:w", "Acme Corp", "Financial Analyst", ats="workday"))
    assert b.run_links(sh)["resolved"] == 1
    assert sh.jobs()["indeed:w"]["url"].endswith("/job/x_R-5")


def test_more_senior_ranks():
    assert b.more_senior("Senior Software Engineer", "Software Engineer - New Grad")
    assert b.more_senior("Software Engineer III", "Software Engineer II")
    assert not b.more_senior("Software Engineer", "Software Engineer - New Grad")
    assert not b.more_senior("Software Engineer I", "Senior Software Engineer")
    assert not b.more_senior("", "Software Engineer")


def test_workday_id_match_more_senior_is_flagged_not_written(net):
    net.get_map["https://acme.wd5.myworkdayjobs.com/"] = JR(text="", url="https://acme.wd5.myworkdayjobs.com/en-US/Ext")
    base = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Ext"
    path = "/job/Atlanta/Senior-Software-Engineer_R-9"
    net.post_map[f"{base}/jobs"] = JR({"jobPostings": [{"externalPath": path, "title": ""}]})
    net.get_map[base + path] = JR({"jobPostingInfo": {"externalUrl": "https://x.example" + path,
                                                      "jobDescription": "<p>Acme Corp</p>"}})  # no title: URL slug
    sh = FakeSheet()
    sh.add("Jobs", **indeed("workday:acme:R-9", "Acme Corp", "Software Engineer - New Grad", ats="workday"))
    res = b.run_links(sh)
    assert res["resolved"] == 0 and len(res["flagged"]) == 1
    assert sh.jobs()["workday:acme:R-9"]["url"] == INDEED
    st = json.loads(b.LINK_STATE_FILE.read_text(encoding="utf-8"))["workday:acme:R-9"]
    assert st["n"] >= b.GIVE_UP_AFTER and st["flag"].endswith("_R-9")
    assert "more senior" in b.links_summary(res)


def test_greenhouse_id_match_more_senior_is_flagged(net):
    net.get_map["https://boards-api.greenhouse.io/v1/boards/acmecorp/jobs/777"] = JR(
        {"absolute_url": "https://boards.greenhouse.io/acmecorp/jobs/777", "title": "Staff Engineer",
         "content": "Acme Corp"})
    sh = FakeSheet()
    sh.add("Jobs", **indeed("greenhouse:777", "Acme Corp", "Engineer", ats="greenhouse"))
    res = b.run_links(sh)
    assert res["resolved"] == 0 and res["flagged"][0]["title"] == "Staff Engineer"


# ── id match on a discovered board ───────────────────────────────────────────

def test_id_keyed_row_discovers_board_by_slug_and_caches(net):
    net.get_map["https://boards-api.greenhouse.io/v1/boards/acmecorp/jobs/555"] = JR(
        {"absolute_url": "https://boards.greenhouse.io/acmecorp/jobs/555", "title": "Eng", "content": "Acme Corp"})
    sh = FakeSheet()
    sh.add("Jobs", **indeed("greenhouse:555", "Acme Corp", "Eng", ats="greenhouse"))
    sh.add("Jobs", **indeed("greenhouse:556", "Acme Corp", "Eng2", ats="greenhouse"))
    res = b.run_links(sh)
    assert res["resolved"] == 1 and res["failed"] == 1 and res["probes"] == 1
    cache = json.loads(b.BOARD_CACHE_FILE.read_text(encoding="utf-8"))
    assert cache["greenhouse:acme"]["boards"][0]["slug"] == "acmecorp"


def test_first_word_slug_requires_whole_company_name(net):
    url = "https://boards-api.greenhouse.io/v1/boards/american/jobs/9"
    net.get_map[url] = JR({"absolute_url": "https://boards.greenhouse.io/american/jobs/9", "title": "Eng",
                           "content": "American Airlines is hiring"})
    sh = FakeSheet()
    sh.add("Jobs", **indeed("greenhouse:9", "American Express", "Eng", ats="greenhouse"))
    assert b.run_links(sh)["resolved"] == 0
    net.get_map[url] = JR({"absolute_url": "https://boards.greenhouse.io/american/jobs/9", "title": "Eng",
                           "content": "American Express is hiring"})
    sh2 = FakeSheet()
    sh2.add("Jobs", **indeed("greenhouse:9", "American Express", "Eng", ats="greenhouse"))
    b.BOARD_CACHE_FILE.unlink()
    b.LINK_STATE_FILE.unlink()
    assert b.run_links(sh2)["resolved"] == 1


# ── cache TTL, probe cap, ordering ───────────────────────────────────────────

def test_cache_ttl_and_miss_caching(net):
    sh = FakeSheet()
    sh.add("Jobs", **indeed("indeed:a", "Nowhere Inc", "Engineer"))
    assert b.run_links(sh, dry_run=True)["probes"] == 1  # dry run still fills the board cache
    assert b.BOARD_CACHE_FILE.exists() and not b.LINK_STATE_FILE.exists()
    n_calls = len(net.calls)
    assert b.run_links(sh, dry_run=True)["probes"] == 0 and len(net.calls) == n_calls  # fresh miss: no re-probe
    # a stale entry (older than the TTL) is probed again
    cache = json.loads(b.BOARD_CACHE_FILE.read_text(encoding="utf-8"))
    cache["any:nowhere"]["t"] = "2026-05-01T00:00:00Z"
    b.BOARD_CACHE_FILE.write_text(json.dumps(cache), encoding="utf-8")
    assert b.run_links(sh, dry_run=True)["probes"] == 1
    rs = b.Resolver({}, {"k": {"t": "2026-06-10T00:00:00Z", "boards": [{"ats": "x"}]}}, NOW, 1, known={})
    assert rs.cache_get("k") == [{"ats": "x"}] and rs.cache_get("missing") is None


def test_probe_cap_defers_rows_without_touching_retry_state(net):
    sh = FakeSheet()
    for i in range(3):
        sh.add("Jobs", **indeed(f"indeed:{i}", f"Company{i} Inc", "Engineer"))
    res = b.run_links(sh, max_probes=2)
    assert res["probes"] == 2 and res["deferred"] == 1 and res["attempted"] == 2
    state = b.load_state(b.LINK_STATE_FILE)
    assert len(state) == 2  # the deferred row has no retry state


def test_ordering_ats_keyed_then_known_boards_then_unknown_then_cached_miss(net):
    rows = [indeed("indeed:miss", "Miss Co", "Eng"), indeed("indeed:new", "New Co", "Eng"),
            indeed("indeed:known", "Known Co", "Eng"), indeed("lever:abc", "Lever Co", "Eng"),
            indeed("indeed:cached", "Cached Co", "Eng")]
    rs = b.Resolver({}, {}, NOW, 40, known={"known": [{"ats": "greenhouse", "slug": "known", "site": ""}]})
    rs.cache_put("any:miss", [])
    rs.cache_put("any:cached", [{"ats": "ashby", "slug": "c", "site": ""}])
    keys = [r["job_key"] for r in b.order_link_rows(rows, rs)]
    assert keys[0] == "lever:abc"
    assert set(keys[1:3]) == {"indeed:known", "indeed:cached"}
    assert keys[3:] == ["indeed:new", "indeed:miss"]


def test_blocked_host_stops_probing_it(net):
    net.get_map["https://boards-api.greenhouse.io/v1/boards/acme/jobs"] = JR(None, 429)
    sh = FakeSheet()
    sh.add("Jobs", **indeed("indeed:a", "Acme Corp", "Engineer"))
    sh.add("Jobs", **indeed("indeed:b", "Beta Corp", "Engineer"))
    res = b.run_links(sh)
    assert "boards-api.greenhouse.io" in res["blocked"]
    assert not [u for u in net.calls if "boards-api.greenhouse.io" in u and "beta" in u]
