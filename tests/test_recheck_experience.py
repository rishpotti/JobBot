from scripts import recheck_experience as rc


def test_classify():
    assert rc.classify(["3+ years of experience"]) == ("disqualify", 3)
    assert rc.classify(["1-5 years of experience"]) == ("ok", 1)
    assert rc.classify(["2+ years of experience"]) == ("ok", 2)
    assert rc.classify(["(preferred) 7 years of experience"]) == ("ok", None)
    assert rc.classify(["4 years of experience or a master's degree"])[0] == "unclear"


def test_analyse_finds_dropped_requirement():
    jd = ("Responsibilities:\nBuild.\n\nBenefits\nLunch.\n\n**BASIC QUALIFICATIONS**\n------\n"
          "- 3+ years of professional software development experience\n")
    res = rc.analyse([{"job_key": "k", "status": "ready", "description": jd},
                      {"job_key": "a", "status": "applied", "description": jd}])
    assert len(res) == 1 and res[0]["verdict"] == "disqualify"
