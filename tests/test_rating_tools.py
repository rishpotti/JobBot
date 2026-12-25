from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from jobbot import candidate
from jobbot import jobqueue as q
from scripts import rating_tools as rt

EXAMPLE = Path(__file__).resolve().parent.parent / "candidate.example"
TARGETS = {**q.DEFAULTS, "tailor_top_n": 25, "min_fit_tailor": 6}  # the 8 default has its own tests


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
    files = {d["job_key"]: root / d["resume_file"] for d in rt.read_jsonl(work / "decisions.jsonl")}
    assert files["a"].read_bytes() == b"%PDF-fake ml" and files["a"].parent.parent == root / "resumes"
    assert files["a"].parent.name.startswith("Alpha_") and files["a"].parent.name.endswith(rt.safe_key("a")[-8:])
    assert dec["c"]["missing_reqs"] == ["Rust"]
    assert files["c"].is_file() and files["c"].name == "Alex_Example_Resume_Gamma.pdf"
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
    b_pdf = root / next(d for d in rt.read_jsonl(work2 / "decisions.jsonl") if d["job_key"] == "b")["resume_file"]
    b_pdf.parent.mkdir(parents=True, exist_ok=True)
    b_pdf.write_bytes(b"%PDF")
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
    assert res["rows"] == 2 and res["min_fit_tailor"] == 6
    assert {p["job_key"] for p in rt.read_jsonl(work / "tailor_plan.jsonl")} == {"edge", "hi"}
    res = rt.cmd_tailor_plan(work, 10, False, {**TARGETS, "min_fit_ready": 3, "min_fit_tailor": 3},
                             base_root=tmp_path / "repo",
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


def test_custom_variant_names_drive_validation_brief_and_default(tmp_path, monkeypatch):
    import shutil

    import yaml

    cdir = tmp_path / "cand"
    shutil.copytree(EXAMPLE, cdir)
    data = yaml.safe_load((cdir / "variants.yaml").read_text(encoding="utf-8"))
    data["variants"] = {"clinical": data["variants"]["ml"], "ward": data["variants"]["swe"]}
    (cdir / "variants.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setenv(candidate.ENV_VAR, str(cdir))
    assert rt.normalize_score(score("a", best_variant="ward"))["best_variant"] == "ward"
    with pytest.raises(ValueError, match="clinical/ward"):
        rt.normalize_score(score("a", best_variant="ml"))
    assert candidate.default_variant() == "clinical"


# ── min_fit_tailor, explicit (hand-picked) rows, combined steps ──────────────

T8 = {**q.DEFAULTS, "tailor_top_n": 2}  # min_fit_tailor defaults to 8


def test_min_fit_tailor_defaults_to_8_and_never_below_ready_line():
    assert q.tailor_floor({}) == 8
    assert q.tailor_floor({"min_fit_tailor": 5, "min_fit_ready": 6}) == 6
    assert candidate.TARGET_DEFAULTS["min_fit_tailor"] == 8


def test_tailor_plan_picks_only_fit_8_plus_and_top_n_is_a_chunk_limit(work, tmp_path):
    put(work, "to_rate.jsonl", [job(k) for k in "abcde"])
    put(work, "ratings_pass1.jsonl", [score("a", 9), score("b", 9), score("c", 9), score("d", 7), score("e", 8)])
    rt.cmd_finalize(work, T8)
    res = rt.cmd_tailor_plan(work, 2, False, T8, base_root=tmp_path, renderer=FakeRender(), text_fn=fake_text)
    keys = {p["job_key"] for p in rt.read_jsonl(work / "tailor_plan.jsonl")}
    assert res["rows"] == 2 and res["left_over"] == 2 and "d" not in keys  # 7 never; the rest wait for the next chunk
    res = rt.cmd_tailor_plan(work, 25, False, T8, base_root=tmp_path, renderer=FakeRender(), text_fn=fake_text)
    assert res["rows"] == 4 and res["left_over"] == 0  # every 8+ row fits when the chunk limit allows it


def test_explicit_rows_skip_fit_floor_and_top_cap_through_decide_and_collect(work, tmp_path):
    base = {"description": "d", "must_haves": ["Python"], "nice_to_haves": [], "missing": [], "best_variant": "ml",
            "priority": 0.1}
    put(work, "backlog.jsonl", [
        {"job_key": "p1", "company": "P1", "title": "ML", "fit": 5, "explicit": True, "manual_pick": True, **base},
        {"job_key": "p2", "company": "P2", "title": "ML", "fit": 7, "explicit": True, "manual_pick": True, **base},
        {"job_key": "auto", "company": "A", "title": "ML", "fit": 9, **base}])
    res = rt.cmd_tailor_plan(work, 0, False, T8, base_root=tmp_path, renderer=FakeRender(), text_fn=fake_text)
    assert res["rows"] == 2  # both picks despite top 0 and fit 5/7; the automatic row is capped out
    plan = rt.read_jsonl(work / "tailor_plan.jsonl")
    assert all(p["manual_pick"] for p in plan)
    rt.cmd_decide(work, work / "judgments.json", False, T8, resumes_dir=tmp_path / "resumes",
                  profile=candidate.load_profile(), variants=candidate.load_variants(), text_fn=fake_text)
    out = rt.cmd_collect(work)
    assert out["ready"] == 2
    assert all(r["manual_pick"] and r["status"] == "ready" for r in rt.read_jsonl(work / "ready.jsonl"))


def test_manual_pick_record_ends_manual_in_import_ratings(tmp_path):
    from test_sheet_cli import FakeSheet
    from test_sheet_cli import job as sjob

    sh = FakeSheet()
    sh.add("Jobs", **sjob("lo", status="rated", fit_score=5))
    sh.add("Jobs", **sjob("mid", status="rated", fit_score=7))
    sh.add("Jobs", **sjob("plain", status="rated", fit_score=5))
    f = tmp_path / "ready.jsonl"
    rt.write_jsonl(f, [
        {"job_key": "lo", "status": "ready", "tailor_decision": "as_is", "coverage": "1/1", "missing_reqs": [],
         "resume_file": "resumes/a.pdf", "cover_letter_file": "", "manual_pick": True},
        {"job_key": "mid", "status": "ready", "tailor_decision": "as_is", "coverage": "1/1", "missing_reqs": [],
         "resume_file": "resumes/b.pdf", "cover_letter_file": "", "manual_pick": True},
        {"job_key": "plain", "status": "ready", "tailor_decision": "as_is", "coverage": "1/1", "missing_reqs": [],
         "resume_file": "resumes/c.pdf", "cover_letter_file": ""}])
    res = q.import_ratings(sh, f, False, targets=T8)
    assert res["rated"] == 3 and not res["rejected"]
    rows = sh.jobs()
    assert rows["lo"]["status"] == "manual" and rows["lo"]["resume_file"] == "resumes/a.pdf"
    assert rows["mid"]["status"] == "manual"
    assert rows["plain"]["status"] == "rated"  # no pick flag and below the ready line: still never ready


def test_backlog_export_floor_and_explicit_picks():
    from test_sheet_cli import FakeSheet, fake_guard
    from test_sheet_cli import job as sjob

    sh = FakeSheet()
    for k, fit in (("f9", 9), ("f7", 7), ("f4", 4)):
        sh.add("Jobs", **sjob(k, status="rated", fit_score=fit, priority=0.5, fit_notes="x | variant=ml"))
    sh.add("Jobs", **sjob("rdy", status="ready", fit_score=6, priority=0.5, resume_file="resumes/missing.pdf"))
    import tempfile

    out = Path(tempfile.mkdtemp()) / "b.jsonl"
    kw = {"targets": T8, "guard": fake_guard, "sources_mtime": 0.0}
    q.export_tailor_backlog(sh, 10, out, True, **kw)
    assert [r["job_key"] for r in rt.read_jsonl(out)] == ["f9"]
    q.export_tailor_backlog(sh, 10, out, True, job_keys=["f7", "f4", "f9"], **kw)
    recs = {r["job_key"]: r for r in rt.read_jsonl(out)}
    assert set(recs) == {"f9", "f7", "f4"} and all(r["explicit"] and r["manual_pick"] for r in recs.values())


class StubRunner(rt.SheetRunner):
    def __init__(self, write=None):
        super().__init__(sh=object())
        self.calls: list[list[str]] = []
        self.write = write or {}

    def call(self, argv):
        self.calls.append(argv)
        fn = self.write.get(argv[0])
        if fn:
            fn(argv)
        return f"{argv[0]} ok\nsecond line"


def _outpath(argv):
    return Path(argv[argv.index("--out") + 1])


def test_prepare_runs_reset_exports_and_batches(work):
    put(work, "ratings_pass1.jsonl", [score("stale")])  # stale stage file must be cleared
    runner = StubRunner({"export-new": lambda a: rt.write_jsonl(_outpath(a), [job("a"), job("b"), job("c")]),
                         "export-tailor-backlog": lambda a: rt.write_jsonl(_outpath(a), [])})
    res = rt.cmd_prepare(work, False, True, 2, 60, True, runner, T8)
    assert res["status"] == "ok" and res["to_rate"] == 3 and res["batch_count"] == 2
    assert len(res["batches"]) == 2 and not (work / "ratings_pass1.jsonl").exists()
    assert (work / "candidate_brief.md").is_file()
    assert runner.calls[0][0] == "export-new" and "--dry-run" in runner.calls[0]
    assert "--fresh-hours" not in runner.calls[0]
    assert runner.calls[1][:3] == ["export-tailor-backlog", "--max", "2"]


def test_prepare_fresh_flags_and_nothing_to_rate(work):
    runner = StubRunner({"export-new": lambda a: rt.write_jsonl(_outpath(a), []),
                         "export-tailor-backlog": lambda a: rt.write_jsonl(_outpath(a), [])})
    res = rt.cmd_prepare(work, True, False, 10, 60, True, runner, T8)
    assert res["status"] == "nothing_to_rate" and res["batches"] == []
    assert "--fresh-hours" in runner.calls[0] and "24" in runner.calls[0] and "--hot-only" in runner.calls[1]
    assert "--dry-run" not in runner.calls[0]


def test_prepare_backlog_only_still_writes_brief(work):
    runner = StubRunner({"export-new": lambda a: rt.write_jsonl(_outpath(a), []),
                         "export-tailor-backlog": lambda a: rt.write_jsonl(_outpath(a), [job("x")])})
    res = rt.cmd_prepare(work, False, True, 10, 60, True, runner, T8)
    assert res["status"] == "ok" and res["batches"] == [] and (work / "candidate_brief.md").is_file()


def test_rescore_prep_then_finish_matches_the_individual_steps(work, tmp_path):
    put(work, "to_rate.jsonl", [job("a"), job("b"), job("c")])
    put_scores(work, "pass1_01.json", [score("a", 9), score("b", 8), score("c", 3)])
    res = rt.cmd_rescore_prep(work, 2, 10)
    assert res["merge_pass1"]["valid"] == 3 and res["rescore_selected"] == 2 and len(res["rescore_batches"]) == 1
    put_scores(work, "pass2_01.json", [score("a", 10), score("b", 8)])
    runner = StubRunner()
    out = rt.cmd_finish(work, False, True, runner, T8, base_root=tmp_path, renderer=FakeRender(), text_fn=fake_text)
    assert out["merge_pass2"]["valid"] == 2 and out["finalize"]["rated"] == 3
    assert runner.calls == [["import-ratings", str(work / "ratings.jsonl"), "--dry-run"]]
    assert out["tailor_plan"]["rows"] == 2  # a (10) and b (8); c is 3
    full = {r["job_key"]: r for r in rt.read_jsonl(work / "ratings_full.jsonl")}
    assert full["a"]["fit"] == 10


def test_finish_with_no_new_rows_goes_straight_to_tailor_plan_and_fresh_uses_hot_keys(work, tmp_path, monkeypatch):
    base = {"description": "d", "must_haves": ["Python"], "nice_to_haves": [], "missing": [], "best_variant": "ml"}
    put(work, "backlog.jsonl", [{"job_key": "h", "company": "H", "title": "ML", "fit": 9, "priority": 0.9, **base},
                                {"job_key": "n", "company": "N", "title": "ML", "fit": 9, "priority": 0.8, **base}])
    runner = StubRunner()
    monkeypatch.setattr(q, "hot_rows", lambda sh, include_rated=False: [{"job_key": "h"}])
    out = rt.cmd_finish(work, True, True, runner, T8, base_root=tmp_path, renderer=FakeRender(), text_fn=fake_text)
    assert runner.calls == [] and "finalize" not in out and out["hot_keys"] == 1
    assert [p["job_key"] for p in rt.read_jsonl(work / "tailor_plan.jsonl")] == ["h"]


def test_publish_collects_and_imports_ready_rows(work):
    runner = StubRunner()
    put(work, "decisions.jsonl", [])
    out = rt.cmd_publish(work, True, runner)
    assert out["ready"] == 0 and runner.calls == []  # nothing ready: no import call


def test_sheet_runner_raises_on_nonzero_exit():
    from test_sheet_cli import FakeSheet

    runner = rt.SheetRunner(sh=FakeSheet(), ensure=lambda sh: None)
    with pytest.raises(rt.ToolError):
        runner.call(["claim", "--job-key", "nope", "--out", "x.json", "--dry-run"])


def test_cli_prepare_error_is_one_line_and_nonzero(work, capsys, monkeypatch):
    def boom(*a, **k):
        raise rt.ToolError("sheet export-new exited 1: boom")

    monkeypatch.setattr(rt, "cmd_prepare", boom)
    assert rt.main(["--work-dir", str(work), "prepare", "--dry-run"]) == 1
    assert "ERROR" in capsys.readouterr().err


def test_fresh_schedule_is_three_runs_and_small_runs_are_skipped():
    root = Path(__file__).resolve().parent.parent
    tasks = (root / "scripts" / "install_tasks.ps1").read_text(encoding="utf-8")
    assert "'09:00', '13:00', '18:00'" in tasks and "RepeatHours" not in tasks
    ps1 = (root / "scripts" / "run_rating.ps1").read_text(encoding="utf-8")
    assert "[int]$MinFreshRows = 3" in ps1
    assert "$Fresh -and $probeN -ge 0 -and $probeN -lt $MinFreshRows -and $backlogN -le 0" in ps1
    assert "scripts.rating_tools *" in ps1  # prepare/finish/publish run under the existing pattern


def test_session_done_marks_only_a_tailor_window(tmp_path, monkeypatch):
    from scripts import rating_tools as rt_mod

    monkeypatch.delenv("JOBBOT_TAILOR_SESSION", raising=False)
    assert rt_mod.cmd_session_done(tmp_path)["session_done"] is False
    assert not (tmp_path / "tailor_sessions").exists()
    monkeypatch.setenv("JOBBOT_TAILOR_SESSION", "../evil")
    assert rt_mod.cmd_session_done(tmp_path)["session_done"] is False
    monkeypatch.setenv("JOBBOT_TAILOR_SESSION", "t20261224-123")
    assert rt_mod.cmd_session_done(tmp_path)["session_done"] is True
    assert (tmp_path / "tailor_sessions" / "session-t20261224-123.done").is_file()


def test_row_status_reports_one_row_without_posting_text(tmp_path):
    from scripts import rating_tools as rt_mod

    key = "landed:abc-1"
    (tmp_path / "to_tailor.jsonl").write_text(json.dumps(
        {"job_key": key, "company": "Acme", "tailor_decision": "swap", "posting_excerpt": "SECRET POSTING"}) + "\n",
        encoding="utf-8")
    (tmp_path / "diffs").mkdir()
    (tmp_path / "diffs" / f"{rt_mod.safe_key(key)}.txt").write_text("d", encoding="utf-8")
    out = rt_mod.cmd_row_status(tmp_path, key)
    assert out["to_tailor"] == {"company": "Acme", "tailor_decision": "swap"}
    assert "SECRET POSTING" not in json.dumps(out)
    assert out["files"]["diff"] is True and out["ready"] is None
    assert "not in ready.jsonl yet" in out["summary"]
    assert rt_mod.cmd_row_status(tmp_path, "other:1")["summary"] == "not in this run's work files"
