"""ATS keyword report, tag-backed rewords, role merging, header/skills/extras layout, schema additions."""
import copy
import json
import shutil
from pathlib import Path

import pytest
import yaml
from _resume_data import MASTER, PROFILE, VARIANTS

from jobbot import candidate
from jobbot.candidate import CandidateError
from scripts import coverage as cov
from scripts import render_resume as rr

EXAMPLE = Path(__file__).resolve().parent.parent / "candidate.example"


@pytest.fixture
def cdir(monkeypatch, tmp_path):
    d = tmp_path / "cand"
    shutil.copytree(EXAMPLE, d)
    monkeypatch.setenv(candidate.ENV_VAR, str(d))
    return d


def _edit(path, fn):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    fn(data)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


# --- schema ---------------------------------------------------------------------------------------------

def test_example_schema_loads(monkeypatch):
    monkeypatch.setenv(candidate.ENV_VAR, str(EXAMPLE))
    p = candidate.load_profile()
    assert p["resume_header"]["links"][0]["label"] == "LinkedIn" and p["education"][0]["degree_line"]
    m = candidate.load_master()
    assert m["extras"][0]["label"] == "Certifications"
    assert {s["category"] for s in m["skills"]} <= set(candidate.SKILL_CATEGORIES)
    assert m["index"]["rag"]["stack"] and m["index"]["acme"]["dates"]


def test_bad_category_and_header_rejected(cdir):
    _edit(cdir / "resume_master.yaml", lambda d: d["skills"][0].update(category="Misc"))
    with pytest.raises(CandidateError, match="category"):
        candidate.load_master()
    _edit(cdir / "profile.yaml", lambda d: d["resume_header"]["links"].append({"label": "x"}))
    with pytest.raises(CandidateError, match="url"):
        candidate.load_profile()


def test_custom_skill_categories_load_and_render_in_order(cdir):
    def custom(d):
        d["skill_categories"] = ["Clinical", "Equipment"]
        for i, sk in enumerate(d["skills"]):
            sk["category"] = "Equipment" if i % 2 else "Clinical"

    _edit(cdir / "resume_master.yaml", custom)
    _edit(cdir / "supplement.yaml", lambda d: [sk.update(category="Clinical") for sk in d["skills"]])
    m = candidate.load_master()
    assert m["skill_categories"] == ["Clinical", "Equipment"]
    master = rr.Master(m)
    ids = [s["id"] for s in m["skills"]]
    lines = rr.skill_lines(master, list(reversed(ids)))
    assert [ln["category"] for ln in lines] == ["Clinical", "Equipment"]


def test_default_skill_categories_and_bad_lists(cdir):
    assert candidate.load_master()["skill_categories"] == list(candidate.SKILL_CATEGORIES)
    for bad in ([], "Clinical", ["Clinical", ""], ["A", "A"]):
        _edit(cdir / "resume_master.yaml", lambda d, bad=bad: d.update(skill_categories=bad))
        with pytest.raises(CandidateError, match="skill_categories"):
            candidate.load_master()


def test_old_shape_still_loads(cdir):
    def strip(d):
        for k in ("address", "resume_header", "notice_period", "how_heard", "over_18", "background_check"):
            d.pop(k, None)
        d["education"][0] = {"school": "X University", "degree": "BS"}

    _edit(cdir / "profile.yaml", strip)
    assert candidate.load_profile()["name"] == "Alex Example"


# --- layout ---------------------------------------------------------------------------------------------

def _tex(profile, master, plan=None):
    m = rr.Master(master)
    res = rr.build_resume(m, VARIANTS, {"variant": "ml", **(plan or {})}, [])
    return rr.render_tex(rr.build_context(profile, m, res, VARIANTS["variants"]["ml"]))


def test_header_education_skills_extras_layout():
    profile = {**copy.deepcopy(PROFILE), "resume_header": {
        "phone": "+1 555 010 0100", "email": "a_b@example.com",
        "links": [{"label": "GitHub", "url": "https://github.com/x#1"}], "extra": "U.S. Citizen"}}
    profile["education"][0].update(location="Town, ST", dates="Aug. 2021 -- May 2025", gpa_display="GPA: 9/10",
                                   degree_line="B.S. Computer Science")
    master = copy.deepcopy(MASTER)
    master["extras"] = [{"label": "Certifications", "text": "A (2023) | B (2024)"}]
    master["skills"][2]["category"] = "Machine Learning"
    master["skills"][0]["category"] = "Languages"
    master["skills"][1]["category"] = "Languages"
    master["skills"][3]["category"] = "Cloud & Tools"
    master["skills"][4]["category"] = "Cloud & Tools"
    tex = _tex(profile, master)
    assert r"\href{mailto:a_b@example.com}{\underline{a\_b@example.com}} $|$" in tex
    assert r"\href{https://github.com/x\#1}{\underline{GitHub}} $|$" in tex
    assert tex.index("Summary") < tex.index("Education") < tex.index("Technical Skills") < tex.index("Experience")
    assert tex.index("Experience") < tex.index("Projects") < tex.index(r"Certifications \& Extracurriculars")
    assert r"{B.S. Computer Science $|$ GPA: 9/10}{Aug. 2021 -- May 2025}" in tex
    assert tex.index(r"\textbf{Languages}") < tex.index(r"\textbf{Machine Learning}") < tex.index(r"Cloud \& Tools")
    assert r"\textbf{Languages}{: Python, SQL}" in tex
    assert r"{: A (2023) $|$ B (2024)}" in tex
    assert "Alex Example" in tex and "mailto" in tex


