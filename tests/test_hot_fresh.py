from __future__ import annotations

import json
import urllib.error
from datetime import timedelta

import pytest
from test_sheet_cli import NOW, TARGETS, FakeSheet, fake_guard, job

from jobbot import filters
from jobbot import jobqueue as q
from scripts import notify, rating_tools
from scripts import sheet as cli


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(q, "now", lambda: NOW)


def ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── 1. location leak ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("loc", ["", "Remote", "Remote - US", "Anywhere in the US", "United States", "NYC", "SF",
                                 "Bay Area", "Washington, DC", "LA", "Silicon Valley", "Seattle, WA"])
def test_identifiable_or_remote_locations_pass(loc):
    assert filters.location_unidentified(loc) is False
    assert q.skip_reason(job("a", location=loc), TARGETS, NOW) is None


@pytest.mark.parametrize("loc", ["Worldwide", "2 Locations", "Shanghai, CN", "Seoul, KR", "Casablanca, Morocco"])
def test_unidentified_locations_skip(loc):
    reason = q.skip_reason(job("a", location=loc), TARGETS, NOW)
    assert reason and reason.startswith("location")  # known countries are caught earlier by the US/Europe filter


@pytest.mark.parametrize("loc", ["Worldwide", "2 Locations", "Chengdu, CN"])
def test_unknown_locations_get_the_new_reason(loc):
    assert q.skip_reason(job("a", location=loc), TARGETS, NOW) == "location not identifiably US"


def test_foreign_europe_city_still_skipped():
    assert q.skip_reason(job("a", location="Paris, FR"), TARGETS, NOW) == "location outside US/Europe"


def test_region_column_wins_over_location_text():
    assert q.skip_reason(job("a", location="Worldwide", region="us"), TARGETS, NOW) is None


# ── 3. keyword pre-score ─────────────────────────────────────────────────────

def test_keyword_score_whole_word_title_double_and_saturating():
    terms = ["python", "ml", "rag"]
    assert q.keyword_score({"title": "Engineer", "description": "We use Python and ML"}, terms) == pytest.approx(2 / 8)
    assert q.keyword_score({"title": "ML Engineer", "description": "Python"}, terms) == pytest.approx(3 / 8)
    assert q.keyword_score({"title": "x", "description": "pythonic html storage"}, terms) == 0.0  # whole words only
    many = [f"t{i}" for i in range(20)]
    assert q.keyword_score({"title": " ".join(many), "description": ""}, many) == 1.0


def test_prescore_terms_from_targets_and_builtin_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(tmp_path))  # no candidate files: no skills to fall back on
    assert q.prescore_terms({"prescore_terms": ["foo"]}) == ["foo"]
    assert q.prescore_terms({}) == []  # no candidate skills here, no built-in list: prescoring is off


