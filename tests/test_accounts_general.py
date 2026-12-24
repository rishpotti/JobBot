"""Accounts for any login site, Indeed link resolution, push retry/dedupe (offline)."""

from __future__ import annotations

import json
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_m6_apply import prepare, run
from test_sheet_cli import NOW, TARGETS, FakeSheet, job

from jobbot import jobqueue as q
from scripts import applier_guard as g
from scripts import apply_tools as at
from scripts import backfill_text as b
from scripts import notify

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "candidate.example"
NOW2 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _candidate(monkeypatch):
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(EXAMPLE))


# ── account_site ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("url,ats,site", [
    ("https://nike.wd1.myworkdayjobs.com/en-US/nke/job/x_R1", "workday", "nike"),
    ("https://wd3.myworkdaysite.com/en-US/recruiting/initech/External", "workday", "initech"),
    ("https://careers-acme.icims.com/jobs/123/job", "icims", "icims:careers-acme"),
    ("https://acme.taleo.net/careersection/2/jobdetail.ftl?job=1", "taleo", "taleo:acme"),
    ("https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/1", "", "oracle:eeho"),
    ("https://career5.successfactors.com/career?company=acmeinc&job=1", "", "sf:acmeinc"),
    ("https://recruiting2.ultipro.com/ACM1000/JobBoard/abc/OpportunityDetail?opportunityId=1", "", "ukg:acm1000"),
    ("https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL/jobs/12", "", "dayforce:acme"),
    ("https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid=AB-12&jobId=1", "", "adp:ab-12"),
    ("https://qualcomm.eightfold.ai/careers/job/1", "", "eightfold:qualcomm"),
    ("https://www.amazon.jobs/en/jobs/123/sde", "", "amazon.jobs"),
    ("https://jobs.careers.microsoft.com/global/en/job/1", "", "microsoft.com"),
    ("https://careers.microsoft.com/us/en/job/1", "", "microsoft.com"),
    ("https://jobs.apple.com/en-us/details/1", "", "apple.com"),
    ("https://www.google.com/about/careers/applications/jobs/results/1", "", "google.com"),
    ("https://www.metacareers.com/jobs/1", "", "metacareers.com"),
    ("https://higher.gs.com/roles/1", "", "gs.com"),
    ("https://boards.greenhouse.io/acme/jobs/1", "greenhouse", None),
    ("https://jobs.lever.co/acme/abc", "lever", None),
    ("https://apply.workable.com/acme/j/ABC/", "workable", None),
    ("https://careers.smartrecruiters.com/acme/1-x", "smartrecruiters", None),
    ("https://careers-acme.icims.com/jobs/1", "greenhouse", None),  # guest ats wins
    ("https://example.com/careers/1", "", None),
    ("", "", None),
])
def test_account_site(url, ats, site):
    assert at.account_site(url, ats) == site


def test_workday_ids_unchanged():
    assert at.account_site("https://acme.wd5.myworkdayjobs.com/x", "workday") == at.workday_tenant(
        "https://acme.wd5.myworkdayjobs.com/x") == "acme"


# ── ledger, needed list, walls ───────────────────────────────────────────────

def row(key, url, ats="", status="ready", pri="5", company="Co"):
    return {"job_key": key, "url": url, "ats": ats, "status": status, "priority": pri, "company": company}


def test_ledger_reads_both_files_writes_new(tmp_path):
    work = tmp_path / "work"
    (work / "apply").mkdir(parents=True)
    (work / "apply" / "workday_accounts.jsonl").write_text('{"tenant": "Old"}\n', encoding="utf-8")
    assert at.accounts(work) == {"old"}
    assert run(tmp_path, "account", "icims:careers-acme", "--created") == 0
    assert at.accounts(work) == {"old", "icims:careers-acme"}
    assert (work / "apply" / "accounts.jsonl").is_file()
    assert "icims" not in (work / "apply" / "workday_accounts.jsonl").read_text(encoding="utf-8")
    assert run(tmp_path, "account", "amazon.jobs") == 6
    assert run(tmp_path, "account", "bad site!") == 2


