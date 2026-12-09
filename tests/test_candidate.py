import shutil
from pathlib import Path

import pytest
import yaml

from jobbot import candidate
from jobbot.candidate import CandidateError

EXAMPLE = Path(__file__).resolve().parent.parent / "candidate.example"


@pytest.fixture
def cdir(monkeypatch, tmp_path):
    d = tmp_path / "cand"
    shutil.copytree(EXAMPLE, d)
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(d))
    return d


def _edit(path, fn):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    fn(data)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def test_candidate_dir_env_and_default(monkeypatch):
    monkeypatch.delenv("JOBBOT_CANDIDATE_DIR", raising=False)
    assert candidate.candidate_dir().name == "candidate"
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(EXAMPLE))
    assert candidate.candidate_dir() == EXAMPLE


def test_example_loads(monkeypatch):
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(EXAMPLE))
    p = candidate.load_profile()
    assert p["name"] == "Alex Example" and p["eeo"]["gender"] == "decline"
    m = candidate.load_master()
    assert "sup-ta-1" in m["index"] and m["index"]["acme-1"]["parent"] == "acme"
    assert m["index"]["sup-ta-1"]["source"] == "supplement"
    v = candidate.load_variants()
    assert set(v) == {"ml", "as", "swe", "ds"}
    t = candidate.load_targets()
    assert t["manual_top_n"] == 5 and t["weights"]["fit"] == 0.50 and t["min_fit_ready"] == 6
    for name in ("resume_guide.md", "answer_bank.md", "outreach_guide.md"):
        assert candidate.load_text(name).strip()


def test_missing_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("JOBBOT_CANDIDATE_DIR", str(tmp_path / "nope"))
    with pytest.raises(CandidateError, match="not found"):
        candidate.load_profile()
    with pytest.raises(CandidateError):
        candidate.load_text("answer_bank.md")


def test_targets_defaults_filled(cdir):
    (cdir / "targets.yaml").write_text("pay_floor_usd: 90000\nweights: {fit: 0.6}\n", encoding="utf-8")
    with pytest.raises(CandidateError, match="weights"):
        candidate.load_targets()
    (cdir / "targets.yaml").write_text("pay_floor_usd: 90000\n", encoding="utf-8")
    t = candidate.load_targets()
    assert t["pay_floor_usd"] == 90000 and t["tailor_top_n"] == 25 and t["regions"] == ["us"]
    (cdir / "targets.yaml").unlink()
    assert candidate.load_targets()["max_age_days"] == 21


def test_targets_validation(cdir):
    (cdir / "targets.yaml").write_text("regions: [mars]\n", encoding="utf-8")
    with pytest.raises(CandidateError, match="regions"):
        candidate.load_targets()
    (cdir / "targets.yaml").write_text("rate_max_per_day: lots\n", encoding="utf-8")
    with pytest.raises(CandidateError, match="rate_max_per_day"):
        candidate.load_targets()


def test_profile_missing_field(cdir):
    _edit(cdir / "profile.yaml", lambda d: d.pop("email"))
    with pytest.raises(CandidateError, match="email"):
        candidate.load_profile()


def test_profile_eeo_default(cdir):
    _edit(cdir / "profile.yaml", lambda d: d.pop("eeo"))
    assert candidate.load_profile()["eeo"]["race"] == "decline"


def test_duplicate_id(cdir):
    def dup(d):
        d["roles"][1]["bullets"][0]["id"] = "acme-1"

    _edit(cdir / "resume_master.yaml", dup)
    with pytest.raises(CandidateError, match="duplicate id 'acme-1'"):
        candidate.load_master()


def test_metric_must_be_substring(cdir):
    def bad(d):
        d["roles"][0]["bullets"][0]["metrics"] = ["99%"]

    _edit(cdir / "resume_master.yaml", bad)
    with pytest.raises(CandidateError, match="substring"):
        candidate.load_master()


def test_supplement_prefix(cdir):
    def bad(d):
        d["roles"][0]["bullets"][0]["id"] = "ta-1"

    _edit(cdir / "supplement.yaml", bad)
    with pytest.raises(CandidateError, match="sup-"):
        candidate.load_master()


def test_supplement_optional(cdir):
    (cdir / "supplement.yaml").unlink()
    assert "sup-ta-1" not in candidate.load_master()["index"]


def test_variant_unknown_and_wrong_kind(cdir):
    _edit(cdir / "variants.yaml", lambda d: d["variants"]["ml"]["sections"]["experience"].append("zzz-9"))
    with pytest.raises(CandidateError, match="unknown id 'zzz-9'"):
        candidate.load_variants()
    _edit(cdir / "variants.yaml", lambda d: d["variants"]["ml"]["sections"]["experience"].__setitem__(-1, "sk-python"))
    with pytest.raises(CandidateError, match="expected bullet"):
        candidate.load_variants()


def test_variant_missing(cdir):
    _edit(cdir / "variants.yaml", lambda d: d["variants"].pop("ds"))
    with pytest.raises(CandidateError, match="missing variant 'ds'"):
        candidate.load_variants()


def test_invalid_yaml(cdir):
    (cdir / "profile.yaml").write_text("a: [unclosed", encoding="utf-8")
    with pytest.raises(CandidateError, match="invalid YAML"):
        candidate.load_profile()


def test_min_fit_ready_validated(cdir):
    (cdir / "targets.yaml").write_text("min_fit_ready: 11\n", encoding="utf-8")
    with pytest.raises(CandidateError, match="min_fit_ready"):
        candidate.load_targets()
    (cdir / "targets.yaml").write_text("min_fit_ready: 4\n", encoding="utf-8")
    assert candidate.load_targets()["min_fit_ready"] == 4
