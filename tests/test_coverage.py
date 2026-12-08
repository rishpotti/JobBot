import json
from pathlib import Path

from scripts import coverage as cov

FIX = Path(__file__).parent / "fixtures"
TEXT = cov.pdf_text(FIX / "resume_onepage.pdf")


def test_pdf_text_layer_and_synonyms():
    assert "Alex Example" in TEXT
    g = cov.load_synonyms()
    assert cov.term_in_text("large language models", TEXT, g)  # LLM on page
    assert cov.term_in_text("k8s", TEXT, g)  # Kubernetes on page
    assert cov.term_in_text("torch", TEXT, g)
    assert not cov.term_in_text("Scala", TEXT, g)
    assert not cov.term_in_text("go", "I like gopher things", g)  # word boundaries


def test_match_splits_matched_and_left():
    m = cov.match_requirements(["Python", "Scala"], ["Docker", "Rust"], TEXT)
    assert m["must_matched"] == ["Python"] and m["must_left"] == ["Scala"]
    assert m["nice_matched"] == ["Docker"] and m["nice_left"] == ["Rust"]


def test_as_is_when_all_requirements_on_base_variant():
    job = {"job_key": "j1", "must_haves": ["LLMs", "PyTorch", "Python", "Kubernetes"], "nice_to_haves": ["Docker"],
           "priority": 0.9}
    d = cov.decide(job, TEXT, {}, {"reword_enabled": True})
    assert d["tailor_decision"] == "as_is"
    assert d["coverage"] == "must 4/4, nice 1/1"


def test_swap_for_supported_leftover_capped_at_three():
    job = {"must_haves": ["Python", "Spark", "Kafka", "Airflow", "Scala"], "nice_to_haves": []}
    j = {"Spark": "supported:sup-1", "Kafka": "supported:sup-2", "Airflow": "supported:sup-3",
         "Scala": "supported:sup-4"}
    d = cov.decide(job, TEXT, j)
    assert d["tailor_decision"] == "swap"
    assert d["swap_ids"] == ["sup-1", "sup-2", "sup-3"] and d["unused_swap_ids"] == ["sup-4"]
    assert d["coverage"] == "must 1/5, nice 0/0"


def test_supported_id_already_on_page_counts_as_covered():
    job = {"must_haves": ["Spark"], "nice_to_haves": []}
    d = cov.decide(job, TEXT, {"Spark": "supported:acme-1"}, on_page_ids={"acme-1"})
    assert d["tailor_decision"] == "as_is"


def test_gap_on_unsupported_must_and_missing_listed():
    job = {"must_haves": ["Python", "Scala"], "nice_to_haves": []}
    d = cov.decide(job, TEXT, {"Scala": "unsupported"})
    assert d["tailor_decision"] == "gap" and d["missing_reqs"] == ["Scala"]
    d2 = cov.decide(job, TEXT, {})  # unjudged leftovers are treated as unsupported
    assert d2["tailor_decision"] == "gap"


def test_reword_needs_flag_and_priority():
    job = {"must_haves": ["Python", "Scala"], "nice_to_haves": [], "priority": 0.8}
    j = {"Scala": "implied"}
    assert cov.decide(job, TEXT, j, {"reword_enabled": False})["tailor_decision"] == "as_is"
    assert cov.decide(job, TEXT, j, {"reword_enabled": True})["tailor_decision"] == "reword"
    low = {**job, "priority": 0.5}
    assert cov.decide(low, TEXT, j, {"reword_enabled": True})["tailor_decision"] == "as_is"


def test_low_nice_coverage_uses_supported_nice_swap():
    job = {"must_haves": ["Python"], "nice_to_haves": ["Spark", "Rust"]}
    d = cov.decide(job, TEXT, {"Spark": "supported:sup-1"}, {"coverage_nice_threshold": 0.7})
    assert d["tailor_decision"] == "swap" and d["swap_ids"] == ["sup-1"]


def test_cli_match_and_decide(tmp_path, capsys):
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"job_key": "k", "must_haves": ["Python", "Scala"], "nice_to_haves": ["Rust"]}))
    out = tmp_path / "left.jsonl"
    pdf = str(FIX / "resume_onepage.pdf")
    assert cov.main(["match", "--job", str(job), "--pdf", pdf, "--out", str(out)]) == 0
    rows = [json.loads(x) for x in out.read_text().splitlines()]
    assert [(r["kind"], r["requirement"]) for r in rows] == [("must", "Scala"), ("nice", "Rust")]
    capsys.readouterr()
    jf = tmp_path / "j.json"
    jf.write_text(json.dumps({"Scala": "unsupported", "Rust": "unsupported"}))
    tj = tmp_path / "t.json"
    tj.write_text("{}")
    assert cov.main(["decide", "--job", str(job), "--pdf", pdf, "--judgments", str(jf), "--targets-json", str(tj)]) == 0
    assert json.loads(capsys.readouterr().out)["tailor_decision"] == "gap"