def test_accounts_needed_all_sites_and_walls(tmp_path):
    work = tmp_path / "work"
    (work / "apply").mkdir(parents=True)
    (work / "apply" / "accounts.jsonl").write_text('{"site": "amazon.jobs"}\n', encoding="utf-8")
    (work / "apply" / "account_walls.jsonl").write_text(
        json.dumps({"site": "acme.com", "key": "acme.com"}) + "\n", encoding="utf-8")
    rows = [
        row("1", "https://careers-x.icims.com/jobs/1", "icims", company="X", pri="3"),
        row("2", "https://careers-x.icims.com/jobs/2", "icims", company="X", pri="9"),
        row("3", "https://www.amazon.jobs/en/jobs/1", company="Amazon"),
        row("4", "https://boards.greenhouse.io/g/jobs/1", "greenhouse"),
        row("5", "https://jobs.acme.com/apply/1", company="Acme"),
        row("6", "https://careers-y.icims.com/jobs/1", "icims", status="rated"),
        row("7", "https://nike.wd1.myworkdayjobs.com/en-US/nke/job/1", "workday", company="Nike"),
    ]
    need = at.accounts_needed(rows, work)
    assert [n["site"] for n in need] == ["icims:careers-x", "acme.com", "nike"]
    assert need[0]["jobs"] == 2 and need[0]["best_priority"] == 9 and need[0]["ats"] == "iCIMS"
    assert need[0]["example_url"].endswith("/2")
    assert [n["site"] for n in at.workday_accounts_needed(rows, work)] == ["nike"]  # old wrapper
    assert at.rows_without_account(rows, work) == {"1", "2", "5", "6", "7"}  # any status; claim only sees ready


def test_account_wall_command(tmp_path, capsys):
    prepare(tmp_path, {}, job_key="gh:9", ats="icims", url="https://careers-acme.icims.com/jobs/9/job")
    assert run(tmp_path, "account-wall", "gh:9", "https://careers-acme.icims.com/login") == 0
    assert capsys.readouterr().out.strip().endswith("icims:careers-acme")
    # an unpredicted host: id is its registrable domain, recorded as a wall
    prepare(tmp_path, {}, job_key="co:1", ats="", url="https://jobs.zeta.com/apply/1")
    capsys.readouterr()
    assert run(tmp_path, "account-wall", "co:1", "https://auth.zeta.com/signin") == 0
    assert capsys.readouterr().out.strip() == "zeta.com"
    walls = at.account_walls(tmp_path / "work")
    assert walls["zeta.com"] == "zeta.com"
    needed = at.accounts_needed([row("a", "https://jobs.zeta.com/apply/2", company="Zeta")], tmp_path / "work")
    assert [n["site"] for n in needed] == ["zeta.com"]
    # the packet for another zeta job now says account none
    _, text = prepare(tmp_path, {}, job_key="co:2", ats="", url="https://jobs.zeta.com/apply/2")
    assert "- Account site: zeta.com (account: none)" in text
    # a denied URL is refused; dry-run writes nothing
    assert run(tmp_path, "account-wall", "co:1", "https://evil.example/x") == 2
    assert run(tmp_path, "account-wall", "co:1", "https://auth.zeta.com/other", "--dry-run") == 0
    # a guest ATS wall is keyed by host + first path segment, not the whole ATS
    prepare(tmp_path, {}, job_key="gh:5", ats="greenhouse", url="https://boards.greenhouse.io/acme/jobs/5")
    capsys.readouterr()
    assert run(tmp_path, "account-wall", "gh:5", "https://boards.greenhouse.io/acme/sign_in") == 0
    assert capsys.readouterr().out.strip() == "boards.greenhouse.io:acme"
    other = at.accounts_needed([row("b", "https://boards.greenhouse.io/other/jobs/1", "greenhouse")],
                               tmp_path / "work")
    assert other == []


def test_packet_account_lines(tmp_path):
    _, text = prepare(tmp_path, {}, job_key="i:1", ats="icims", url="https://careers-acme.icims.com/jobs/1")
    assert "- Account site: icims:careers-acme (account: none)" in text
    assert run(tmp_path, "account", "icims:careers-acme", "--created") == 0
    _, text = prepare(tmp_path, {}, job_key="i:1", ats="icims", url="https://careers-acme.icims.com/jobs/1")
    assert "(account: exists)" in text
    _, text = prepare(tmp_path, {})
    assert "- Account site: n/a (account: not needed)" in text


