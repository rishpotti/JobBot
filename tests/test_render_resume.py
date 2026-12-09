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
