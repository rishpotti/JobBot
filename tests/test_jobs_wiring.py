"""Every script path that touches the Jobs/Archive worksheets, run against Postgres behind a HybridSheet."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from test_jobs_parity import ParitySheet
from test_jobs_pg import env  # noqa: F401 - fixture
from test_sheet_cli import NOW, TARGETS, job

from jobbot import jobqueue as q
from jobbot.sinks import sheet as sink
from jobbot.store.jobs_pg import HybridSheet
from scripts import notify
from scripts import sheet as cli

pytestmark = pytest.mark.pg

H = sink.JOBS_COLUMNS


def a1(col: str, row: int) -> str:
    n = H.index(col) + 1
    letters = ""
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return f"{letters}{row}"


@pytest.fixture
def sh(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(q, "now", lambda: NOW)
    monkeypatch.setattr(q, "get_targets", lambda: TARGETS)
    hybrid = HybridSheet(ParitySheet)
    sink.append_jobs(hybrid, [job(k, status=st, fit_score=fs, priority_score=fs, fit_notes=f"n{k}", must_haves="py",
                                  tailor_decision="as_is")
                              for k, st, fs in (("a", "ready", 9), ("b", "ready", 8), ("c", "rated", 7),
                                                ("d", "new", ""), ("e", "new", ""))])
    return hybrid


def status(sh, key: str) -> str:
    ws = next(w for w in sh.worksheets() if w.title == "Jobs")
    return next(r[H.index("status")] for r in ws.get_all_values()[1:] if r[0] == key)


def test_sheet_cli_commands(sh, tmp_path, capsys, monkeypatch):
    def run(*argv):
        return cli.main(list(argv), sh=sh, ensure=lambda s: None)

    out = tmp_path / "new.json"
    assert run("export-new", "--out", str(out)) == 0
    exported = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]
    assert {r["job_key"] for r in exported} == {"d", "e"}
    ratings = tmp_path / "r.jsonl"
    ratings.write_text("".join(json.dumps({"job_key": k, "status": "ready", "fit_score": 8, "must_haves": ["x"],
                                           "fit_notes": "ok", "tailor_decision": "as_is"}) + "\n" for k in "de"),
                       encoding="utf-8")
    assert run("import-ratings", str(ratings)) == 0
    assert status(sh, "d") == "ready"
    assert run("reprioritize") == 0
    assert run("claim", "--out", str(tmp_path / "claim.json")) == 0
    claimed = next(k for k in "abde" if status(sh, k) == "applying")
    assert run("finish", claimed, "--status", "applied", "--confirmation", "ok") == 0
    assert status(sh, claimed) == "applied"
    assert run("mark-applied", "c") == 0 and run("not-interested", "e") == 0
    bank = tmp_path / "answer_bank.md"
    monkeypatch.setattr(q, "get_stores", lambda sh=None: type("S", (), {"questions": type("Q", (), {
        "all": staticmethod(lambda: [])})()})())
    assert run("bank-sync", "--bank", str(bank)) == 0
    # applied rows older than the archive window move to the Archive tab, which is Postgres too
    ws = next(w for w in sh.worksheets() if w.title == "Jobs")
    old = (NOW - timedelta(days=q.ARCHIVE_DAYS + 5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ws.batch_update([{"range": a1(c, 2 + [r[0] for r in ws.get_all_values()[1:]].index("c")),
                      "values": [[v]]} for c, v in (("applied_at", old), ("scraped_at", old))])
    assert run("archive") == 0
    arch = next(w for w in sh.worksheets() if w.title == "Archive")
    assert [r[0] for r in arch.get_all_values()[1:]] == ["c"]
    assert "c" not in [r[0] for r in ws.get_all_values()[1:]]
    capsys.readouterr()


def test_digest_notify_and_other_readers(sh, monkeypatch):
    rows = sink.read_jobs_since(sh, "2026-06-10T00:00:00Z")
    assert {r["job_key"] for r in rows} == {"a", "b", "c", "d", "e"}
    assert sink.read_jobs_since(sh, "2026-06-11T00:00:00Z") == []
    ws = next(w for w in sh.worksheets() if w.title == "Jobs")
    ws.get_all_values()  # row numbers refer to the latest read of the tab (records_since does not set them)
    ws.batch_update([{"range": a1("hot", 2), "values": [["TRUE"]]}])
    pushes = []
    monkeypatch.setattr(notify, "push", lambda t, m, u, dry: pushes.append(t) or True)
    res = notify.notify_hot(sh, False, 5)
    assert res["pushed"] == 1 and len(pushes) == 1
    assert notify.notify_hot(sh, False, 5)["pushed"] == 0  # hot_notified was stamped
    keys = sink.existing_keys(sh) if hasattr(sink, "existing_keys") else set()
    assert {"a", "b"} <= set(keys)


def test_other_scripts_smoke(sh, tmp_path, monkeypatch, capsys):
    from jobbot import pipeline
    from jobbot.companies import CompanyMatcher
    from scripts import backfill_text, consolidate_locations, recheck_experience

    # digest: nothing was scraped in the last 24 hours (the rows are dated 2026-06)
    monkeypatch.setattr(pipeline, "sheet_configured", lambda: True)
    monkeypatch.setattr(pipeline.sheet, "open_sheet", lambda: sh)
    assert pipeline.run_digest(True) == 0
    # consolidate_locations: two postings of one role in two cities merge into one row, the other is skipped
    sink.append_jobs(sh, [job("x1", company="Dup Co", title="Data Role", location="Denver, CO", status="new"),
                          job("x2", company="Dup Co", title="Data Role", location="Austin, TX", status="new")])
    monkeypatch.setattr("scripts.runlock.lock_is_live", lambda: False)
    matcher = CompanyMatcher([])
    assert consolidate_locations.main(["--apply"], sh=sh, matcher=matcher) == 0
    assert {status(sh, "x1"), status(sh, "x2")} == {"new", "skip"}
    # recheck_experience and backfill_text read and plan through the same worksheet
    assert recheck_experience.main(["--dry-run"], sh=sh) == 0
    res = backfill_text.run(sh, 5, True, TARGETS, tmp_path / "state.json")
    assert isinstance(res, dict)
    capsys.readouterr()
