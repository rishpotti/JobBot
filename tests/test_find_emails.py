from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from scripts import find_emails as fe

AT = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
TARGETS = {"hunter": {"min_confidence": 80, "max_lookups_per_day": 25}}


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body or {}

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url.rsplit("/", 1)[-1], dict(params or {}), dict(headers or {})))
        r = self.routes[url.rsplit("/", 1)[-1]]
        return r.pop(0) if isinstance(r, list) else r


def domain_resp(pattern, conf=95):
    return Resp(200, {"data": {"pattern": pattern, "emails": [{"confidence": conf}]}})


def contact(name, domain="acme.com", **kw):
    return {"job_key": "k", "company": "Acme", "domain": domain, "name": name, **kw}


def do(tmp_path, contacts, routes, **kw):
    session = FakeSession(routes)
    rep = fe.lookup(contacts, tmp_path / "cache.json", kw.pop("targets", TARGETS), "SECRETKEY", session,
                    sleep=lambda s: None, at=AT, **kw)
    return rep, session


@pytest.mark.parametrize("raw,expected", [
    ("Dr. Jane Q. Smith, PhD", ("jane", "smith")),
    ("José Núñez-García Jr.", ("jose", "nunez-garcia")),
    ("Pat O'Neil \U0001F680", ("pat", "oneil")),
    ("Lee Wong (she/her)", ("lee", "wong")),
    ("Cher", None), ("", None), ("Mr", None),
])
def test_clean_name(raw, expected):
    assert fe.clean_name(raw) == expected


def test_build_email_patterns():
    assert fe.build_email("{first}.{last}", "jane", "smith", "a.com") == "jane.smith@a.com"
    assert fe.build_email("{f}{last}", "jane", "smith", "a.com") == "jsmith@a.com"
    assert fe.build_email("{first}_{l}", "jane", "smith", "a.com") == "jane_s@a.com"
    assert fe.build_email("{first}-{last}", "jane", "smith", "a.com") == "jane-smith@a.com"
    assert fe.build_email("{first}{middle}", "jane", "smith", "a.com") == ""


def test_new_domain_one_credit_then_cache_is_free(tmp_path):
    routes = {"domain-search": domain_resp("{first}.{last}")}
    rep, s = do(tmp_path, [contact("Jane Smith"), contact("Raj Patel"), contact("Solo")], routes)
    got = rep["contacts"]
    assert [c["email"] for c in got] == ["jane.smith@acme.com", "raj.patel@acme.com", ""]
    assert [c["email_source"] for c in got] == ["hunter-pattern", "pattern-cache", "none"]
    assert [c[0] for c in s.calls] == ["domain-search"] and s.calls[0][1]["limit"] == 1
    assert "SECRETKEY" not in json.dumps(s.calls[0][1]) and s.calls[0][2] == {"X-API-KEY": "SECRETKEY"}
    assert rep["credits_used_run"] == 1 and rep["credits_today"] == 1
    cache = json.loads((tmp_path / "cache.json").read_text("utf-8"))
    assert cache["acme.com"]["pattern"] == "{first}.{last}" and cache["_credits"] == {"2026-06-10": 1}
    rep2, s2 = do(tmp_path, [contact("Ann Lee")], {})  # second run: zero API calls
    assert s2.calls == [] and rep2["contacts"][0]["email_source"] == "pattern-cache"


def test_low_confidence_is_blanked(tmp_path):
    rep, _ = do(tmp_path, [contact("Jane Smith")], {"domain-search": domain_resp("{first}", conf=50)})
    c = rep["contacts"][0]
    assert c["email"] == "" and c["email_source"] == "low-confidence" and c["email_confidence"] == 50


def test_no_pattern_uses_finder_and_caches_miss(tmp_path):
    routes = {"domain-search": domain_resp(None),
              "email-finder": [Resp(200, {"data": {"email": "J.Smith@acme.com", "score": 91}}),
                               Resp(200, {"data": {"email": None, "score": 0}})]}
    rep, s = do(tmp_path, [contact("Jane Smith"), contact("Raj Patel")], routes)
    a, b = rep["contacts"]
    assert a["email"] == "j.smith@acme.com" and a["email_source"] == "hunter-finder" and a["email_confidence"] == 91
    assert b["email"] == "" and b["email_source"] == "none"
    assert [c[0] for c in s.calls] == ["domain-search", "email-finder", "email-finder"]
    assert s.calls[1][1] == {"domain": "acme.com", "first_name": "jane", "last_name": "smith"}
    # the miss is cached: no second domain-search within 30 days, but 31 days later it is retried
    _, s2 = do(tmp_path, [contact("Ann Lee")], {"email-finder": Resp(200, {"data": {}})})
    assert [c[0] for c in s2.calls] == ["email-finder"]
    session = FakeSession({"domain-search": domain_resp("{first}")})
    fe.lookup([contact("Ann Lee")], tmp_path / "cache.json", TARGETS, "k", session, sleep=lambda s: None,
              at=datetime(2026, 7, 15, tzinfo=UTC))
    assert [c[0] for c in session.calls] == ["domain-search"]