def test_prepare_refuses_indeed(tmp_path, capsys):
    with pytest.raises(at.ToolError, match="indeed link"):
        prepare(tmp_path, {}, job_key="in:1", url="https://www.indeed.com/viewjob?jk=1")
    claim = tmp_path / "c.json"
    claim.write_text(json.dumps({"job_key": "in:1", "url": "https://de.indeed.com/viewjob?jk=1"}), encoding="utf-8")
    assert run(tmp_path, "prepare", str(claim)) == 2
    assert "indeed link" in capsys.readouterr().err


# ── claim ────────────────────────────────────────────────────────────────────

def ready(sh, key, prio, **kw):
    sh.add("Jobs", **job(key, status="ready", priority=prio, **kw))


def test_claim_skips_indeed_and_sites_without_account(tmp_path, monkeypatch):
    monkeypatch.setattr(q, "now", lambda: NOW)
    (tmp_path / "apply").mkdir()
    (tmp_path / "apply" / "accounts.jsonl").write_text('{"site": "icims:careers-have"}\n', encoding="utf-8")
    sh = FakeSheet()
    ready(sh, "ind", 0.99, url="https://www.indeed.com/viewjob?jk=1")
    ready(sh, "noacct", 0.95, ats="icims", url="https://careers-no.icims.com/jobs/1")
    ready(sh, "acct", 0.90, ats="icims", url="https://careers-have.icims.com/jobs/1")
    ready(sh, "g", 0.10)
    kw = {"targets": TARGETS, "work": tmp_path}
    assert q.claim(sh, "icims", True, **kw)["job_key"] == "noacct"  # indeed never; account not required by default
    assert q.claim(sh, "icims", True, skip_without_account=True, **kw)["job_key"] == "acct"
    assert q.claim(sh, "icims", True, skip_workday_without_account=True, **kw)["job_key"] == "acct"
    assert q.claim(sh, None, True, **kw)["job_key"] != "ind"
    assert q.claim(sh, None, False, job_key="ind", **kw) is None


# ── guard ────────────────────────────────────────────────────────────────────

@pytest.fixture
def work(tmp_path):
    w = tmp_path / "work"
    (w / "apply" / "acme_1").mkdir(parents=True)
    cur = {"job_key": "acme_1", "dir": "work/apply/acme_1", "resume": str(tmp_path / "r.pdf"), "cover": "",
           "job_url": "https://x.icims.com/jobs/1", "ats": "icims", "action_cap": 3, "mode": "live"}
    (w / "apply" / "current.json").write_text(json.dumps(cur), encoding="utf-8")
    return w


def allowed(work, command):
    return g.decide({"tool_name": "Bash", "tool_input": {"command": command}}, work)[0]


def test_guard_account_wall_only(work):
    assert allowed(work, "python -m scripts.apply_tools account-wall acme_1 https://x.icims.com/login")
    assert not allowed(work, "python -m scripts.apply_tools account-wall other_job https://x.icims.com/login")
    assert not allowed(work, "python -m scripts.apply_tools account acme --created")
    assert not allowed(work, "python -m scripts.apply_tools workday-account acme --created")
    assert not allowed(work, "python -m scripts.apply_tools accounts-needed")


# ── notify ───────────────────────────────────────────────────────────────────

TOPIC = "secret-topic-xyz"
URL = "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/NYC/Engineer_R1"


class Resp:
    status = 200

    def read(self):
        return b""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def sent(tmp_path, monkeypatch):
    monkeypatch.setattr(notify, "WORK", tmp_path)
    monkeypatch.setattr(notify, "RETRY_DELAY", 0)
    monkeypatch.setattr(notify, "workday_job_live", lambda url: True)
    out: list = []
    monkeypatch.setattr(notify.urllib.request, "urlopen", lambda req, timeout=0: out.append(req) or Resp())
    return out


def need(site="acme", ats="Workday", urls=(URL,), jobs=2):
    return {"site": site, "company": "Acme", "jobs": jobs, "best_priority": 5, "example_url": urls[0],
            "urls": list(urls), "ats": ats}


def test_push_retries_once_on_network_error(monkeypatch):
    monkeypatch.setattr(notify, "RETRY_DELAY", 0)
    monkeypatch.setenv("NTFY_TOPIC", TOPIC)
    calls = []

    def flaky(req, timeout=0):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.URLError("timed out")
        return Resp()

    monkeypatch.setattr(notify.urllib.request, "urlopen", flaky)
    assert notify.push_json(TOPIC, "t", "m") is True and len(calls) == 2
    calls.clear()
    assert notify.push("t", "m") is True and len(calls) == 2


