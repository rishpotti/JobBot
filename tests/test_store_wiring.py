"""The callers (jobqueue, apply_tools, dashboard) go through jobbot.store: main paths on the memory backend."""

from __future__ import annotations

import json
import re

import pytest
from test_dashboard import FakeSheet, FakeWS, job

from jobbot import jobqueue as q
from jobbot.sinks import sheet as sink
from jobbot.store import Question, get_stores, reset_memory
from scripts import apply_tools
from scripts import dashboard as dash
from scripts.rating_tools import safe_key


@pytest.fixture
def mem(monkeypatch):
    """The stores on the memory backend."""
    monkeypatch.setenv("JOBBOT_STORE", "memory")
    reset_memory()
    yield get_stores()
    reset_memory()


class WritableWS(FakeWS):
    def batch_update(self, updates, value_input_option=None):
        for u in updates:
            m = re.fullmatch(r"([A-Z]+)(\d+)", u["range"])
            col = 0
            for ch in m.group(1):
                col = col * 26 + ord(ch) - 64
            self.rows[int(m.group(2)) - 1][col - 1] = u["values"][0][0]


class WritableSheet(FakeSheet):
    def __init__(self):
        self.tabs = [WritableWS(t, list(cols)) for t, cols in sink.TABS.items()]


def sheet_with_needs_human():
    sh = WritableSheet()
    sh.add("Jobs", **job("needs_human", status="needs_human"))
    return sh


def test_question_flow_add_answer_bank_requeue(mem, tmp_path):
    sh = sheet_with_needs_human()
    assert q.add_question(sh, "needs_human", "Willing to relocate?", "select", "Yes | No", False) is True
    assert q.add_question(sh, "needs_human", "Willing to relocate? ", "select", "", False) is False  # duplicate
    with pytest.raises(LookupError):
        q.add_question(sh, "no-such-job", "x?", "text", "", False)
    (only,) = mem.questions.all()
    assert only.company == "Coneeds_human" and only.asked_at
    apply_dir = tmp_path / "work" / "apply" / safe_key("needs_human")
    apply_dir.mkdir(parents=True)
    (apply_dir / "result.json").write_text(json.dumps({"status": "needs_human", "questions_added": 1}),
                                           encoding="utf-8")
    assert [r["question"] for r in dash.collect(sh, stores=mem)["questions"]] == ["Willing to relocate?"]
    q.answer_question(sh, "needs_human", "Willing to relocate?", "Yes", False)
    assert q.bank_sync(sh, tmp_path / "answer_bank.md", False) == ["Willing to relocate?"]
    assert "Answer: Yes" in (tmp_path / "answer_bank.md").read_text(encoding="utf-8")
    (done,) = mem.questions.all()
    assert done.answer == "Yes" and done.copied_to_bank
    assert q.requeue_answered(sh, False, tmp_path / "work" / "apply") == ["needs_human"]
    assert dash.collect(sh, stores=mem)["questions"] == []
    ws = sh.tabs[0]
    assert ws.rows[1][ws.rows[0].index("status")] == "ready"


def test_log_run_appends_to_the_runs_store(mem):
    row = q.log_run(None, "rating", "ok", "rated 5", rows=5, duration_s=7)
    assert row["mode"] == "rating" and row["sources"] == "status=ok" and row["filters"] == "rated 5"
    assert set(row) == {"run_at", "mode", "slot", "sources", "filters", "rows_written", "errors", "duration_s"}
    q.log_run(None, "rating", "error", "boom")
    q.log_run(None, "dry", "ok", "n/a", dry_run=True)
    runs = mem.runs.recent()
    assert [(r.mode, r.status) for r in sorted(runs, key=lambda r: r.status)] == [("rating", "error"), ("rating", "ok")]


def test_accounts_via_cli(mem, tmp_path):
    work = tmp_path / "work"
    assert apply_tools.cmd_account(work, "acme", True, False) == (True, "recorded account site acme")
    assert apply_tools.cmd_account(work, "other", False, False) == (False, "none")
    assert apply_tools.cmd_account(work, "other", True, False) == (True, "recorded account site other")
    assert apply_tools.cmd_account(work, "other", True, False)[1] == "exists (already recorded)"
    assert mem.accounts.sites() == {"acme", "other"}
    assert apply_tools.accounts(work) == {"acme", "other"} and apply_tools.account_exists(work, "ACME")
    assert not (work / "apply" / "accounts.jsonl").exists()  # a file only on the sheet backend


def test_questions_off_the_sheet_are_not_read_from_it(mem):
    sh = sheet_with_needs_human()
    q.add_question(sh, "needs_human", "Relocate?", "text", "", False)
    d = dash.collect(sh, stores=mem)
    assert [r["question"] for r in d["questions"]] == ["Relocate?"]  # from the given store, not the Sheet tab
    sh.add("Questions", job_key="needs_human", question="Sheet only?", answer="")
    assert [r["question"] for r in dash.collect(sh, stores=mem)["questions"]] == ["Relocate?"]


def test_add_question_duplicate_before_job_check(mem):
    sh = None
    mem.questions.add(Question(job_key="gone", question="Why?"))
    assert q.add_question(sh, "gone", "Why? ", "text", "", False) is False
