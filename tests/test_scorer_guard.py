from scripts import scorer_guard as g


def test_scorer_writes_only_its_score_file(tmp_path):
    def w(path):
        return g.decide({"tool_name": "Write", "tool_input": {"file_path": str(path)}}, tmp_path)[0]

    assert w(tmp_path / "work" / "scores" / "pass1_03.json")
    assert w("work/scores/pass2_01.json")
    assert not w(tmp_path / "work" / "scores" / "ratings.json")
    assert not w(tmp_path / "work" / "candidate_brief.md")
    assert not w(tmp_path / "work" / "scores" / ".." / "pass1_01.json")
    assert g.decide({"tool_name": "Read", "tool_input": {"file_path": "x"}}, tmp_path)[0]
    assert not g.decide({"tool_name": "Bash", "tool_input": {"command": "ls"}}, tmp_path)[0]