def test_daily_credit_limit_and_max_lookups(tmp_path):
    t = {"hunter": {"min_confidence": 80, "max_lookups_per_day": 1}}
    routes = {"domain-search": [domain_resp(None), domain_resp("{first}")], "email-finder": Resp(200, {"data": {}})}
    rep, s = do(tmp_path, [contact("Jane Smith"), contact("Raj Patel", "other.com")], routes, targets=t)
    assert [c[0] for c in s.calls] == ["domain-search"] and rep["credits_today"] == 1
    assert all(c["email_source"] == "none" for c in rep["contacts"])
    rep, s = do(tmp_path / "b", [contact("A Bee", "x.com"), contact("C Dee", "y.com")],
                {"domain-search": domain_resp("{first}")}, max_lookups=1)
    assert len(s.calls) == 1


@pytest.mark.parametrize("status", [429, 401])
def test_stop_on_429_and_401(tmp_path, status):
    routes = {"domain-search": [domain_resp("{first}"), Resp(status)]}
    rep, s = do(tmp_path, [contact("A Bee", "x.com"), contact("C Dee", "y.com"), contact("E Fay", "z.com")], routes)
    assert rep["stopped"] and str(status) in rep["stopped"] and len(s.calls) == 2
    assert [c["email_source"] for c in rep["contacts"]] == ["hunter-pattern", "none", "none"]


def test_dry_run_makes_no_calls_and_writes_nothing(tmp_path):
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"acme.com": {"pattern": "{f}{last}", "confidence": 90, "fetched_at": "x"}}))
    before = cache.read_text()
    session = FakeSession({})
    rep = fe.lookup([contact("Jane Smith"), contact("Raj Patel", "new.com")], cache, TARGETS, "", session,
                    dry=True, at=AT)
    assert session.calls == [] and cache.read_text() == before
    assert rep["contacts"][0]["email"] == "jsmith@acme.com" and rep["contacts"][1]["email_source"] == "none"


def test_cli_lookup_writes_in_place_stats_and_missing_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(fe.Path(__file__).resolve().parent.parent / "candidate.example"))
    monkeypatch.setenv("JOBBOT_EMAIL_CACHE", str(tmp_path / "c.json"))
    monkeypatch.setenv("HUNTER_API_KEY", "SECRETKEY")
    f = tmp_path / "contacts.json"
    f.write_text(json.dumps([contact("Jane Smith")]), encoding="utf-8")
    session = FakeSession({"domain-search": domain_resp("{first}.{last}")})
    assert fe.main(["lookup", str(f)], session=session, sleep=lambda s: None) == 0
    assert json.loads(f.read_text("utf-8"))[0]["email"] == "jane.smith@acme.com"
    assert "SECRETKEY" not in capsys.readouterr().out
    assert fe.main(["stats"]) == 0
    assert json.loads(capsys.readouterr().out)["domains_cached"] == 1
    monkeypatch.setenv("HUNTER_API_KEY", "")
    f.write_text(json.dumps([contact("Jane Smith", "new.org")]), encoding="utf-8")
    assert fe.main(["lookup", str(f)], session=FakeSession({}), sleep=lambda s: None) == 3
    assert fe.main(["lookup", str(tmp_path / "nope.json")]) == 2


def test_credits_persisted_when_lookup_raises(tmp_path, monkeypatch):
    path = tmp_path / "c.json"
    session = FakeSession({"domain-search": Resp(200, {"data": {"pattern": "{first}.{last}",
                                                                  "emails": [{"confidence": 95}]}})})
    calls = {"n": 0}
    real = fe.lookup_contact

    def boom(*a, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("unexpected")
        return real(*a, **k)

    monkeypatch.setattr(fe, "lookup_contact", boom)
    contacts = [{"name": "Ada Lovelace", "domain": "acme.com"}, {"name": "Bob Ross", "domain": "acme.com"}]
    with pytest.raises(RuntimeError):
        fe.lookup(contacts, path, TARGETS, key="k", session=session, sleep=lambda s: None, at=AT)
    assert fe.load_cache(path)["_credits"]["2026-06-10"] == 1
    assert not list(tmp_path.glob("*.tmp"))