def test_dates_stack_used_when_present():
    master = copy.deepcopy(MASTER)
    master["roles"][0]["dates"] = "Jun. 2026 -- Dec. 2026"
    master["roles"][0]["location"] = "Remote"
    master["projects"][0]["stack"] = "Python, LangChain"
    master["projects"][0]["dates"] = "2026 -- Present"
    tex = _tex(PROFILE, master)
    assert "{ML Intern}{Jun. 2026 -- Dec. 2026}" in tex and "{Acme \\& Sons}{Remote}" in tex
    assert r"\textbf{RAG Bot} $|$ \emph{Python, LangChain}}{2026 -- Present}" in tex


def test_supplement_role_merges_into_one_block_and_swap_keeps_position():
    master = copy.deepcopy(MASTER)
    master["roles"].append({"id": "sup-acme", "company": "Acme & Sons", "title": "ML Intern",
                            "start": "2024-06", "end": "2024-09",
                            "bullets": [{"id": "sup-acme-1", "text": "Wrote Python tooling.", "tags": ["python"],
                                         "metrics": []}]})
    m = rr.Master(master)
    res = rr.build_resume(m, VARIANTS, {"variant": "ml", "swaps": [{"remove": "acme-2", "add": "sup-acme-1"}]}, [])
    assert res["experience"]["acme"] == ["acme-1", "sup-acme-1", "acme-3"]
    tex = rr.render_tex(rr.build_context(PROFILE, m, res, VARIANTS["variants"]["ml"]))
    assert tex.count(r"Acme \& Sons") == 1 and "Wrote Python tooling." in tex


# --- truth check ----------------------------------------------------------------------------------------

def test_reword_new_word_must_be_in_bullet_tags():
    master = copy.deepcopy(MASTER)
    master["skills"].append({"id": "sk-redis", "name": "Redis", "aliases": ["valkey"], "category": ""})
    text = "Served PyTorch models on Kubernetes with Docker and Redis."
    ok, why = rr.truth_check(rr.Master(master), "acme-2", text)
    assert not ok and "tags" in why
    master["roles"][0]["bullets"][1]["tags"].append("valkey")  # alias of the Redis skill
    assert rr.truth_check(rr.Master(master), "acme-2", text)[0]
    ok, _ = rr.truth_check(rr.Master(master), "acme-2", text.replace("Redis", "Redis for 3 teams"))
    assert not ok  # numbers must still come from the source bullet


# --- keywords + decide ----------------------------------------------------------------------------------

def _vocab():
    return cov.candidate_vocab(copy.deepcopy(MASTER))


def test_keywords_report_have_gap_and_counts():
    job = {"job_key": "k", "must_haves": ["Python", "Terraform", "k8s"], "nice_to_haves": ["SQL"]}
    text = "Python and more Python. Kubernetes on Docker."
    rep = cov.keywords_report(job, text, _vocab(), "We use Docker, Docker and Docker daily.")
    by = {r["term"]: r for r in rep["terms"]}
    assert by["Python"]["status"] == "have" and by["Python"]["resume_count"] == 2 and not by["Python"]["needs_more"]
    assert by["Terraform"]["status"] == "gap"
    assert by["k8s"]["resume_count"] == 1 and by["k8s"]["needs_more"]
    assert by["SQL"]["resume_count"] == 0 and by["SQL"]["skills"] == ["sk-sql"]
    assert by["docker"]["kind"] == "jd" and by["docker"]["jd_count"] == 3
    assert rep["gaps"] == ["Terraform"] and "k8s" in rep["needs_more"]


def test_decide_as_is_becomes_reword_when_have_term_is_thin():
    job = {"job_key": "k", "must_haves": ["Python"], "nice_to_haves": [], "priority": 0.9}
    cfg = {"reword_enabled": True, "reword_min_priority": 0.5}
    thin = cov.decide(job, "Python once", {}, cfg, vocab=_vocab())
    assert thin["tailor_decision"] == "reword" and thin["reword_requirements"] == ["Python"]
    assert cov.decide(job, "Python then Python", {}, cfg, vocab=_vocab())["tailor_decision"] == "as_is"
    off = cov.decide(job, "Python once", {}, {**cfg, "reword_enabled": False}, vocab=_vocab())
    assert off["tailor_decision"] == "as_is"
    gap_job = {**job, "must_haves": ["Terraform"]}
    assert cov.decide(gap_job, "Terraform", {}, cfg, vocab=_vocab())["tailor_decision"] == "as_is"  # gap term: no


def test_keywords_cli_with_plan(cdir, tmp_path, capsys):
    job = {"job_key": "j1", "variant": "ml", "must_haves": ["Python", "Rust"], "nice_to_haves": ["RAG"],
           "description": "Python Python RAG RAG."}
    jp = tmp_path / "job.json"
    jp.write_text(json.dumps(job), encoding="utf-8")
    assert cov.main(["keywords", "--job", str(jp)]) == 0
    rep = json.loads(capsys.readouterr().out)
    by = {r["term"]: r for r in rep["terms"]}
    assert by["Python"]["resume_count"] >= 2 and by["Rust"]["status"] == "gap" and by["RAG"]["status"] == "have"


def test_plain_header_links_and_experience_heading_options():
    profile = {**copy.deepcopy(PROFILE), "resume_header": {
        "email": "a@example.com", "underline_links": False,
        "links": [{"label": "linkedin.com/in/x", "url": "https://www.linkedin.com/in/x"}]}}
    master = {**copy.deepcopy(MASTER), "experience_heading": "Work Experience"}
    tex = _tex(profile, master)
    assert r"\href{https://www.linkedin.com/in/x}{linkedin.com/in/x}" in tex
    assert r"\href{mailto:a@example.com}{a@example.com}" in tex and r"\underline" not in tex
    assert r"\section{Work Experience}" in tex
    assert r"\section{Experience}" in _tex(copy.deepcopy(PROFILE), copy.deepcopy(MASTER))  # default