def test_push_gives_up_after_one_retry_and_not_on_4xx(monkeypatch, caplog):
    monkeypatch.setattr(notify, "RETRY_DELAY", 0)
    monkeypatch.setenv("NTFY_TOPIC", TOPIC)
    calls = []

    def down(req, timeout=0):
        calls.append(1)
        raise urllib.error.URLError("down " + TOPIC)

    monkeypatch.setattr(notify.urllib.request, "urlopen", down)
    assert notify.push_json(TOPIC, "t", "m") is False and len(calls) == 2
    assert TOPIC not in caplog.text
    calls.clear()

    def bad(req, timeout=0):
        calls.append(1)
        raise urllib.error.HTTPError("u", 400, "bad", {}, None)

    monkeypatch.setattr(notify.urllib.request, "urlopen", bad)
    assert notify.push_json(TOPIC, "t", "m") is False and len(calls) == 1


def test_generalized_title_and_ack_ids(sent):
    n = need(site="icims:careers-acme", ats="iCIMS", urls=("https://careers-acme.icims.com/jobs/1/job",))
    assert notify.notify_accounts([n], TOPIC, 5, now=NOW2)["pushed"] == 1
    body = json.loads(sent[0].data)
    assert body["title"] == "Acme needs a iCIMS account"
    assert body["click"] == "https://careers-acme.icims.com/jobs/1/job"
    assert body["actions"][0]["body"] == "created:icims:careers-acme"
    assert notify.ACK_RE.fullmatch("created:icims:careers-acme")
    assert notify.ACK_RE.fullmatch("created:amazon.jobs")
    assert not notify.ACK_RE.fullmatch("created:Bad Id")


def test_ack_poll_accepts_colon_and_dot_ids(sent, monkeypatch):
    notify.save_account_state({"tenants": {"icims:careers-acme": NOW2.isoformat(), "amazon.jobs": NOW2.isoformat()},
                               "last_id": ""})
    lines = "\n".join(json.dumps({"id": f"i{i}", "event": "message", "message": m}) for i, m in
                      enumerate(["created:icims:careers-acme", "created:amazon.jobs", "created:other:x"]))
    monkeypatch.setattr(notify.urllib.request, "urlopen", lambda req, timeout=0: type(
        "R", (Resp,), {"read": lambda self: lines.encode()})())
    res = notify.ack_poll(TOPIC)
    assert res["recorded"] == ["icims:careers-acme", "amazon.jobs"] and res["ignored"] == 1
    assert at.accounts(notify.WORK) == {"icims:careers-acme", "amazon.jobs"}


def test_dead_workday_job_falls_back_then_skips(sent, monkeypatch):
    second = "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/NYC/Other_R2"
    alive = {second}
    monkeypatch.setattr(notify, "workday_job_live", lambda url: url in alive)
    n = need(urls=(URL, second))
    assert notify.notify_accounts([n], TOPIC, 5, now=NOW2)["pushed"] == 1
    assert json.loads(sent[0].data)["click"] == second
    alive.clear()
    res = notify.notify_accounts([need(site="other", urls=(URL,))], TOPIC, 5, now=NOW2)
    assert res["pushed"] == 0 and res["skipped_gone"] == 1 and len(sent) == 1


def test_workday_job_live_uses_cxs(monkeypatch):
    seen = []

    class R:
        def __init__(self, code):
            self.status_code = code

    from jobbot.sources import common
    monkeypatch.setattr(common, "http_get", lambda u, **k: seen.append(u) or R(404))
    assert notify.workday_job_live(URL) is False
    assert seen == ["https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/job/NYC/Engineer_R1"]
    monkeypatch.setattr(common, "http_get", lambda u, **k: R(200))
    assert notify.workday_job_live(URL) is True
    monkeypatch.setattr(common, "http_get", lambda u, **k: 1 / 0)
    assert notify.workday_job_live(URL) is True  # a flaky check never drops a site
    assert notify.workday_job_live("https://careers-x.icims.com/jobs/1") is True


