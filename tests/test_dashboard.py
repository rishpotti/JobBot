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
    assert c == {"hot": 1, "ready": 2, "referral_manual": 2, "needs_you": 2, "applied": 2,
                 "applied_this_week": 1, "expired": 1, "rated_below_line": 1, "outreach": 2,
                 "rated_backlog_new": 1}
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


def test_missing_hot_column(tmp_path):
    sh = FakeSheet(drop_cols=("hot",))
    sh.add("Jobs", **job("1"))
    assert dash.main(["--out", str(tmp_path / "d.html")], sh=sh) == 0
    assert dash.section_counts(dash.collect(sh, TODAY))["hot"] == 0


def test_empty_sheet(tmp_path):
    out = tmp_path / "d.html"
    assert dash.main(["--out", str(out)], sh=FakeSheet()) == 0
    assert "Nothing here." in out.read_text(encoding="utf-8")
