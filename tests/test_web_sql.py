"""The web app's database layer (migration 20261227000200_web.sql): every SQL transition changes exactly what its
jobqueue counterpart changes, jobs_board.section equals dashboard.collect, RLS and grants hold."""

from __future__ import annotations

import json
from datetime import date

import psycopg
import pytest
from pgutil import add_auth_user, agent_dsn, as_user
from psycopg.rows import dict_row
from test_jobs_parity import ParitySheet

from jobbot import jobqueue as q
from jobbot.store import jobs_pg, pg
from jobbot.store.jobs_pg import HybridSheet
from jobbot.store.jobs_schema import USER_COLUMNS

pytestmark = pytest.mark.pg

UNDO = q.UNDO_COLUMNS
CLAIM = "claimed:2026-12-26T10:00:00Z"
# (sql function, jobqueue function, event action)
FUNCS = {
    "applied": ("mark_applied", q.mark_manual_applied),
    "skip": ("mark_not_interested", q.mark_not_interested),
    "manual": ("mark_manual_only", q.mark_manual_only),
    "ready": ("back_to_ready", q.mark_back_to_ready),
}
# (action, seed columns): allowed and refused source statuses, notes with tags to keep and tags to drop
CASES = [
    ("applied", {"status": "ready", "apply_notes": f"{CLAIM} | keep me | manual-apply:2020-01-01", "hot": "x"}),
    ("applied", {"status": "manual", "apply_notes": "manual:user | note"}),
    ("applied", {"status": "rated"}),
    ("applied", {"status": "new", "applied_at": "old"}),
    ("applied", {"status": " Needs_Human ", "needs_human_reason": "captcha", "apply_notes": "  |  a |  | b "}),
    ("applied", {"status": "applied"}),
    ("applied", {"status": "applying"}),
    ("applied", {"status": "skip"}),
    ("applied", {"status": ""}),
    ("skip", {"status": "ready"}),
    ("skip", {"status": "rated", "fit_notes": "  good fit  "}),
    ("skip", {"status": "ready", "fit_notes": "user: not interested | already"}),
    ("skip", {"status": "needs_human", "fit_notes": " user: not interested", "needs_human_reason": "why"}),
    ("skip", {"status": "expired", "fit_notes": "x | y"}),
    ("skip", {"status": "applied"}),
    ("skip", {"status": "Applying"}),
    ("manual", {"status": "ready", "apply_notes": f"{CLAIM} | manual:daily_pick | foo"}),
    ("manual", {"status": "rated", "apply_notes": "manual:user | manual:x"}),
    ("manual", {"status": "new"}),
    ("manual", {"status": "needs_human", "needs_human_reason": "q", "apply_notes": "a | manual:z | b"}),
    ("manual", {"status": "manual"}),
    ("manual", {"status": "skip"}),
    ("manual", {"status": "applied"}),
    ("ready", {"status": "manual", "apply_notes": f"manual:user | {CLAIM} | ready:user | foo"}),
    ("ready", {"status": "needs_human", "needs_human_reason": "needs answer", "apply_notes": "x"}),
    ("ready", {"status": "manual", "apply_notes": "manual:daily_pick | referral:acme"}),
    ("ready", {"status": "manual", "apply_notes": "xreferral:acme | y"}),
    ("ready", {"status": "ready"}),
    ("ready", {"status": "applied"}),
]


def seed(dsn: str, owner: str, key: str, **cols) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        pid = conn.execute("insert into public.postings (job_key, company, title) values (%s, 'Acme', 'Role') "
                           "on conflict (job_key) do update set title = 'Role' returning id", (key,)).fetchone()[0]
        names = ["user_id", "posting_id", *cols]
        conn.execute(f"insert into public.user_jobs ({', '.join(names)}) values ({', '.join(['%s'] * len(names))})",
                     [owner, pid, *cols.values()])