def test_export_skips_low_keyword_but_not_empty_description(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("low", title="Backend Engineer", description="Manage warehouse shipping schedules."))
    sh.add("Jobs", **job("good", description="Python LLM agents RAG"))
    sh.add("Jobs", **job("empty", description="", scraped_at=ago(1)))
    res = q.export_new(sh, 60, tmp_path / "o.jsonl", False, targets=TARGETS, guard=fake_guard)
    jobs = sh.jobs()
    assert jobs["low"]["status"] == "skip" and "low keyword match" in jobs["low"]["fit_notes"]
    assert [r["job_key"] for r in res["exported"]] == ["good"]
    assert res["deferred_no_text"] == 1 and jobs["empty"]["status"] == "new"
    rec = json.loads((tmp_path / "o.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert 0 < rec["keyword_score"] <= 1


def test_export_ranks_by_keyword_first(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("weak", title="Data Engineer", description="Python sql"))
    sh.add("Jobs", **job("strong", title="LLM Agent Engineer", description="Python RAG evals pytorch nlp prompt"))
    res = q.export_new(sh, 1, tmp_path / "o.jsonl", False, targets=TARGETS, guard=fake_guard)
    assert [r["job_key"] for r in res["exported"]] == ["strong"]


def test_max_age_default_stays_21():
    assert q.DEFAULTS["max_age_days"] == 21


# ── 5. fresh mode ────────────────────────────────────────────────────────────

def test_fresh_hours_only_recent_rows_and_own_cap(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("new1", posted_at=ago(3)))
    sh.add("Jobs", **job("new2", posted_at=ago(5)))
    sh.add("Jobs", **job("new3", posted_at=ago(6)))
    sh.add("Jobs", **job("old", posted_at=ago(80), scraped_at=ago(80)))
    t = {**TARGETS, "fresh_max_per_run": 2}
    res = q.export_new(sh, 60, tmp_path / "o.jsonl", False, targets=t, guard=fake_guard, fresh_hours=24)
    assert len(res["exported"]) == 2 and res["export_limit"] == 2
    assert sh.jobs()["old"]["status"] == "new"  # untouched, left for the daily run
    full = q.export_new(sh, 60, tmp_path / "o2.jsonl", False, targets=TARGETS, guard=fake_guard)
    assert {r["job_key"] for r in full["exported"]} == {"new1", "new2", "new3", "old"}


def test_cli_fresh_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(tmp_path / "nocand"))  # the real candidate skills would prescore
    sh = FakeSheet()
    sh.add("Jobs", **job("a", posted_at=ago(2)))
    sh.add("Jobs", **job("b", posted_at=ago(100), scraped_at=ago(100)))
    out = tmp_path / "o.jsonl"
    assert cli.main(["export-new", "--fresh-hours", "24", "--out", str(out)], sh=sh) == 0
    assert [json.loads(x)["job_key"] for x in out.read_text(encoding="utf-8").splitlines()] == ["a"]


# ── hot marking ──────────────────────────────────────────────────────────────

def rate(tmp_path, sh, **rec):
    f = tmp_path / "r.jsonl"
    f.write_text(json.dumps({"status": "rated", **rec}) + "\n", encoding="utf-8")
    return q.import_ratings(sh, f, False, targets=TARGETS)


def test_hot_marked_for_fresh_high_fit_only(tmp_path):
    sh = FakeSheet()
    sh.add("Jobs", **job("hot", posted_at=ago(10)))
    sh.add("Jobs", **job("lowfit", posted_at=ago(10)))
    sh.add("Jobs", **job("old", posted_at=ago(100), scraped_at=ago(100)))
    sh.add("Jobs", **job("dq", posted_at=ago(10)))
    rate(tmp_path, sh, job_key="hot", fit_score=8)
    rate(tmp_path, sh, job_key="lowfit", fit_score=6)
    rate(tmp_path, sh, job_key="old", fit_score=9)
    rate(tmp_path, sh, job_key="dq", fit_score=9, disqualified=True)
    jobs = sh.jobs()
    assert jobs["hot"]["hot"] == "2026-06-10T12:00:00Z"
    assert not jobs["lowfit"]["hot"] and not jobs["old"]["hot"] and not jobs["dq"]["hot"]


def test_hot_stamp_is_kept_when_row_becomes_ready(tmp_path, monkeypatch):
    sh = FakeSheet()
    sh.add("Jobs", **job("a", posted_at=ago(10)))
    rate(tmp_path, sh, job_key="a", fit_score=8)
    monkeypatch.setattr(q, "now", lambda: NOW + timedelta(hours=1))
    rate(tmp_path, sh, job_key="a", status="ready")
    row = sh.jobs()["a"]
    assert row["status"] == "ready" and row["hot"] == "2026-06-10T12:00:00Z"


def test_hot_rows_listing_excludes_applied_and_rated_unless_all(tmp_path):
    sh = FakeSheet()
    for key, st in (("r", "ready"), ("m", "manual"), ("x", "applied"), ("t", "rated")):
        sh.add("Jobs", **job(key, status=st, hot=ago(1), priority="0.5"))
    sh.add("Jobs", **job("cold", status="ready"))
    assert {r["job_key"] for r in q.hot_rows(sh)} == {"r", "m"}
    assert {r["job_key"] for r in q.hot_rows(sh, include_rated=True)} == {"r", "m", "t"}


def test_pick_claim_prefers_hot_even_over_higher_priority():
    rows = [
        {"job_key": "a", "status": "ready", "company": "A", "ats": "greenhouse", "priority": "0.9"},
        {"job_key": "b", "status": "ready", "company": "B", "ats": "workday", "priority": "0.5", "hot": ago(1)},
    ]
    assert q.pick_claim(rows, None, {}, 2)["job_key"] == "b"
    assert q.pick_claim(rows[:1] + [{**rows[1], "hot": ""}], None, {}, 2)["job_key"] == "a"
    assert q.pick_claim(rows, "workday", {}, 2)["job_key"] == "b"


def test_cli_hot_json(capsys):
    sh = FakeSheet()
    sh.add("Jobs", **job("r", status="ready", hot=ago(1)))
    assert cli.main(["hot", "--json"], sh=sh) == 0
    assert json.loads(capsys.readouterr().out)[0]["job_key"] == "r"


def test_tailor_plan_only_flag_parses():
    args = rating_tools.build_parser().parse_args(["tailor-plan", "--only", "a", "b"])
    assert args.only == ["a", "b"]
    assert rating_tools.build_parser().parse_args(["tailor-plan"]).only is None
    assert rating_tools.build_parser().parse_args(["tailor-plan", "--only"]).only == []


# ── notify ───────────────────────────────────────────────────────────────────

class Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def capture(monkeypatch, fail=False):
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append((req, timeout))
        if fail:
            raise urllib.error.URLError("boom secret-topic")
        return Resp()

    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)
    return calls


