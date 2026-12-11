from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from jobbot import candidate
from jobbot import jobqueue as q
from scripts import rating_tools as rt

EXAMPLE = Path(__file__).resolve().parent.parent / "candidate.example"
TARGETS = {**q.DEFAULTS, "tailor_top_n": 25}


@pytest.fixture(autouse=True)
def _candidate(monkeypatch):
    monkeypatch.setenv(candidate.ENV_VAR, str(EXAMPLE))


def job(key, **kw):
    base = {"job_key": key, "company": f"Co{key}", "title": "ML Engineer", "location": "Remote, US",
            "url": f"https://x/{key}", "ats": "greenhouse", "posted_at": "2026-06-10", "match_type": "list",
            "is_priority": False, "apply_channel": "", "salary_min": None, "salary_max": None,
            "salary_currency": "USD", "flags": "", "guard": "clean",
            "description": "Requirements:\nPython\nPyTorch\nKubernetes"}
    return {**base, **kw}


def score(key, fit=7, **kw):
    base = {"job_key": key, "fit": fit, "must_haves": ["Python", "Kubernetes"], "nice_to_haves": ["Spark"],
            "disqualifiers_confirmed": [], "missing": [], "best_variant": "ml", "reason": "good fit",
            "pay_estimate_usd": None}
    return {**base, **kw}


