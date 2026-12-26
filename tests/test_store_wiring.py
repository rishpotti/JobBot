"""The callers (jobqueue, apply_tools, dashboard) go through jobbot.store: main paths on the memory backend."""

from __future__ import annotations

import json

import pytest
from test_dashboard import WD_URL, cell, job, post, served  # noqa: F401 - `served` is a fixture

from jobbot import jobqueue as q
from jobbot.store import Question, get_stores, reset_memory
from scripts import apply_tools
from scripts import dashboard as dash
from scripts.rating_tools import safe_key


@pytest.fixture
def mem(monkeypatch):
    """Set before `served` so the dashboard builds its stores on the memory backend."""
    monkeypatch.setenv("JOBBOT_STORE", "memory")
    reset_memory()
    yield get_stores()
    reset_memory()


def test_question_flow_add_answer_bank_requeue(mem, served, tmp_path):  # noqa: F811
    sh, call, _, server = served
    server.state._bank_path = tmp_path / "answer_bank.md"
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

    page = call("GET", "/?reload=1")[1].decode()
    assert '<form class="answer" data-key="needs_human"' in page  # open question comes from the store
    v0 = json.loads(call("GET", "/version")[1])["v"]
    code, body = post(call, {"action": "answer", "job_key": "needs_human", "question": "Willing to relocate?",
                             "answer": "Yes"})
    assert code == 200 and body["back_to_ready"] == ["needs_human"]
    assert json.loads(call("GET", "/version")[1])["v"] >= v0
    assert "Answer: Yes" in (tmp_path / "answer_bank.md").read_text(encoding="utf-8")
    (done,) = mem.questions.all()
    assert done.answer == "Yes" and done.copied_to_bank
    assert cell(sh, "needs_human", "status") == "ready"
    assert [e["action"] for e in mem.events.recent()] == ["answer"]  # not both on pg: the dashboard logs it itself
    assert mem.events.last_for("needs_human")["copied"] == 1
    assert q.requeue_answered(sh, False, tmp_path / "work" / "apply") == []  # nothing left to requeue
    assert post(call, {"action": "answer", "job_key": "needs_human", "question": "Willing to relocate?",
                       "answer": "No"})[0] == 409


def test_log_run_appends_to_the_runs_store(mem):
    row = q.log_run(None, "rating", "ok", "rated 5", rows=5, duration_s=7)
    assert row["mode"] == "rating" and row["sources"] == "status=ok" and row["filters"] == "rated 5"
    assert set(row) == {"run_at", "mode", "slot", "sources", "filters", "rows_written", "errors", "duration_s"}
    q.log_run(None, "rating", "error", "boom")
    q.log_run(None, "dry", "ok", "n/a", dry_run=True)
    runs = mem.runs.recent()
    assert [(r.mode, r.status) for r in sorted(runs, key=lambda r: r.status)] == [("rating", "error"), ("rating", "ok")]


def test_accounts_via_dashboard_and_cli(mem, served, tmp_path):  # noqa: F811
    sh, call, _, _ = served
    sh.add("Jobs", **job("wd1", ats="workday", url=WD_URL, company="Acme"))
    assert post(call, {"action": "account_created", "site": "acme"})[0] == 200
    work = tmp_path / "work"
    assert apply_tools.cmd_account(work, "other", False, False) == (False, "none")
    assert apply_tools.cmd_account(work, "other", True, False) == (True, "recorded account site other")
    assert apply_tools.cmd_account(work, "other", True, False)[1] == "exists (already recorded)"
    assert mem.accounts.sites() == {"acme", "other"}
    assert apply_tools.accounts(work) == {"acme", "other"} and apply_tools.account_exists(work, "ACME")
    assert not (work / "apply" / "accounts.jsonl").exists()  # a file only on the sheet backend


def test_dashboard_action_then_undo_use_the_event_store(mem, served, tmp_path):  # noqa: F811
    sh, call, _, _ = served
    assert post(call, {"action": "skip", "job_key": "ready"})[0] == 200
    last = mem.events.last_for("ready")
    assert last["action"] == "skip" and last["prior"]["status"] == "ready"
    assert post(call, {"action": "undo", "job_key": "ready"})[0] == 200
    assert cell(sh, "ready", "status") == "ready"
    assert [e["action"] for e in mem.events.recent()] == ["undo", "skip"]
    assert not (tmp_path / "log.jsonl").exists()


def test_pg_questions_signature_bumps_the_page_version(served, monkeypatch):  # noqa: F811
    _, call, _, server = served
    state = server.state
    monkeypatch.setenv("JOBBOT_STORE_QUESTIONS", "pg")
    sigs = iter(["1:0:0", "1:0:0", "2:0:0"])
    monkeypatch.setattr(state.stores.questions, "signature", lambda: next(sigs), raising=False)
    version = lambda: json.loads(call("GET", "/version")[1])["v"]  # noqa: E731
    state.check_questions(0)  # first look: remember it
    v0 = version()
    state.check_questions(0)
    assert version() == v0
    state.check_questions(0)  # another process added a question
    assert version() == v0 + 1
    state.check_questions(3600)  # rate limited: no store read
    assert version() == v0 + 1


def test_questions_off_the_sheet_are_not_read_from_it(mem, served):  # noqa: F811
    sh, call, _, server = served
    q.add_question(sh, "needs_human", "Relocate?", "text", "", False)
    server.state.cache.reload(full=True)
    assert "Questions" not in server.state.cache._vals
    d = dash.collect(sh, stores=mem)
    assert [r["question"] for r in d["questions"]] == ["Relocate?"]  # from the given store, not the Sheet tab
    sh.add("Questions", job_key="needs_human", question="Sheet only?", answer="")
    assert [r["question"] for r in dash.collect(sh, stores=mem)["questions"]] == ["Relocate?"]


def test_add_question_duplicate_before_job_check(mem):
    sh = None
    mem.questions.add(Question(job_key="gone", question="Why?"))
    assert q.add_question(sh, "gone", "Why? ", "text", "", False) is False