def test_summary_not_repeated_within_24h(sent):
    needed = [need(site=f"t{i}") for i in range(4)]
    assert notify.notify_accounts(needed, TOPIC, 0, now=NOW2)["summary_push"] is True
    n_before = len(sent)
    again = notify.notify_accounts(needed, TOPIC, 0, now=NOW2 + timedelta(hours=3))
    assert again["summary_push"] is False and len(sent) == n_before
    # a different count goes out; the same count a day later goes out again
    assert notify.notify_accounts(needed[:3], TOPIC, 0, now=NOW2 + timedelta(hours=4))["summary_push"] is True
    later = notify.notify_accounts(needed[:3], TOPIC, 0, now=NOW2 + timedelta(hours=30))
    assert later["summary_push"] is True


# ── Indeed link resolution ───────────────────────────────────────────────────

class JR:
    def __init__(self, data=None, code=200, text=""):
        self._d, self.status_code, self.text, self.url = data, code, text, ""

    def json(self):
        return self._d


@pytest.fixture
def links(tmp_path, monkeypatch):
    monkeypatch.setattr(b.q, "now", lambda: NOW)
    monkeypatch.setattr(b, "_sleep", lambda s: None)
    monkeypatch.setattr(b, "HOST_DELAY", 0)
    monkeypatch.setattr(b, "LINK_STATE_FILE", tmp_path / "links.json")
    monkeypatch.setattr(b, "BOARD_CACHE_FILE", tmp_path / "board_cache.json")
    monkeypatch.setattr(b, "_load_known", lambda: {})
    fetched: list[str] = []
    monkeypatch.setattr(b, "http_get", lambda u, **k: fetched.append(u) or JR(None, 404))
    monkeypatch.setattr(b, "http_post", lambda u, **k: fetched.append(u) or JR(None, 404))
    return fetched


def test_resolve_workday_link(links, monkeypatch):
    sh = FakeSheet()
    sh.add("Jobs", **job("workday:acme:R-1", company="Acme Corp", ats="workday", status="ready",
                         url="https://www.indeed.com/viewjob?jk=abc"))
    sh.add("Jobs", **job("workday:acme:R-2", company="Acme Corp", ats="workday", status="ready",
                         url="https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/NY/Eng_R-2"))
    base = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers"
    path = "/job/NY/Analyst_R-1"
    monkeypatch.setattr(b, "http_post", lambda u, **k: links.append(u) or JR(
        {"jobPostings": [{"externalPath": "/job/NY/Other_R-9"}, {"externalPath": path}]}) if u == base + "/jobs"
        else JR(None, 404))
    ext = "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/NY/Analyst_R-1"
    monkeypatch.setattr(b, "http_get", lambda u, **k: links.append(u) or JR(
        {"jobPostingInfo": {"externalUrl": ext, "title": "Analyst", "jobDescription": "<p>Acme Corp is hiring</p>"}})
        if u == base + path else JR(None, 404))
    res = b.run_links(sh)
    assert res["resolved"] == 1 and res["candidates"] == 1
    row = sh.jobs()["workday:acme:R-1"]
    assert row["url"] == ext and row["source_url"] == "https://www.indeed.com/viewjob?jk=abc"
    assert row["status"] == "ready"
    assert not any("indeed" in u for u in links)


def test_resolve_requires_company_name_and_known_board(links, monkeypatch):
    sh = FakeSheet()
    sh.add("Jobs", **job("workday:acme:R-1", company="Acme Corp", ats="workday", status="rated",
                         url="https://www.indeed.com/viewjob?jk=abc"))
    sh.add("Jobs", **job("workday:ghost:R-3", company="Ghost", ats="workday", status="ready",
                         url="https://www.indeed.com/viewjob?jk=zzz"))
    sh.add("Jobs", **job("acme-sib", company="Acme Corp", ats="workday", status="ready",
                         url="https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/NY/Eng_R-2"))
    base = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers"
    monkeypatch.setattr(b, "http_post", lambda u, **k: JR({"jobPostings": [{"externalPath": "/job/x_R-1"}]}))
    monkeypatch.setattr(b, "http_get", lambda u, **k: JR(
        {"jobPostingInfo": {"externalUrl": "https://zz.wd5.myworkdayjobs.com/en-US/c/job/x_R-1",
                            "jobDescription": "Totally different employer"}}) if u.startswith(base) else JR(None, 404))
    res = b.run_links(sh)
    assert res["resolved"] == 0 and res["failed"] == 2  # name mismatch; tenant with no known site
    assert sh.jobs()["workday:acme:R-1"]["url"].startswith("https://www.indeed.com")
    state = b.load_state(b.LINK_STATE_FILE)
    assert state["workday:acme:R-1"]["n"] == 1
    # retried only after RETRY_AFTER_DAYS
    assert b.run_links(sh)["candidates"] == 0


