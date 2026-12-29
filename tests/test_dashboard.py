from __future__ import annotations

from datetime import date

from jobbot.sinks import sheet as sink
from scripts import dashboard as dash

TODAY = date(2026, 6, 10)


class FakeWS:
    def __init__(self, title, columns):
        self.title = title
        self.rows = [list(columns)]
        self.batches = []

    def get_all_values(self):
        return [list(r) for r in self.rows]

    def batch_update(self, *a, **k):  # pragma: no cover - must never be used
        raise AssertionError("dashboard must not write")

    append_rows = append_row = delete_rows = batch_update


class FakeSheet:
    def __init__(self, drop_cols=()):
        self.tabs = [FakeWS(t, [c for c in cols if c not in drop_cols]) for t, cols in sink.TABS.items()]

    def worksheets(self):
        return self.tabs

    def add(self, tab, **rec):
        ws = next(w for w in self.tabs if w.title == tab)
        ws.rows.append([rec.get(c, "") for c in ws.rows[0]])


def job(key, **kw):
    base = {"job_key": key, "company": f"Co{key}", "title": f"Title {key}", "status": "ready",
            "url": f"https://example.com/{key}", "fit_score": "7", "priority": "5"}
    return {**base, **kw}


def seeded():
    sh = FakeSheet()
    sh.add("Jobs", **job("1", hot="yes", priority="3"))
    sh.add("Jobs", **job("2", priority="9"))
    sh.add("Jobs", **job("3", status="manual", apply_notes="referral:2026-06-10"))
    sh.add("Jobs", **job("4", status="manual", apply_notes="manual:2026-06-10"))
    sh.add("Jobs", **job("5", status="needs_human", needs_human_reason="captcha"))
    sh.add("Jobs", **job("6", status="applied", applied_at="2026-06-09T10:00:00Z"))
    sh.add("Jobs", **job("7", status="applied", applied_at="2026-05-01T10:00:00Z"))
    sh.add("Jobs", **job("8", status="expired"))
    sh.add("Jobs", **job("9", status="rated", fit_score="5"))
    sh.add("Jobs", **job("10", status="rated", fit_score="4"))
    sh.add("Jobs", **job("11", status="new"))
    sh.add("Questions", job_key="5", company="Co5", question="Visa?", answer="")
    sh.add("Questions", job_key="5", company="Co5", question="Done?", answer="yes")
    sh.add("Outreach", company="Acme", name="Ann", status="drafted")
    sh.add("Outreach", company="Acme", name="Bob", status="sent", follow_up_on="2026-06-01")
    sh.add("Outreach", company="Acme", name="Cy", status="sent", follow_up_on="2026-07-01")
    return sh


def test_sections_and_counts():
    d = dash.collect(seeded(), TODAY)
    c = dash.section_counts(d)
    assert c == {"hot": 1, "top_fit": 0, "ready": 2, "referral_manual": 2, "needs_you": 2, "applied": 2,
                 "applied_this_week": 1, "expired": 1, "rated_below_line": 1, "outreach": 2,
                 "rated_backlog_new": 1, "ready_other": 1, "manual_other": 2}
    assert [r["job_key"] for r in d["ready"]] == ["1", "2"]  # hot first despite lower priority
    page = dash.render(d)
    assert "ask for referral" in page and "apply manually" in page
    assert page.index("Hot: apply now") < page.index("Outreach")
    assert "https://" in page and "<script src" not in page


def test_escaping_and_unsafe_urls():
    sh = FakeSheet()
    evil = "<script>alert(1)</script>"
    sh.add("Jobs", **job("1", company=evil, title=evil, fit_notes=evil, url="javascript:alert(1)"))
    sh.add("Jobs", **job("2", title="Safe", url="https://ok.example/x"))
    page = dash.render(dash.collect(sh, TODAY))
    assert evil not in page
    assert "&lt;script&gt;" in page
    assert 'href="javascript' not in page
    assert 'href="https://ok.example/x" target="_blank" rel="noopener noreferrer"' in page