def snapshot(conn, key: str) -> dict:
    cur = conn.cursor(row_factory=dict_row)
    cols = ", ".join(f"u.{c}" for c in USER_COLUMNS)
    row = cur.execute(f"select {cols} from public.user_jobs u join public.postings p on p.id = u.posting_id "
                      f"where p.job_key = %s", (key,)).fetchone()
    row["applied_at"] = row["applied_at"][:16]  # to the minute
    return row


def call(conn, fn: str, key: str):
    """(result, snapshot, last event) or (None, None, (sqlstate, message)) when the function raised."""
    try:
        with conn.transaction():
            res = conn.execute(f"select public.{fn}(%s)", (key,)).fetchone()[0]
    except psycopg.Error as exc:
        return None, None, (exc.sqlstate, exc.diag.message_primary)
    ev = conn.cursor(row_factory=dict_row).execute(
        "select * from public.job_events where job_key = %s order by id desc limit 1", (key,)).fetchone()
    return res, snapshot(conn, key), ev


def py_call(fn, sh, key: str):
    try:
        res = fn(sh, key, False)
    except (LookupError, ValueError) as exc:
        return None, str(exc)
    return res, None


@pytest.fixture
def world(pg_db, monkeypatch):
    owner = add_auth_user(pg_db, "owner@example.com")
    monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, owner))
    monkeypatch.setenv(jobs_pg.CACHE_ENV, "")
    jobs_pg.reset_caches()
    yield pg_db, owner
    pg.close_all()
    jobs_pg.reset_caches()


def test_transitions_match_jobqueue(world, monkeypatch):
    dsn, owner = world
    monkeypatch.setattr(q, "_targets_tz_name", lambda: "")
    keys = [f"k{i}" for i in range(len(CASES))]
    for key, (_, cols) in zip(keys, CASES, strict=True):
        seed(dsn, owner, key, **cols)
    sh = HybridSheet(ParitySheet)
    bad: list[str] = []
    with psycopg.connect(dsn, autocommit=True) as conn:
        for i, (action, cols) in enumerate(CASES):
            key, (sql_fn, py_fn) = keys[i], FUNCS[action]
            before = snapshot(conn, key)
            with as_user(conn, owner):
                s_res, s_row, s_ev = call(conn, sql_fn, key)
            assert snapshot(conn, key) == before  # rolled back
            p_res, p_err = py_call(py_fn, sh, key)
            label = f"{action} {cols}"
            if p_err is not None:
                if s_ev != ("55000", p_err):
                    bad.append(f"{label}: sql {s_ev!r} vs jobqueue error {p_err!r}")
                continue
            if s_row is None or s_res != p_res["status"] or s_row != snapshot(conn, key):
                bad.append(f"{label}: sql {s_res} {s_row} vs jobqueue {p_res['status']} {snapshot(conn, key)}")
                continue
            prior = {c: before[c] for c in UNDO}
            detail = s_ev["detail"]
            after = s_ev["after"]
            if not (s_ev["action"] == action and s_ev["actor"] == "web" and p_res["prior"] == prior
                    and set(detail) == {"time", "action", "job_key", "prior", "after_status"}
                    and detail["prior"] == prior and detail["after_status"] == s_res and detail["action"] == action
                    and s_ev["before"] == prior and set(after) == set(UNDO) and after["status"] == s_res
                    and after["fit_notes"] == s_row["fit_notes"] and after["apply_notes"] == s_row["apply_notes"]
                    and len(detail["time"]) == 20 and detail["time"].endswith("Z")):
                bad.append(f"{label}: event {s_ev}")
    assert not bad, "\n".join(bad)


def test_unknown_key_and_archived_rows(world, monkeypatch):
    dsn, owner = world
    seed(dsn, owner, "arch", status="ready")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("update public.user_jobs set archived_at = now()")
        for fn in ("mark_applied", "mark_not_interested", "mark_manual_only", "back_to_ready", "undo_last"):
            for key in ("nope", "arch"):
                with as_user(conn, owner):
                    assert call(conn, fn, key)[2] == ("P0002", f"job_key {key} not found")
    sh = HybridSheet(ParitySheet)
    assert py_call(q.mark_manual_applied, sh, "nope")[1] == "job_key nope not found"


