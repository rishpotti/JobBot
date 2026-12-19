import copy
import re
from pathlib import Path

import pytest
from _pdfmake import make_pdf
from _resume_data import MASTER, PROFILE, VARIANTS
from pypdf import PdfReader

from scripts import render_resume as rr

MAX_ITEMS = 5


def fake_compile(max_items=MAX_ITEMS):
    """Stand-in for the LaTeX engine: turns the .tex into plain text lines; > max_items bullets spills to page 2."""

    def compile_(tex_path: Path, engine: str) -> Path:
        tex = tex_path.read_text(encoding="utf-8")
        body = tex.split(r"\begin{document}")[1]
        items = body.count(r"\resumeItem{")
        text = re.sub(r"\\(?:textbf|LARGE|textbackslash)\b", "", body)
        text = re.sub(r"\\(?:begin|end)\{[a-z*]+\}|\\section\*|\\hfill|\\\\(?:\[\d+pt\])?|\\resumeItem(?![A-Za-z])"
                      , "", text)
        text = text.replace("\\&", "&").replace("\\_", "_").replace("$|$", "|").replace("{", "").replace("}", "")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        pages = [lines] if items <= max_items else [lines[: len(lines) // 2], lines[len(lines) // 2 :]]
        pdf = tex_path.with_suffix(".pdf")
        pdf.write_bytes(make_pdf(pages))
        return pdf

    return compile_


def run(tmp_path, plan, compiler=None, engine="fake", **kw):
    plan = {"job_key": "acme/123", "company": "Acme & Co.", "variant": "ml", **plan}
    return rr.render(plan, PROFILE, copy.deepcopy(MASTER), VARIANTS, out_dir=tmp_path / "resumes",
                     work_dir=tmp_path / "work", engine=engine, compiler=compiler or fake_compile(), **kw)


def test_tex_escape():
    assert rr.tex_escape("R&D 50% #1 a_b $5 {x} ~ ^") == (
        r"R\&D 50\% \#1 a\_b \$5 \{x\} \textasciitilde{} \textasciicircum{}"
    )


def test_fabricated_reword_is_reverted(tmp_path):
    plan = {"rewords": [
        {"id": "acme-1", "text": "Built LLM evaluation pipelines in Python, cutting review time by 65%."},  # new number
        {"id": "acme-2", "text": "Served PyTorch models on Kubernetes with Docker and Terraform."},  # new tool
        {"id": "acme-3", "text": "Wrote SQL dashboards for the data team."},  # same text: fine
    ]}
    log: list[str] = []
    m = rr.Master(MASTER)
    res = rr.build_resume(m, VARIANTS, {"variant": "ml", **plan}, log)
    assert res["texts"]["acme-1"] == MASTER["roles"][0]["bullets"][0]["text"]
    assert res["texts"]["acme-2"] == MASTER["roles"][0]["bullets"][1]["text"]
    assert any("acme-1 reverted" in x and "65" in x for x in log)
    assert any("acme-2 reverted" in x and "erraform" in x for x in log)
    assert len(log) == 2


def test_faithful_reword_is_kept():
    m = rr.Master(MASTER)
    ok, why = rr.truth_check(m, "acme-1", "Developed large language model evaluation pipelines in Python, "
                             "reducing review time by 40%.")
    assert ok, why
    ok, why = rr.truth_check(m, "acme-2", "Deployed torch models to k8s using Docker.")
    assert ok, why
    ok, _ = rr.truth_check(m, "acme-3", "Wrote SQL dashboards and Tableau reports for the data team.")
    assert not ok
    ok, _ = rr.truth_check(m, "acme-3", "Wrote SQL dashboards for the data team, used by 12 people.")
    assert not ok


def test_swap_builds_and_logs(tmp_path):
    r = run(tmp_path, {"swaps": [{"remove": "acme-3", "add": "sup-1"}, {"remove": "nope", "add": "sup-1"}]})
    assert r["pages"] == 1 and r["shipped"] == "tailored"
    diff = (tmp_path / "work" / "diffs" / f"{rr.job_subdir('acme/123')}.txt").read_text()
    assert "-[acme-3]" in diff and "+[sup-1]" in diff
    assert any("not on the resume" in x for x in r["log"])


def test_one_page_enforced_by_cutting_lowest_relevance(tmp_path):
    # 4 bullets (3 exp + 1 proj) + swap adds a 5th... use a tighter limit so one cut is needed
    r = run(tmp_path, {"must_haves": ["LLMs", "PyTorch", "Python"]}, compiler=fake_compile(max_items=3))
    assert r["pages"] == 1
    assert any("one-page cut: dropped acme-3" in x for x in r["log"])  # SQL bullet has no overlap with the must-haves
    pdf = Path(r["pdf"])
    reader = PdfReader(str(pdf))
    assert len(reader.pages) == 1
    text = reader.pages[0].extract_text()
    assert "Alex Example" in text and "alex@example.com" in text and "555" in text


def test_output_name_and_contact_extractable(tmp_path):
    r = run(tmp_path, {})
    assert Path(r["pdf"]).name == "Alex_Example_Resume_AcmeCo.pdf"
    assert "error" not in r
    text = rr.pdf_text(r["pdf"])
    assert rr.text_layer_problems(PROFILE, text) == []
    assert "Acme & Sons" in text  # LaTeX escape round-trips through the (mock) text layer


def test_text_layer_problem_detected(tmp_path):
    def bad_compile(tex_path, engine):
        pdf = tex_path.with_suffix(".pdf")
        pdf.write_bytes(make_pdf([["Experience", "something else"]]))
        return pdf

    r = run(tmp_path, {}, compiler=bad_compile)
    assert "text-layer check failed" in r["error"] and r["pdf"] is None


def test_ships_base_when_tailored_coverage_lower(tmp_path):
    # swapping out the only SQL bullet drops "SQL"-tagged content, but skills still list SQL; remove PyTorch bullet
    # and the skill line is on both. Use a must-have only carried by the swapped-out bullet text.
    r = run(tmp_path, {"swaps": [{"remove": "acme-1", "add": "sup-1"}], "must_haves": ["LLM evaluation"]})
    assert r["shipped"] == "base"
    assert any("shipping base variant" in x for x in r["log"])


def test_no_engine_writes_tex_and_skips_pdf(tmp_path):
    r = run(tmp_path, {}, engine=None)
    assert r["skipped_pdf"] and r["pdf"] is None and Path(r["tex"]).exists()
    tex = Path(r["tex"]).read_text()
    assert r"Acme \& Sons" in tex and "Alex Example" in tex


def test_dry_run_writes_nothing(tmp_path):
    r = run(tmp_path, {}, dry_run=True)
    assert r["lines"] and not (tmp_path / "work").exists()


def test_pdf_filename_uses_profile_name():
    assert rr.pdf_filename({"name": "Jo Q. Public"}, "Foo Bar-Baz!") == "Jo_Q_Public_Resume_FooBar-Baz.pdf"


@pytest.mark.skipif(rr.find_engine() is None, reason="no LaTeX engine installed")
def test_real_engine_one_page(tmp_path):
    r = run(tmp_path, {}, compiler=rr.compile_pdf, engine=rr.find_engine())
    assert r["pages"] == 1 and "error" not in r


# ── skill operations ─────────────────────────────────────────────────────────

MASTER_SK = copy.deepcopy(MASTER)
MASTER_SK["skills"] += [
    {"id": "sk-go", "name": "Go", "aliases": [], "category": "Languages"},
    {"id": "sup-sk-cpp", "name": "C++", "aliases": [], "category": "Languages"},
    {"id": "sk-nocat", "name": "Misc", "aliases": [], "category": ""},
]


def skill_names(res, master):
    return [master.skills[s]["name"] for s in res["skills"]]


def test_skill_add_drop_and_order_within_category():
    m = rr.Master(MASTER_SK)
    log: list[str] = []
    plan = {"variant": "ml", "skills_add": ["sup-sk-cpp", "sk-go"], "skills_drop": ["sk-sql"],
            "skills_order": ["sup-sk-cpp"]}
    res = rr.build_resume(m, VARIANTS, plan, log)
    assert skill_names(res, m) == ["C++", "Python", "PyTorch", "Kubernetes", "Docker", "Go"]
    assert res["skills_added"] == ["sup-sk-cpp", "sk-go"]
    lines = rr.skill_lines(m, res["skills"])
    assert lines[0] == {"category": "Languages", "names": "C++, Python, Go"}  # keyword skill first in its category
    assert {x["category"] for x in lines} == {"Languages", "ML", "Tools"}
    assert any("skill added: sup-sk-cpp" in x for x in log) and any("skill dropped: sk-sql" in x for x in log)
    assert rr.supplement_used(m, res)["skills"] == ["sup-sk-cpp"]


@pytest.mark.parametrize("plan", [
    {"skills_add": ["sk-nope"]}, {"skills_drop": ["sk-nope"]}, {"skills_add": ["Go"]},   # unknown id / name
    {"skills_add": ["sk-nocat"]},                                                       # no category: no line to join
    {"skills_drop": ["sk-torch"]},                                                      # would empty the ML category
    {"skills_add": "sk-go"},
])
def test_invalid_skill_ops_are_validation_errors(plan):
    with pytest.raises(ValueError):
        rr.build_resume(rr.Master(MASTER_SK), VARIANTS, {"variant": "ml", **plan}, [])


def test_skill_add_already_present_is_noop():
    m = rr.Master(MASTER_SK)
    res = rr.build_resume(m, VARIANTS, {"variant": "ml", "skills_add": ["sk-py"]}, [])
    assert res["skills_added"] == [] and skill_names(res, m).count("Python") == 1


def test_render_reports_supplement_skills_and_bullets(tmp_path):
    plan = {"job_key": "acme/123", "company": "Acme", "variant": "ml", "skills_add": ["sup-sk-cpp"],
            "swaps": [{"remove": "acme-3", "add": "sup-1"}]}
    r = rr.render(plan, PROFILE, copy.deepcopy(MASTER_SK), VARIANTS, out_dir=tmp_path / "r", work_dir=tmp_path / "w",
                  engine="fake", compiler=fake_compile())
    assert r["supplement_used"] == {"bullets": ["sup-1"], "skills": ["sup-sk-cpp"]}
    assert "C++" in rr.pdf_text(r["pdf"])


def test_page_overflow_reverts_added_skills_before_cutting_bullets(tmp_path):
    def compile_(tex_path, engine):  # a page only fits while C++ is absent from the skills line
        tex = tex_path.read_text(encoding="utf-8")
        pages = [["Alex Example", "alex@example.com", "(555) 010-0100"]]
        if "C++" in tex:
            pages.append(["overflow"])
        pdf = tex_path.with_suffix(".pdf")
        pdf.write_bytes(make_pdf(pages))
        return pdf

    plan = {"job_key": "k", "company": "Acme", "variant": "ml", "skills_add": ["sup-sk-cpp"]}
    r = rr.render(plan, PROFILE, copy.deepcopy(MASTER_SK), VARIANTS, out_dir=tmp_path / "r", work_dir=tmp_path / "w",
                  engine="fake", compiler=compile_)
    assert r["pages"] == 1 and any("skill additions reverted" in x for x in r["log"])
    assert not any("one-page cut" in x for x in r["log"]) and r["supplement_used"]["skills"] == []


def test_base_variant_shipped_drops_skill_ops(tmp_path):
    plan = {"job_key": "k", "company": "Acme", "variant": "ml", "skills_add": ["sk-go"],
            "swaps": [{"remove": "acme-1", "add": "sup-1"}], "must_haves": ["LLM evaluation"]}
    r = rr.render(plan, PROFILE, copy.deepcopy(MASTER_SK), VARIANTS, out_dir=tmp_path / "r", work_dir=tmp_path / "w",
                  engine="fake", compiler=fake_compile())
    assert r["shipped"] == "base" and "Go" not in rr.pdf_text(r["pdf"])


def test_cli_unknown_skill_id_exits_nonzero(tmp_path, monkeypatch, capsys):
    plan = tmp_path / "plan.json"
    plan.write_text('{"job_key": "k", "company": "A", "variant": "ml", "skills_add": ["sk-not-a-skill"]}')
    monkeypatch.setattr(rr, "_load_candidate", lambda: (PROFILE, MASTER_SK, VARIANTS, {}))
    assert rr.main([str(plan), "--out-dir", str(tmp_path / "r"), "--work-dir", str(tmp_path / "w")]) == 1
    assert "sk-not-a-skill" in capsys.readouterr().err


def test_find_engine_falls_back_to_jobbot_bin(tmp_path, monkeypatch):
    monkeypatch.setattr(rr.shutil, "which", lambda name: None)
    monkeypatch.setattr(rr, "_jobbot_bin", lambda: tmp_path)
    assert rr.find_engine() is None
    exe = tmp_path / "tectonic.exe"
    exe.write_text("", encoding="utf-8")
    assert rr.find_engine() == str(exe)
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(rr.subprocess, "run", fake_run)
    (tmp_path / "x.pdf").write_text("", encoding="utf-8")
    rr.compile_pdf(tmp_path / "x.tex", str(exe))
    assert seen["cmd"][0] == str(exe) and "--outdir" in seen["cmd"]


def test_adds_append_bullets_without_removing():
    log: list[str] = []
    res = rr.build_resume(rr.Master(MASTER), VARIANTS, {"variant": "ml", "adds": ["sup-1", "sup-1", "nope"]}, log)
    on_page = [b for kind in ("experience", "projects") for ids in res[kind].values() for b in ids]
    assert on_page.count("sup-1") == 1 and "acme-3" in on_page
    assert "add: sup-1" in log and any("add nope not in master" in x for x in log)


def test_drop_summary_leaves_the_section_out(tmp_path):
    variants = copy.deepcopy(VARIANTS)
    variants.get("variants", variants)["ml"]["summary"] = "Summary text here."
    for drop, present in ((False, True), (True, False)):
        plan = {"job_key": "acme/1", "company": "Acme", "variant": "ml", "drop_summary": drop}
        rr.render(plan, PROFILE, copy.deepcopy(MASTER), variants, out_dir=tmp_path / "r", work_dir=tmp_path / "w",
                  engine=None, compiler=fake_compile())
        tex = next((tmp_path / "w" / "tex").glob("*.tex")).read_text(encoding="utf-8")
        assert ("Summary text here." in tex) is present


def test_removes_drop_bullets_and_empty_entries():
    log: list[str] = []
    m = rr.Master(MASTER)
    base = rr.build_resume(m, VARIANTS, {"variant": "ml"}, [])
    eid, ids = next(iter(base["experience"].items()))
    res = rr.build_resume(m, VARIANTS, {"variant": "ml", "removes": [*ids, "nope"]}, log)
    assert eid not in res["experience"]
    assert any("remove nope is not on the resume" in x for x in log)
