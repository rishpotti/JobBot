from __future__ import annotations

import re

from jobbot.runlog import RunLog


def test_runs_row_keys_and_content(capsys):
    log = RunLog("boards", "2")
    log.source("linkedin", 120)
    log.source("indeed", 80)
    log.stage("raw", 500)
    log.stage("after_dedup", 420)
    log.drop("off_topic_title", 200)
    log.error("indeed 429")
    log.error("google timeout")
    row = log.runs_row(17)
    assert set(row) == {"run_at", "mode", "slot", "sources", "filters", "rows_written", "errors", "duration_s"}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", row["run_at"])
    assert row["mode"] == "boards" and row["slot"] == "2"
    assert row["sources"] == "linkedin=120 indeed=80"
    assert row["filters"] == "raw=500 after_dedup=420 off_topic_title=-200"
    assert row["rows_written"] == 17
    assert row["errors"] == "indeed 429; google timeout"
    assert isinstance(row["duration_s"], int)
    assert "indeed 429" in capsys.readouterr().out


def test_errors_truncated():
    log = RunLog("ats", "all")
    log.error("x" * 5000)
    assert len(log.runs_row(0)["errors"]) == 1000


def test_summary_multiline():
    log = RunLog("ats", "all")
    log.source("greenhouse", 3)
    log.stage("raw", 3)
    s = log.summary()
    assert "\n" in s and "greenhouse=3" in s and "raw=3" in s
