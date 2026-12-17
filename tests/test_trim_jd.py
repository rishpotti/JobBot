from jobbot import jobqueue as q

AWS = """About the job
We build things.

**Diverse Experiences**
------
AWS values diverse experiences. Even if you do not meet all of the qualifications, apply.

**BASIC QUALIFICATIONS**
------
- 3+ years of non-internship professional software development experience
- Bachelor's degree

**PREFERRED QUALIFICATIONS**
------
- 5+ years of experience with Rust

**Key job responsibilities**
------
- Build services.
"""


def test_bold_headings_with_underline_kept():
    out = q.trim_jd(AWS)
    assert "3+ years of non-internship" in out
    assert "5+ years of experience with Rust" in out
    assert "------" not in out


def test_diverse_experiences_excluded():
    out = q.trim_jd(AWS)
    assert "Diverse Experiences" not in out and "Even if you do not meet" not in out


def test_hash_headings():
    jd = "# Intro\nHello.\n## Minimum Qualifications:\n- 4 years of Python experience\n## Benefits\nLunch.\n"
    out = q.trim_jd(jd)
    assert "4 years of Python" in out and "Lunch" not in out


def test_bullets_are_not_headings():
    assert not q._is_heading("* Experience with Python")
    assert not q._is_heading("- Qualifications")
    assert q._is_heading("**Qualifications**")
    assert q._is_heading("__Requirements:__")
    assert not q._is_heading("-----")


def test_requirements_before_responsibilities_under_cap():
    jd = "Responsibilities:\n" + "\n".join(f"Do thing number {i} well." for i in range(300)) + \
        "\nQualifications:\n3+ years of experience in Go\n"
    out = q.trim_jd(jd, 500)
    assert out.startswith("Qualifications:")
    assert "3+ years of experience in Go" in out
    assert len(out) <= 500


def test_extract_experience_reqs_phrasings():
    jd = ("Qualifications:\n"
          "- 3+ years of professional software development experience\n"
          "- Minimum of 4 years working with distributed systems\n"
          "- At least five years of industry experience\n"
          "- 3-5 years of experience in Java\n"
          "- 1+ years of experience with SQL\n"
          "We have served customers for 25 years.\n")
    got = q.extract_experience_reqs(jd, cap=2000)
    joined = "\n".join(got)
    for needle in ("3+ years", "4 years", "five years", "3-5 years", "1+ years"):
        assert needle in joined
    assert "25 years" not in joined


def test_extract_experience_reqs_preferred_and_cap():
    jd = ("Preferred Qualifications:\n- 6+ years of experience with Rust\n"
          "Basic Qualifications:\n- 2 years of experience\n")
    got = q.extract_experience_reqs(jd)
    assert got[0].startswith("(preferred)") and not got[1].startswith("(preferred)")
    many = "\n".join(f"- {i + 1} years of experience with tool number {i}" for i in range(50))
    assert sum(len(x) for x in q.extract_experience_reqs(many)) <= q.EXPERIENCE_REQS_CAP
    assert q.extract_experience_reqs("") == []
