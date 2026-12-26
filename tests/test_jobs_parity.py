"""The same jobqueue/sink operations on a fake Google Sheet and on Postgres behind a HybridSheet give the same grids."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from test_jobs_pg import env  # noqa: F401 - fixture
from test_sheet_cli import NOW, TARGETS, FakeSheet, FakeWS, job

from jobbot import jobqueue as q
from jobbot.companies import CompanyMatcher
from jobbot.sinks import sheet as sink
from jobbot.store import jobs_pg
from jobbot.store.jobs_pg import HybridSheet

pytestmark = pytest.mark.pg

MATCHER = CompanyMatcher([{"name": "Acme", "category": "big", "priority": False}])


class ParityWS(FakeWS):
    def col_values(self, n):
        return [r[n - 1] if len(r) >= n else "" for r in self.rows]

    def get_all_records(self, **kw):
        return [dict(zip(self.rows[0], r, strict=False)) for r in self.rows[1:]]


class ParitySheet(FakeSheet):
    def __init__(self):
        self.tabs = [ParityWS(t, c) for t, c in sink.TABS.items()]

    def values_batch_get(self, ranges, **kw):
        return {"valueRanges": [{"values": self.ws(r.strip("'")).get_all_values()} for r in ranges]}


def _jobs(*keys: str, **kw) -> list[dict]:
    return [job(k, company="Acme" if k < "c" else f"Co{k}", title=f"Role {k}", salary_min=85000.0, is_priority=False,
                **({"scraped_at": "2026-05-01T08:00:00Z"} if k == "d" else {}), **kw) for k in keys]


def scenario(sh, tmp_path, monkeypatch) -> list:
    """Every operation the Jobs/Archive tabs see; returns the operations' own results."""
    out: list = []
    tmp_path.mkdir(parents=True, exist_ok=True)
    sink.append_jobs(sh, _jobs("a", "b", "c", "d", "e", "f", "g", "h") + _jobs("a"))
    old = job("old", scraped_at="2026-05-01T08:00:00Z", status="skip", title="Ancient")
    sh.worksheets()[0].append_rows([sink.job_to_row(old, sink.JOBS_COLUMNS)])
    sh.worksheets()[4].append_rows([sink.job_to_row(job("arch1", status="applied"), sink.JOBS_COLUMNS)])
    dup = [job("n1", company="Acme", title="Role a", location="Denver, CO"), job("n2", company="Acme", title="Fresh")]
    kept, dropped = sink.drop_known_roles(sh, dup, MATCHER)
    out.append((kept, dropped))
    sink.append_jobs(sh, kept)
    ratings = tmp_path / "ratings.jsonl"
    lines = [{"job_key": k, "status": st, "fit_score": fit, "must_haves": ["python"], "fit_notes": f"note {k}",
              "tailor_decision": "as_is"} for k, st, fit in (("a", "ready", 9), ("b", "ready", 8), ("c", "rated", 7),
                                                              ("d", "rated", 6), ("e", "ready", 8.5), ("f", "rated", 5),
                                                              ("g", "ready", 8), ("zzz", "rated", 5))]
    ratings.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    out.append(q.import_ratings(sh, ratings, False, targets=TARGETS))
    out.append(q.claim(sh, None, False, targets=TARGETS))
    claimed = next(r for r in need_rows(sh) if r["status"] == "applying")["job_key"]
    out.append(q.finish(sh, claimed, "needs_human", "unknown question", "", "", "asked", False))
    out.append(q.mark_manual_applied(sh, "c", False))
    prior = q.mark_not_interested(sh, "d", False)
    out.append(prior)
    out.append(q.mark_manual_only(sh, "e", False))
    out.append(q.mark_back_to_ready(sh, "e", False))
    out.append(q.restore_row(sh, "d", {"status": "rated", "fit_notes": "note d", "apply_notes": "",
                                       "applied_at": "", "needs_human_reason": ""}, False))
    out.append(q.mark_not_interested(sh, "d", False))  # skip + old scraped_at: archived below
    out.append(q.reprioritize(sh, False, targets=TARGETS, at=NOW))
    out.append(q.reserve_manual(sh, False, targets=TARGETS))
    work = tmp_path / "apply"
    (work / claimed).mkdir(parents=True)
    (work / claimed / "result.json").write_text(json.dumps({"status": "needs_human", "questions_added": ["Visa?"]}),
                                                encoding="utf-8")
    answered = SimpleNamespace(job_key=claimed, answer="yes")
    stores = SimpleNamespace(questions=SimpleNamespace(all=lambda: [answered]))
    monkeypatch.setattr(q, "get_stores", lambda sh=None: stores)
    out.append(q.requeue_answered(sh, False, work_dir=work))
    out.append(q.expire(sh, False, fetch=lambda u: (404 if "cof" in u else 200, u, "")))
    out.append(q.archive(sh, False))
    return out


def plain(x):
    """Results with every scalar as the string a Sheet cell would show (the fake keeps floats, Postgres text)."""
    if isinstance(x, dict):
        return {k: plain(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [plain(v) for v in x]
    return jobs_pg._text(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else x


def need_rows(sh) -> list[dict]:
    return q.need_tab(sh, "Jobs").rows


def grid(sh, tab: str) -> list[list[str]]:
    ws = next(w for w in sh.worksheets() if w.title == tab)
    return [[jobs_pg._text(c) for c in r] for r in ws.get_all_values()]


def test_same_operations_same_grids(env, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(q, "now", lambda: NOW)
    monkeypatch.setattr(q.secrets, "token_hex", lambda n=8: "ab" * n)
    fake = ParitySheet()
    want = scenario(fake, tmp_path / "sheet", monkeypatch)
    hybrid = HybridSheet(ParitySheet)
    got = scenario(hybrid, tmp_path / "pg", monkeypatch)
    assert plain(got) == plain(want)
    assert grid(hybrid, "Jobs") == grid(fake, "Jobs")
    pick = [(r[0], r[sink.JOBS_COLUMNS.index("status")]) for r in grid(fake, "Archive")[1:]]
    assert [(r[0], r[sink.JOBS_COLUMNS.index("status")]) for r in grid(hybrid, "Archive")[1:]] == pick
    statuses = {r[0]: r[sink.JOBS_COLUMNS.index("status")] for r in grid(hybrid, "Jobs")[1:]}
    assert len(pick) == 3 and ("d", "skip") in pick  # the scenario really exercised the Archive move
    assert {"a", "b", "n2"} <= set(statuses)
    assert {"manual", "applied", "needs_human", "expired"} <= set(statuses.values())


def test_archive_append_carries_the_rows_values(env, tmp_path):  # noqa: F811
    def run(sh):
        jobs, arch = sh.worksheets()[0], sh.worksheets()[4]
        jobs.append_rows([sink.job_to_row(job(k, status="ready"), sink.JOBS_COLUMNS) for k in ("a", "b")])
        jobs.get_all_values()
        arch.append_rows([sink.job_to_row(job("a", status="expired", my_notes="edited"), sink.JOBS_COLUMNS)])
        jobs.delete_rows(2)
        cols = [sink.JOBS_COLUMNS.index(c) for c in ("job_key", "status", "my_notes")]
        return grid(sh, "Jobs"), [[r[i] for i in cols] for r in grid(sh, "Archive")[1:]]

    want = run(ParitySheet())
    got = run(HybridSheet(ParitySheet))
    assert got[1] == want[1] == [["a", "expired", "edited"]]
    assert got[0][1:] == want[0][1:] and [r[0] for r in got[0][1:]] == ["b"]