def test_push_request_shape(monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", "secret-topic")
    calls = capture(monkeypatch)
    assert notify.push("Hot job", "Acme \u2014 ML Engineer (fit 8)", "https://x.test/j") is True
    req, timeout = calls[0]
    assert req.full_url == "https://ntfy.sh/secret-topic" and timeout == 10
    h = {k.lower(): v for k, v in req.header_items()}
    assert h["priority"] == "high" and h["tags"] == "briefcase" and h["click"] == "https://x.test/j"
    assert req.data.decode("utf-8") == "Acme \u2014 ML Engineer (fit 8)"


def test_push_without_topic_does_nothing(monkeypatch, caplog):
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    calls = capture(monkeypatch)
    assert notify.push("t", "m") is False and calls == []
    assert "NTFY_TOPIC" in caplog.text


def test_push_failure_is_swallowed_and_topic_not_logged(monkeypatch, caplog):
    monkeypatch.setenv("NTFY_TOPIC", "secret-topic")
    capture(monkeypatch, fail=True)
    assert notify.push("t", "m") is False
    assert "secret-topic" not in caplog.text


def test_push_dry_run_sends_nothing(monkeypatch, capsys):
    monkeypatch.setenv("NTFY_TOPIC", "secret-topic")
    calls = capture(monkeypatch)
    assert notify.push("t", "m", dry_run=True) is True and calls == []
    assert "secret-topic" not in capsys.readouterr().out


def test_notify_hot_is_idempotent_and_records(monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", "secret-topic")
    calls = capture(monkeypatch)
    sh = FakeSheet()
    sh.add("Jobs", **job("a", company="Acme", title="ML Engineer", status="ready", hot=ago(1), fit_score="8",
                         description="secret description"))
    sh.add("Jobs", **job("b", status="ready"))
    assert notify.notify_hot(sh, dry_run=True)["pushed"] == 1 and sh.jobs()["a"]["hot_notified"] == ""
    assert notify.notify_hot(sh)["pushed"] == 1
    assert sh.jobs()["a"]["hot_notified"] == "2026-06-10T12:00:00Z"
    assert notify.notify_hot(sh)["pushed"] == 0
    sent = [c[0].data.decode() for c in calls]
    assert sent == ["Acme \u2014 ML Engineer (fit 8)"]



def test_notify_hot_pushes_rated_rows_without_waiting_for_a_resume(monkeypatch):
    """Hot starts at fit 7, tailoring at 8: a rated fit-7 hot row is pushed at once, marked "no resume yet";
    applied rows and rows that are not hot are not."""
    monkeypatch.setenv("NTFY_TOPIC", "secret-topic")
    calls = capture(monkeypatch)
    sh = FakeSheet()
    sh.add("Jobs", **job("r", company="Beta", title="Data Scientist", status="rated", hot=ago(1), fit_score="7"))
    sh.add("Jobs", **job("x", status="applied", hot=ago(1), fit_score="9"))
    sh.add("Jobs", **job("n", status="rated", fit_score="7"))
    sh.add("Jobs", **job("old", status="rated", hot=ago(72), fit_score="7"))  # older than the 48 h hot window
    assert notify.notify_hot(sh)["pushed"] == 1
    assert sh.jobs()["r"]["hot_notified"] and not sh.jobs()["x"]["hot_notified"]
    assert [c[0].data.decode() for c in calls] == ["Beta \u2014 Data Scientist (fit 7, no resume yet)"]
    assert notify.notify_hot(sh)["pushed"] == 0


def test_failed_push_is_not_recorded(monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", "secret-topic")
    capture(monkeypatch, fail=True)
    sh = FakeSheet()
    sh.add("Jobs", **job("a", status="ready", hot=ago(1), fit_score="8"))
    assert notify.notify_hot(sh)["pushed"] == 0 and sh.jobs()["a"]["hot_notified"] == ""


def test_cli_test_and_hot_without_topic_exit_zero(monkeypatch):
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    monkeypatch.setattr(notify.config, "load_env", lambda: None)
    capture(monkeypatch)
    assert notify.main(["test"]) == 0
    assert notify.main(["hot", "--dry-run"], sh=FakeSheet()) == 0


def test_run_rating_allows_notify_hot():
    from pathlib import Path

    text = (Path(__file__).resolve().parent.parent / "scripts" / "run_rating.ps1").read_text(encoding="utf-8")
    assert "'Bash(python -m scripts.notify hot*)'" in text and "'PowerShell(python -m scripts.notify hot*)'" in text
    assert "[switch]$Fresh" in text
    # after the chunk loop, outside Claude: a run that stopped early still pushes waiting hot rows
    assert text.index("& python -m scripts.notify hot 2>&1") > text.index("for ($chunk = 1;")


def test_prescore_terms_from_candidate_skills_and_off_when_none(monkeypatch):
    from jobbot import candidate

    monkeypatch.setattr(candidate, "load_master", lambda: {"skills": [
        {"name": "IV insertion", "aliases": ["venipuncture", "git"]}, {"name": "CPR"}]})
    assert q.prescore_terms({}) == ["IV insertion", "venipuncture", "CPR"]
    assert "git" in q.prescore_terms({"prescore_ignore_terms": []})


def test_consulting_terms_default_and_override():
    row = {"company": "Acme Staffing", "description": "", "match_type": "unlisted"}
    assert q.looks_consulting(row)
    assert not q.looks_consulting(row, {"consulting_name_terms": ["recruiting"]})
    assert q.looks_consulting({**row, "company": "Zed Recruiting"}, {"consulting_name_terms": ["recruiting"]})
    assert not q.looks_consulting(row, {"consulting_name_terms": [], "consulting_desc_terms": []})