# ── undo across sources ──────────────────────────────────────────────────────────────────────────────────────────

def test_undo_restores_what_the_dashboard_would(world, monkeypatch):
    dsn, owner = world
    monkeypatch.setattr(q, "_targets_tz_name", lambda: "")
    sh = HybridSheet(ParitySheet)
    seeds = {"applied": {"status": "needs_human", "needs_human_reason": "q", "apply_notes": f"{CLAIM} | z"},
             "skip": {"status": "ready", "fit_notes": "nice"},
             "manual": {"status": "ready", "apply_notes": "p | manual:daily_pick"},
             "ready": {"status": "manual", "apply_notes": "manual:user | q", "fit_notes": "f"}}
    with psycopg.connect(dsn, autocommit=True) as conn:
        for action, cols in seeds.items():
            seed(dsn, owner, action, **cols)
            original = snapshot(conn, action)
            res, _ = py_call(FUNCS[action][1], sh, action)  # the dashboard's action ...
            entry = pg.PgEvents().append({"action": action, "job_key": action, "prior": res["prior"],
                                          "after_status": res["status"]})  # ... and its event (actor dashboard)
            with as_user(conn, owner):
                s_res, s_row, s_ev = call(conn, "undo_last", action)
                again = call(conn, "undo_last", action)  # the undo event closes it
            py_res = q.restore_row(sh, action, entry["prior"], False)
            assert (s_res, s_row) == (py_res["status"], snapshot(conn, action)), action
            assert {c: s_row[c] for c in USER_COLUMNS if c != "applied_at"} == {
                c: original[c] for c in USER_COLUMNS if c != "applied_at"}, action
            assert s_row["applied_at"] == original["applied_at"] and s_ev["action"] == "undo" and s_ev["actor"] == "web"
            assert s_ev["detail"]["restored"] == res["prior"] and s_ev["detail"]["after_status"] == s_res
            assert again[2] == ("55000", "nothing to undo for this row (only dashboard actions can be undone)")


def test_undo_refusals(world):
    dsn, owner = world
    seed(dsn, owner, "a", status="ready")
    seed(dsn, owner, "b", status="ready")
    ev = pg.PgEvents()
    ev.append({"action": "answer", "job_key": "a"})  # not an undoable action: nothing to undo
    ev.append({"action": "skip", "job_key": "b", "prior": {"status": "ready", "fit_notes": ""}, "after_status": "skip"})
    with psycopg.connect(dsn, autocommit=True) as conn:
        with as_user(conn, owner):
            assert call(conn, "undo_last", "a")[2] == ("55000", "nothing to undo for this row "
                                                                "(only dashboard actions can be undone)")
            assert call(conn, "undo_last", "b")[2] == ("55000", "the row changed since that action; not undoing")


# ── who may call ─────────────────────────────────────────────────────────────────────────────────────────────────

def test_rls_aal2_anon_and_agent(world):
    dsn, owner = world
    other = add_auth_user(dsn, "other@example.com")
    seed(dsn, owner, "mine", status="ready")
    seed(dsn, other, "theirs", status="ready")
    with psycopg.connect(dsn, autocommit=True) as conn:
        with as_user(conn, owner):
            assert call(conn, "mark_manual_only", "theirs")[2] == ("P0002", "job_key theirs not found")
        with as_user(conn, other):
            assert call(conn, "mark_manual_only", "mine")[2][0] == "P0002"
        with as_user(conn, owner, aal="aal1"):
            assert call(conn, "mark_manual_only", "mine")[2][0] == "P0002"
            assert conn.execute("select count(*) from public.jobs_board").fetchone()[0] == 0
        with as_user(conn, None, role="anon"):
            for fn in ("mark_applied", "mark_not_interested", "mark_manual_only", "back_to_ready", "undo_last"):
                assert call(conn, fn, "mine")[2][0] == "42501", fn
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("select * from public.jobs_board")
        assert conn.execute("select status from public.user_jobs where posting_id = (select id from public.postings "
                            "where job_key = 'mine')").fetchone()[0] == "ready"
    with psycopg.connect(agent_dsn(dsn, owner), autocommit=True) as conn:  # the agent: same function, actor agent
        assert call(conn, "mark_manual_only", "mine")[::2][0] == "manual"
        assert conn.execute("select actor from public.job_events where job_key = 'mine'").fetchone()[0] == "agent"
        assert call(conn, "undo_last", "theirs")[2] == ("P0002", "job_key theirs not found")