@pytest.fixture
def work(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    return w


def put(work, name, rows):
    rt.write_jsonl(work / name, rows)


def put_scores(work, name, arr, raw=None):
    (work / "scores").mkdir(exist_ok=True)
    (work / "scores" / name).write_text(raw if raw is not None else json.dumps(arr), encoding="utf-8")


# ── batches + brief ──────────────────────────────────────────────────────────

def test_batches_split_and_brief_has_no_pii(work):
    put(work, "to_rate.jsonl", [job(str(i)) for i in range(23)])
    (work / "batches").mkdir()
    (work / "batches" / "batch_99.jsonl").write_text("stale")
    res = rt.cmd_batches(work, 10, allow_example=True)
    assert res["jobs"] == 23 and res["batches"] == 3
    files = sorted(p.name for p in (work / "batches").glob("*"))
    assert files == ["batch_01.jsonl", "batch_02.jsonl", "batch_03.jsonl"]
    assert len(rt.read_jsonl(work / "batches" / "batch_03.jsonl")) == 3
    first = rt.read_jsonl(work / "batches" / "batch_01.jsonl")[0]
    assert "url" not in first and first["description"].startswith("Requirements")
    brief = (work / "candidate_brief.md").read_text(encoding="utf-8")
    prof = candidate.load_profile()
    for secret in (prof["email"], prof["phone"], prof["location"], "linkedin.com"):
        assert secret not in brief
    assert "acme-1" in brief and "sk-python" in brief and "needs sponsorship" in brief
    assert "citizenship" in brief


def test_batches_clears_old_run_state(work):
    put(work, "to_rate.jsonl", [job("a")])
    put(work, "ratings.jsonl", [{"job_key": "old"}])
    put_scores(work, "pass1_01.json", [])
    rt.cmd_batches(work, 10, allow_example=True)
    assert not (work / "ratings.jsonl").exists() and not list((work / "scores").glob("*"))


# ── merge ────────────────────────────────────────────────────────────────────

def test_merge_validates_normalizes_and_reports(work):
    put(work, "to_rate.jsonl", [job(k) for k in "abcdef"])
    put_scores(work, "pass1_01.json", [
        score("a", 7.26), score("b", 11), score("c", best_variant="zz"),
        score("zzz"), score("a", 8, reason="  second\n copy "),
    ])
    put_scores(work, "pass1_02.json", None, raw="Here you go:\n```json\n" + json.dumps([score("d")]) + "\n```")
    put_scores(work, "pass1_03.json", None, raw="not json at all")
    res = rt.cmd_merge(work, 1)
    assert res["valid"] == 2 and res["missing"] == ["b", "c", "e", "f"]
    errors = " | ".join(f"{r.get('job_key')}:{r['error']}" for r in res["rejected"])
    assert "b:fit must be" in errors and "c:best_variant" in errors and "zzz:unknown" in errors
    assert any(r["file"] == "pass1_03.json" for r in res["rejected"])
    rows = {r["job_key"]: r for r in rt.read_jsonl(work / "ratings_pass1.jsonl")}
    assert rows["a"]["fit"] == 8.0 and rows["a"]["reason"] == "second copy"  # last duplicate wins, cleaned


def test_merge_pass1_requires_files(work):
    put(work, "to_rate.jsonl", [job("a")])
    with pytest.raises(rt.ToolError):
        rt.cmd_merge(work, 1)


def test_cli_merge_exit_codes(work, capsys):
    put(work, "to_rate.jsonl", [job("a")])
    put_scores(work, "pass1_01.json", [score("a", 99)])
    assert rt.main(["--work-dir", str(work), "merge", "--pass", "1"]) == 2
    put_scores(work, "pass1_01.json", [score("a")])
    assert rt.main(["--work-dir", str(work), "merge", "--pass", "1"]) == 0
    assert rt.main(["--work-dir", str(work), "merge", "--pass", "2"]) == 1  # no pass 2 files: ERROR line


# ── top + finalize ───────────────────────────────────────────────────────────

def test_top_skips_disqualified_and_orders_by_fit(work):
    put(work, "to_rate.jsonl", [job(k) for k in "abcde"])
    put(work, "ratings_pass1.jsonl", [
        score("a", 5), score("b", 9), score("c", 9, disqualifiers_confirmed=["PhD required"]),
        score("d", 9), score("e", 2)])
    res = rt.cmd_top(work, 3, 2)
    assert res["job_keys"] == ["b", "d", "a"] and res["batches"] == 2
    assert [j["job_key"] for j in rt.read_jsonl(work / "batches" / "rescore_01.jsonl")] == ["b", "d"]
    assert "description" in rt.read_jsonl(work / "batches" / "rescore_02.jsonl")[0]


def test_finalize_pass2_overrides_and_import_format(work):
    put(work, "to_rate.jsonl", [job("a", is_priority=True), job("b"), job("c")])
    put(work, "ratings_pass1.jsonl", [score("a", 6), score("b", 8), score("c", 9, disqualifiers_confirmed=["PhD"])])
    put(work, "ratings_pass2.jsonl", [score("a", 9, best_variant="swe", pay_estimate_usd=150000)])
    res = rt.cmd_finalize(work, TARGETS)
    assert res == {"rated": 3, "from_pass2": 1, "disqualified": 1, "failed_attempts": 0}
    out = {r["job_key"]: r for r in rt.read_jsonl(work / "ratings.jsonl")}
    assert out["a"]["fit_score"] == 9 and out["a"]["status"] == "rated" and out["a"]["missing_reqs"] == []
    assert "variant=swe" in out["a"]["fit_notes"] and "pay_est=$150000" in out["a"]["fit_notes"]
    assert out["b"]["fit_score"] == 8 and "variant=ml" in out["b"]["fit_notes"]
    assert out["c"]["disqualified"] is True and "DQ: PhD" in out["c"]["fit_notes"]
    for rec in out.values():
        assert q.validate_rating(rec) is None
    full = {r["job_key"]: r for r in rt.read_jsonl(work / "ratings_full.jsonl")}
    assert full["a"]["best_variant"] == "swe" and full["a"]["priority"] > full["b"]["priority"]


# ── tailor-plan / decide / collect ───────────────────────────────────────────

class FakeRender:
    def __init__(self):
        self.calls = []

    def __call__(self, variant, out_dir, work_dir):
        self.calls.append(variant)
        out_dir.mkdir(parents=True, exist_ok=True)
        pdf = out_dir / f"{variant}.pdf"
        pdf.write_bytes(b"%PDF-fake " + variant.encode())
        return pdf


BASE_TEXT = {"ml": "Python PyTorch Kubernetes Spark", "swe": "Python Go"}


def fake_text(path):
    return BASE_TEXT[Path(path).stem]


def seed(work):
    put(work, "to_rate.jsonl", [job("a", company="Alpha"), job("b", company="Beta"), job("c", company="Gamma"),
                                job("d", company="Delta", apply_channel="waas")])
    put(work, "ratings_pass1.jsonl", [
        score("a", 9, must_haves=["Python", "Kubernetes"], nice_to_haves=["Spark"]),
        score("b", 8, best_variant="swe", must_haves=["Python", "Kubernetes"], nice_to_haves=[]),
        score("c", 7, must_haves=["Python", "Rust"], nice_to_haves=[]),
        score("d", 1, disqualifiers_confirmed=["PhD"]),
    ])
    rt.cmd_finalize(work, TARGETS)


def test_tailor_plan_renders_each_variant_once_per_day(work, tmp_path):
    seed(work)
    fake = FakeRender()
    root = tmp_path / "repo"
    res = rt.cmd_tailor_plan(work, 10, False, TARGETS, base_root=root, renderer=fake, text_fn=fake_text)
    assert sorted(fake.calls) == ["ml", "swe"] and res["rows"] == 3  # DQ row excluded
    assert (root / "resumes" / "base" / "ml.pdf").is_file()
    left = {(x["job_key"], x["requirement"]) for x in rt.read_jsonl(work / "leftovers.jsonl")}
    assert left == {("b", "Kubernetes"), ("c", "Rust")}
    fake.calls.clear()
    rt.cmd_tailor_plan(work, 10, False, TARGETS, base_root=root, renderer=fake, text_fn=fake_text)
    assert fake.calls == []  # today's PDFs are reused


def test_tailor_plan_top_limits_rows_and_dry_run_stays_in_work(work, tmp_path):
    seed(work)
    fake = FakeRender()
    res = rt.cmd_tailor_plan(work, 1, True, TARGETS, base_root=tmp_path / "repo", renderer=fake, text_fn=fake_text)
    assert res["rows"] == 1 and (work / "base_dry").is_dir() and not (tmp_path / "repo").exists()


def run_decide(work, tmp_path, judgments=None, dry=False):
    seed(work)
    root = tmp_path  # work.parent: the fake repo root
    rt.cmd_tailor_plan(work, 10, False, TARGETS, base_root=root, renderer=FakeRender(), text_fn=fake_text)
    jpath = work / "judgments.json"
    if judgments is not None:
        jpath.write_text(json.dumps(judgments), encoding="utf-8")
    res = rt.cmd_decide(work, jpath, dry, TARGETS, resumes_dir=root / "resumes",
                        profile=candidate.load_profile(), variants=candidate.load_variants(), text_fn=fake_text)
    return res, root


def test_decide_as_is_swap_gap_and_copies(work, tmp_path):
    judg = {"b": {"Kubernetes": "supported:acme-1"}, "c": {"Rust": "unsupported"}}
    res, root = run_decide(work, tmp_path, judg)
    assert res["counts"] == {"as_is": 1, "swap": 1, "gap": 1} and res["to_tailor"] == 1
    dec = {d["job_key"]: d for d in rt.read_jsonl(work / "decisions.jsonl")}
    assert dec["a"]["tailor_decision"] == "as_is" and dec["a"]["coverage"] == "must 2/2, nice 1/1"
    assert dec["a"]["resume_file"].endswith("Alex_Example_Resume_Alpha.pdf")
    assert (root / "resumes" / rt.safe_key("a") / "Alex_Example_Resume_Alpha.pdf").read_bytes() == b"%PDF-fake ml"
    assert dec["c"]["missing_reqs"] == ["Rust"]
    assert (root / "resumes" / rt.safe_key("c") / "Alex_Example_Resume_Gamma.pdf").is_file()
    assert not (root / "resumes" / "Alex_Example_Resume_Beta.pdf").exists()
    tt = rt.read_jsonl(work / "to_tailor.jsonl")
    assert [t["job_key"] for t in tt] == ["b"] and tt[0]["swap_ids"] == ["acme-1"]
    assert tt[0]["variant"] == "swe" and tt[0]["plan_path"] == f"work/plans/{rt.safe_key('b')}.json"
    assert tt[0]["must_haves"] == ["Python", "Kubernetes"] and tt[0]["cover_letter_required"] is False


def test_decide_missing_judgments_means_unsupported_and_dry_run_copies_nothing(work, tmp_path):
    res, root = run_decide(work, tmp_path, None, dry=True)
    assert res["counts"] == {"as_is": 1, "gap": 2}
    assert [p.name for p in (root / "resumes").glob("*.pdf")] == []


def test_decide_flat_judgments_apply_to_every_job(work, tmp_path):
    res, _ = run_decide(work, tmp_path, {"Kubernetes": "implied", "Rust": "implied"})
    assert res["counts"] == {"as_is": 3}


def test_collect_marks_ready_only_with_files(work, tmp_path):
    judg = {"b": {"Kubernetes": "supported:acme-1"}, "c": {"Rust": "unsupported"}}
    _, root = run_decide(work, tmp_path, judg)
    work2 = work
    res = rt.cmd_collect(work2)
    assert {r["job_key"] for r in rt.read_jsonl(work2 / "ready.jsonl")} == {"a", "c"}
    assert res["not_ready"][0]["job_key"] == "b"
    # tailor-resume for b renders its PDF + diff, and writes a cover letter
    (root / "resumes" / rt.safe_key("b")).mkdir(parents=True, exist_ok=True)
    (root / "resumes" / rt.safe_key("b") / "Alex_Example_Resume_Beta.pdf").write_bytes(b"%PDF")
    (work2 / "diffs").mkdir()
    (work2 / "diffs" / f"{rt.safe_key('b')}.txt").write_text("diff")
    (work2 / "covers").mkdir()
    (work2 / "covers" / f"{rt.safe_key('b')}.txt").write_text("Dear team")
    rt.cmd_collect(work2)
    ready = {r["job_key"]: r for r in rt.read_jsonl(work2 / "ready.jsonl")}
    assert set(ready) == {"a", "b", "c"}
    assert ready["b"]["cover_letter_file"] == f"work/covers/{rt.safe_key('b')}.txt"
    assert ready["a"]["cover_letter_file"] == ""
    assert ready["b"]["status"] == "ready" and ready["b"]["tailor_decision"] == "swap"
    assert ready["c"]["tailor_decision"] == "gap" and ready["c"]["missing_reqs"] == ["Rust"]
    for rec in ready.values():
        assert q.validate_rating(rec) is None


# ── notes ────────────────────────────────────────────────────────────────────

def seed_ready(work):
    put(work, "to_rate.jsonl", [job("w", apply_channel="waas"), job("x"), job("y")])
    put(work, "ratings_full.jsonl", [{"job_key": "w", "priority": 0.5}, {"job_key": "x", "priority": 0.9},
                                     {"job_key": "y", "priority": 0.4}])
    put(work, "ready.jsonl", [{"job_key": k, "status": "ready"} for k in "wxy"])


def test_notes_list_and_import(work):
    seed_ready(work)
    res = rt.cmd_notes_list(work, TARGETS)
    assert res == {"founder_notes": 1, "contact_plans": 1, "file": "work/notes_todo.jsonl"}
    todo = {(t["job_key"], t["needs"]) for t in rt.read_jsonl(work / "notes_todo.jsonl")}
    assert todo == {("w", "apply_notes"), ("x", "contact_plan")}
    src = work / "notes.json"
    src.write_text(json.dumps({
        "w": {"apply_notes": "Hi founders,\n I like your work."}, "x": {"contact_plan": "UNC alumni on infra"},
        "y": {"apply_notes": "z" * 601}, "nope": {"apply_notes": "x"}, "bad": "str"}), encoding="utf-8")
    out = rt.cmd_notes_import(work, src)
    assert out["notes"] == 2 and {r["job_key"] for r in out["rejected"]} == {"y", "nope", "bad"}
    rows = {r["job_key"]: r for r in rt.read_jsonl(work / "notes.jsonl")}
    assert rows["w"] == {"job_key": "w", "status": "ready", "apply_notes": "Hi founders, I like your work."}
    assert rows["x"]["contact_plan"] == "UNC alumni on infra"
    for rec in rows.values():
        assert q.validate_rating(rec) is None


def test_cli_errors_are_one_line(work, capsys):
    assert rt.main(["--work-dir", str(work), "finalize"]) == 1
    assert "ERROR:" in capsys.readouterr().err
    assert os.environ.get(candidate.ENV_VAR)


def test_batches_refuses_example_candidate_unless_allowed(work):
    put(work, "to_rate.jsonl", [job("1")])
    with pytest.raises(SystemExit, match="example"):
        rt.cmd_batches(work, 10)
    rt.cmd_batches(work, 10, allow_example=True)
    assert (work / "resume_guide.md").read_text(encoding="utf-8").strip()


# ── fit floor, scoring facts ─────────────────────────────────────────────────

def test_brief_includes_scoring_facts_from_profile(work):
    put(work, "to_rate.jsonl", [job("1")])
    rt.cmd_batches(work, 10, allow_example=True)
    brief = (work / "candidate_brief.md").read_text(encoding="utf-8")
    assert "scoring facts" in brief and "0-2 years of professional experience" in brief
    assert "coursework only" in brief


def test_tailor_plan_skips_rows_below_min_fit_ready(work, tmp_path):
    put(work, "to_rate.jsonl", [job("lo"), job("edge"), job("hi")])
    put(work, "ratings_pass1.jsonl", [score("lo", 5), score("edge", 6), score("hi", 9)])
    rt.cmd_finalize(work, TARGETS)
    fake = FakeRender()
    res = rt.cmd_tailor_plan(work, 10, False, TARGETS, base_root=tmp_path / "repo", renderer=fake, text_fn=fake_text)
    assert res["rows"] == 2 and res["min_fit_ready"] == 6
    assert {p["job_key"] for p in rt.read_jsonl(work / "tailor_plan.jsonl")} == {"edge", "hi"}
    res = rt.cmd_tailor_plan(work, 10, False, {**TARGETS, "min_fit_ready": 3}, base_root=tmp_path / "repo",
                             renderer=fake, text_fn=fake_text)
    assert res["rows"] == 3


def test_decide_ignores_stale_plan_rows_below_floor(work, tmp_path):
    seed(work)
    rt.cmd_tailor_plan(work, 10, False, {**TARGETS, "min_fit_ready": 0}, base_root=tmp_path,
                       renderer=FakeRender(), text_fn=fake_text)  # plan made under a lower floor: a, b, c
    res = rt.cmd_decide(work, work / "judgments.json", True, {**TARGETS, "min_fit_ready": 9},
                        resumes_dir=tmp_path / "resumes", profile=candidate.load_profile(),
                        variants=candidate.load_variants(), text_fn=fake_text)
    assert res["decided"] == 1 and [d["job_key"] for d in rt.read_jsonl(work / "decisions.jsonl")] == ["a"]