def test_dry_run_writes_nothing(tmp_path, capsys):
    out = tmp_path / "d.html"
    assert dash.main(["--dry-run", "--out", str(out)], sh=seeded()) == 0
    assert not out.exists()
    assert "hot=" in capsys.readouterr().out


def test_writes_page(tmp_path):
    out = tmp_path / "sub" / "d.html"
    assert dash.main(["--out", str(out)], sh=seeded()) == 0
    assert "JobBot dashboard" in out.read_text(encoding="utf-8")


def test_top_fit_section():
    sh = FakeSheet()
    sh.add("Jobs", **job("1", hot="yes", fit_score="9", priority="8"))   # hot: not repeated in Top fit
    sh.add("Jobs", **job("2", fit_score="9", priority="4"))
    sh.add("Jobs", **job("3", fit_score="9", priority="6", status="manual"))
    sh.add("Jobs", **job("4", fit_score="8", priority="9"))
    sh.add("Jobs", **job("5", fit_score="9", status="rated"))
    d = dash.collect(sh, TODAY, top_fit_min=9)
    assert [r["job_key"] for r in d["top_fit"]] == ["3", "2"]  # priority desc
    assert dash.section_counts(d)["top_fit"] == 2
    assert [r["job_key"] for r in d["ready"]] == ["1", "4", "2"]  # still in Ready, like hot rows
    page = dash.render(d)
    assert "Top fit" in page and page.index("Hot: apply now") < page.index("Top fit:") < page.index("Other ready (")
    assert [r["job_key"] for r in d["ready_other"]] == ["4"]  # the Ready section leaves out Hot and Top fit rows
    assert "data-token" not in page and 'name="token"' not in page and "<button" not in page  # static: read-only
    d8 = dash.collect(sh, TODAY, top_fit_min=8)
    assert [r["job_key"] for r in d8["top_fit"]] == ["4", "3", "2"]


def test_top_fit_min_default_from_targets(monkeypatch):
    monkeypatch.setattr(dash, "_visa_targets", lambda: {"top_fit_min": 8})
    sh = FakeSheet()
    sh.add("Jobs", **job("4", fit_score="8"))
    assert dash.section_counts(dash.collect(sh, TODAY))["top_fit"] == 1


def test_missing_hot_column(tmp_path):
    sh = FakeSheet(drop_cols=("hot",))
    sh.add("Jobs", **job("1"))
    assert dash.main(["--out", str(tmp_path / "d.html")], sh=sh) == 0
    assert dash.section_counts(dash.collect(sh, TODAY))["hot"] == 0


def test_empty_sheet(tmp_path):
    out = tmp_path / "d.html"
    assert dash.main(["--out", str(out)], sh=FakeSheet()) == 0
    assert "Nothing here." in out.read_text(encoding="utf-8")


def test_static_page_has_no_actions():
    page = dash.render(dash.collect(seeded(), TODAY))
    assert "data-act" not in page and "Start apply session" not in page
    assert "<button" not in page and "token" not in page and "class=\"sel\"" not in page


WD_URL = "https://acme.wd5.myworkdayjobs.com/en-US/c/job/1"


def test_workday_panel_static_and_hidden_when_empty(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("w1", ats="workday", url=WD_URL, company="Acme"))
    d = dash.collect(sh, TODAY, work=tmp_path / "work")
    assert [t["site"] for t in d["accounts_needed"]] == ["acme"]
    page = dash.render(d)
    assert "Accounts needed" in page and "open job" in page and "<button data-site" not in page
    assert "scripts.apply_tools account acme --created" in page and "dashboard serve" not in page
    assert "Accounts needed" not in dash.render(dash.collect(FakeSheet(), TODAY, work=tmp_path / "work"))
    (tmp_path / "work" / "apply").mkdir(parents=True)
    (tmp_path / "work" / "apply" / "workday_accounts.jsonl").write_text('{"tenant": "acme"}\n', encoding="utf-8")
    assert dash.collect(sh, TODAY, work=tmp_path / "work")["accounts_needed"] == []