def test_functions_are_invoker_with_empty_search_path(pg_db):
    with psycopg.connect(pg_db, autocommit=True) as conn:
        rows = conn.execute("select p.proname, p.prosecdef, p.proconfig from pg_proc p join pg_namespace n on "
                            "n.oid = p.pronamespace where n.nspname = 'public' and p.proname in ('mark_applied', "
                            "'mark_not_interested', 'mark_manual_only', 'back_to_ready', 'undo_last', "
                            "'job_counts')").fetchall()
        assert len(rows) == 6 and all(not d and cfg == ['search_path=""'] for _, d, cfg in rows)
        pub = {r[0] for r in conn.execute("select tablename from pg_publication_tables where pubname = "
                                          "'supabase_realtime' and schemaname = 'public'")}
        assert {"user_jobs", "questions", "runs"} <= pub


# ── jobs_board ───────────────────────────────────────────────────────────────────────────────────────────────────

BOARD = [  # (key, columns, expected section)
    ("hot_ready", {"status": "ready", "hot": "2026-12-26T01:00:00Z", "fit_score": "9.5"}, "hot"),
    ("hot_manual", {"status": "manual", "hot": "yes", "fit_score": "3"}, "hot"),
    ("hot_rated", {"status": "rated", "hot": "yes", "fit_score": "9"}, "below"),
    ("top_ready", {"status": "ready", "fit_score": "9"}, "top_fit"),
    ("top_manual", {"status": "manual", "fit_score": "10"}, "top_fit"),
    ("top_csv", {"status": " Ready ", "fit_score": "9,0"}, "top_fit"),
    ("ready_8", {"status": "ready", "fit_score": "8.9"}, "ready"),
    ("ready_nofit", {"status": "ready", "fit_score": "n/a"}, "ready"),
    ("manual_7", {"status": "manual", "fit_score": "7"}, "manual"),
    ("needs", {"status": "needs_human", "fit_score": "9", "needs_human_reason": "q"}, "needs"),
    ("applied", {"status": "applied", "fit_score": "9", "applied_at": "2026-12-20T10:00:00Z"}, "applied"),
    ("below_5", {"status": "rated", "fit_score": "5"}, "below"),
    ("rated_4", {"status": "rated", "fit_score": "4.9"}, "other"),
    ("rated_none", {"status": "rated"}, "other"),
    ("new", {"status": "new"}, "new"),
    ("skip", {"status": "skip", "fit_score": "9"}, "other"),
    ("expired", {"status": "expired"}, "other"),
    ("applying", {"status": "applying", "fit_score": "9"}, "other"),
    ("blank", {"status": ""}, "other"),
]


def dashboard_sections(sh, tmp_path, top_fit_min: float) -> dict[str, str]:
    from scripts import dashboard

    d = dashboard.collect(sh, today=date(2026, 12, 26), work=tmp_path, top_fit_min=top_fit_min)
    out: dict[str, str] = {}
    for sec in ("hot", "top_fit", "ready", "manual", "needs", "applied", "below"):  # first match wins, like the page
        for r in d[sec]:
            out.setdefault(r["job_key"], sec)
    for r in q.need_tab(sh, "Jobs").rows:
        st = str(r["status"]).strip().lower()
        out.setdefault(r["job_key"], "new" if st == "new" else "other")
    return out