def test_resolve_greenhouse_and_dry_run(links, monkeypatch):
    sh = FakeSheet()
    sh.add("Jobs", **job("greenhouse:555", company="Acme Corp", ats="greenhouse", status="new",
                         url="https://www.indeed.com/viewjob?jk=g"))
    sh.add("Jobs", **job("greenhouse:7", company="Acme Corp", ats="greenhouse", status="ready",
                         url="https://boards.greenhouse.io/acmecorp/jobs/7"))
    api = "https://boards-api.greenhouse.io/v1/boards/acmecorp/jobs/555"
    monkeypatch.setattr(b, "http_get", lambda u, **k: JR(
        {"absolute_url": "https://boards.greenhouse.io/acmecorp/jobs/555", "title": "Eng", "content": "Acme Corp"})
        if u == api else JR(None, 404))
    assert b.run_links(sh, dry_run=True)["resolved"] == 1
    assert sh.jobs()["greenhouse:555"]["url"].startswith("https://www.indeed.com")
    assert not b.LINK_STATE_FILE.exists()
    assert b.run_links(sh)["resolved"] == 1
    assert sh.jobs()["greenhouse:555"]["url"] == "https://boards.greenhouse.io/acmecorp/jobs/555"


def test_aggregators_and_notes_fallback(monkeypatch):
    for u in ("https://www.indeed.com/viewjob?jk=1", "https://simplify.jobs/p/1", "https://www.builtin.com/job/1",
              "https://jobright.ai/jobs/1"):
        assert b.is_aggregator(u)
    assert not b.is_aggregator("https://boards.greenhouse.io/a/jobs/1")

    class Tab:
        index = {"url": 0, "apply_notes": 1}

        def __init__(self):
            self.sets = {}

        def set(self, row, col, val):
            self.sets[col] = val

    tab = Tab()
    b.apply_link(tab, {"url": "https://www.indeed.com/viewjob?jk=1", "apply_notes": "x"},
                 "https://boards.greenhouse.io/a/jobs/1")
    assert tab.sets["url"].startswith("https://boards") and "via:indeed" in tab.sets["apply_notes"]


def test_source_url_is_a_canonical_column_and_wiring():
    from jobbot.sinks import sheet
    assert "source_url" in sheet.JOBS_COLUMNS
    ps1 = (ROOT / "scripts" / "run_rating.ps1").read_text(encoding="utf-8")
    assert "scripts.backfill_text --resolve-links --max $linksMax --max-minutes $linksMinutes" in ps1
    assert '"links: $_"' in ps1
    order = [ps1.index("scripts.backfill_text --max"), ps1.index("--resolve-links"),
             ps1.index("scripts.notify ack-poll")]
    assert order == sorted(order)


def test_accounts_needed_includes_manual_rows_but_not_referral_ones(tmp_path):
    work = tmp_path / "work"
    rows = [
        {**row("1", "https://gaig.wd1.myworkdayjobs.com/GAIG_External/job/1", "workday", "manual", company="GAIG"),
         "apply_notes": "manual:2026-12-24"},
        {**row("2", "https://ref.wd5.myworkdayjobs.com/ext/job/1", "workday", "manual", company="Ref"),
         "apply_notes": "manual:user | referral:Jane"},
    ]
    assert [n["site"] for n in at.accounts_needed(rows, work)] == ["gaig"]


def test_roles_on_resume_lists_only_the_resume_roles():
    roles = [{"id": "jsq", "company": "Juniper Square"}, {"id": "shop", "company": "Shopalyst"},
             {"id": "sup-nit", "company": "NIT Rourkela"}, {"id": "sup-jsq", "company": "Juniper Square"}]
    text = "Work Experience\nAI Engineer Intern\nJuniper  Square Remote\nEducation National Institute of Technology"
    got = at.roles_on_resume(roles, "r.pdf", text_fn=lambda p: text)
    assert [r["id"] for r in got] == ["jsq", "sup-jsq"]  # work_history merges the two Juniper Square entries

    def broken(p):
        raise OSError("unreadable")

    assert [r["id"] for r in at.roles_on_resume(roles, "r.pdf", text_fn=broken)] == ["jsq", "shop"]