def test_workday_panel_survives_failure(monkeypatch):
    monkeypatch.setattr(dash.apply_tools, "accounts_needed", lambda *a: 1 / 0)
    assert dash.accounts_needed([{"status": "ready"}]) == []



def test_applied_total_counts_archived_rows():
    sh = FakeSheet()
    sh.add("Jobs", **job("a", status="applied", applied_at="2026-12-20T10:00:00Z"))
    sh.add("Archive", **job("old", status="applied", applied_at="2026-10-01T10:00:00Z"))
    sh.add("Archive", **job("gone", status="skip"))
    d = dash.collect(sh, today=date(2026, 12, 25))
    assert d["applied_archived"] == 1
    assert dash.section_counts(d)["applied"] == 2
    assert len(d["applied"]) == 1  # the table lists the Jobs rows; the archived one is a note
    assert "older applications in the Archive tab" in dash.applied_table(d)



class BareSheet:
    def worksheets(self):
        return []


def test_dashboard_static_on_fresh_sheet_is_friendly(tmp_path, capsys):
    out = tmp_path / "d.html"
    assert dash.main(["--out", str(out)], sh=BareSheet()) == 2
    assert "Sheet not set up yet" in out.read_text(encoding="utf-8")
    assert "run the scraper once" in capsys.readouterr().err



def test_fit_priority_and_posted_headers_sort():
    page = dash.render(dash.collect(seeded(), TODAY))
    for h in ("Fit", "Pri", "Posted"):
        assert f'title="Sort by {h}">{h}</th>' in page
    assert 'data-type="num"' in page and "function sortTable" in page



def test_notes_drop_machine_tokens_and_priority_reads_out_of_100():
    assert dash.clean_note("good fit | variant=as | pay_est=120k-150k | DQ: none") == "good fit | DQ: none"
    assert dash.clean_note("") == ""
    assert dash._fmt_pri("0.8234") == "82" and dash._fmt_pri("") == ""
    sh = FakeSheet()
    sh.add("Jobs", **job("1", priority="0.71", fit_notes="strong match | variant=ds"))
    page = dash.render(dash.collect(sh, TODAY))
    assert ">71<" in page and "variant=ds" not in page and 'class="clamp">strong match<' in page


def test_tiles_link_to_sections_and_accounts_start_collapsed(tmp_path):
    page = dash.render(dash.collect(seeded(), TODAY))
    for sec in ("hot", "top_fit", "ready", "manual", "needs", "applied"):
        assert f'data-sec="sec-{sec}"' in page and f'<details id="sec-{sec}"' in page
    assert "Rated backlog" not in page and "1 new rows waiting to be rated" in page
    html_ = dash.render({**dash.collect(seeded(), TODAY),
                         "accounts_needed": [{"site": "acme", "company": "Acme", "jobs": 2}]})
    assert '<details id="sec-accounts"><summary>Accounts needed: 1 sites' in html_
    assert html_.index('id="sec-needs"') < html_.index('id="sec-accounts"') < html_.index('id="sec-applied"')


# ── the helpers scripts/agent.py imports ─────────────────────────────────────

def test_pickable_tailorable_retailorable():
    assert dash.pickable(job("r", status="ready"))
    assert dash.pickable(job("m", status="manual"))
    assert not dash.pickable(job("a", status="applied"))
    assert not dash.pickable(job("m", status="manual", apply_notes="referral: ask Sam"))  # referral: apply by hand
    assert not dash.pickable(job("i", status="ready", url="https://www.indeed.com/viewjob?jk=1"))  # no company link
    assert dash.tailorable(job("t", status="rated", resume_file=""))
    assert not dash.tailorable(job("t", status="rated", resume_file="resumes/x.pdf"))
    assert not dash.tailorable(job("t", status="ready", resume_file=""))
    assert dash.retailorable(job("r", status="ready", resume_file="resumes/r.pdf"))
    assert dash.retailorable(job("m", status="manual", resume_file="resumes/m.pdf"))
    assert not dash.retailorable(job("b", status="manual", resume_file=""))
    assert not dash.retailorable(job("t", status="rated", resume_file="resumes/x.pdf"))