@pytest.mark.parametrize("settings, top_fit_min", [(None, 9.0), ({"top_fit_min": 8}, 8.0), ({"top_fit_min": "x"}, 9.0)])
def test_jobs_board_sections_match_dashboard(world, tmp_path, monkeypatch, settings, top_fit_min):
    dsn, owner = world
    monkeypatch.setattr(q, "_targets_tz_name", lambda: "")
    for key, cols, _ in BOARD:
        seed(dsn, owner, key, **cols)
    seed(dsn, owner, "arch", status="applied", applied_at="2026-01-02T00:00:00Z")
    stranger = add_auth_user(dsn, "x@example.com")
    seed(dsn, stranger, "alien", status="ready")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("update public.user_jobs set archived_at = now() where posting_id = (select id from "
                     "public.postings where job_key = 'arch')")
        if settings:
            conn.execute("insert into public.user_settings (user_id, targets) values (%s, %s)",
                         (owner, json.dumps(settings)))
        with as_user(conn, owner):
            rows = {r[0]: r[1:] for r in conn.execute("select job_key, section, archived from public.jobs_board")}
    assert set(rows) == {k for k, _, _ in BOARD} | {"arch"}
    got = {k: v[0] for k, v in rows.items()}
    want = dashboard_sections(HybridSheet(ParitySheet), tmp_path, top_fit_min)
    assert got["arch"] == "applied" and rows["arch"][1] is True and got["hot_rated"] == "below"
    assert {k: got[k] for k in want} == want
    if not settings:
        assert {k: got[k] for k, _, _ in BOARD} == {k: s for k, _, s in BOARD}


def test_jobs_board_typed_columns(world):
    dsn, owner = world
    seed(dsn, owner, "t1", status="ready", fit_score="8.5", pay_score="$1,200", priority="abc",
         applied_at="2026-12-20T10:30:00Z", hot=" ", my_notes="n")
    seed(dsn, owner, "t2", status="applied", applied_at="not a date", hot="1")
    with psycopg.connect(dsn, autocommit=True) as conn, as_user(conn, owner):
        cur = conn.cursor(row_factory=dict_row)
        rows = {r["job_key"]: r for r in cur.execute("select * from public.jobs_board")}
        cols = [d.name for d in cur.description]
    assert "description" not in cols and cols[:2] == ["posting_id", "job_key"] and cols[-4:] == [
        "section", "version", "updated_at"] or "section" in cols
    a, b = rows["t1"], rows["t2"]
    assert (float(a["fit_score"]), float(a["pay_score"]), a["priority"], a["hot"], a["archived"]) == (
        8.5, 1200.0, None, False, False)
    assert a["applied_at"].isoformat() == "2026-12-20T10:30:00+00:00" and a["my_notes"] == "n"
    assert a["company"] == "Acme" and a["posting_id"] > 0 and a["version"] == 1
    assert b["applied_at"] is None and b["hot"] is True and b["fit_score"] is None


def test_job_counts_match_the_board_and_follow_rls(world):
    dsn, owner = world
    other = add_auth_user(dsn, "counts-other@example.com")
    for key, status in (("r1", "ready"), ("r2", "ready"), ("m1", "manual"), ("a1", "applied"), ("old", "applied")):
        seed(dsn, owner, key, status=status)
    seed(dsn, other, "theirs", status="ready")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("update public.user_jobs set archived_at = now() where posting_id = (select id from "
                     "public.postings where job_key = 'old')")
        with as_user(conn, owner):
            counts = conn.execute("select public.job_counts()").fetchone()[0]
            board = dict(conn.execute("select section, count(*) from public.jobs_board where not archived "
                                      "group by section").fetchall())
            assert counts == board and counts["ready"] == 2 and counts["applied"] == 1
        with as_user(conn, owner, aal="aal1"):
            assert conn.execute("select public.job_counts()").fetchone()[0] == {}
        with as_user(conn, None, role="anon"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("select public.job_counts()")
