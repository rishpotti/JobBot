"""Phase 3b database layer (migration 20261228000200_agent.sql): queue_command / cancel_command validation,
answer_approval, RLS, and the forgery tests: the agent's role can never answer or alter an approval's verdict."""

from __future__ import annotations

import base64
import json
from contextlib import contextmanager

import psycopg
import pytest
from pgutil import add_auth_user, agent_dsn, as_user

pytestmark = pytest.mark.pg

DENIED = psycopg.errors.InsufficientPrivilege


def seed_jobs(dsn: str, owner: str, *keys: str, archived: bool = False) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        for key in keys:
            pid = conn.execute("insert into public.postings (job_key, company, title) values (%s, 'Acme', 'Role') "
                               "on conflict (job_key) do update set title = 'Role' returning id", (key,)).fetchone()[0]
            conn.execute("insert into public.user_jobs (user_id, posting_id, archived_at) "
                         "values (%s, %s, case when %s then now() end)", (owner, pid, archived))


@contextmanager
def expect(conn, exc, code: str | None = None):
    """An error inside its own savepoint, so the surrounding transaction survives."""
    with pytest.raises(exc) as info, conn.transaction():
        yield
    if code:
        assert info.value.sqlstate == code


def queue(conn, kind, payload=None):
    """The queued command's (id, payload) via queue_command."""
    return conn.execute("select id, payload from public.queue_command(%s, %s::jsonb)",
                        (kind, json.dumps(payload or {}))).fetchone()


def commit_as(dsn: str, user_id: str, sql: str, params=(), aal: str = "aal2"):
    """Runs one statement as a signed-in user and COMMITS (as_user rolls back)."""
    with psycopg.connect(dsn) as conn, conn.transaction():
        conn.execute("select set_config('request.jwt.claims', %s, true)",
                     (json.dumps({"role": "authenticated", "aal": aal, "sub": user_id}),))
        conn.execute("set local role authenticated")
        return conn.execute(sql, params).fetchone()


def new_approval(dsn: str, owner: str, kind="submit", job_key="j1", command_id=None, **cols) -> int:
    names = ["user_id", "job_key", "kind", "title", "command_id", *cols]
    with psycopg.connect(dsn, autocommit=True) as conn:
        return conn.execute(f"insert into public.approvals ({', '.join(names)}) "
                            f"values ({', '.join(['%s'] * len(names))}) returning id",
                            [owner, job_key, kind, "t", command_id, *cols.values()]).fetchone()[0]


@pytest.fixture
def env(pg_db):
    a = add_auth_user(pg_db, "a@example.com")
    b = add_auth_user(pg_db, "b@example.com")
    seed_jobs(pg_db, a, "k1", "k2", "k3")
    seed_jobs(pg_db, b, "bk1")
    seed_jobs(pg_db, a, "arch", archived=True)
    return pg_db, a, b


# ── queue_command ───────────────────────────────────────────────────────────────────────────────────────────────────
def test_queue_each_kind_normalises_payload(env):
    dsn, a, _ = env
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        cid, payload = queue(conn, "apply", {"n": 3, "job_keys": ["k1", "k2", "k1"]})
        assert payload == {"n": 3, "job_keys": ["k1", "k2"], "dry": False}
        row = conn.execute("select status, user_id::text from public.commands where id = %s", (cid,)).fetchone()
        assert row == ("queued", a)
        assert queue(conn, "apply", {"job_keys": ["k1", "k2"], "dry": True})[1] == {
            "n": 2, "job_keys": ["k1", "k2"], "dry": True}
        assert queue(conn, "apply", {"n": 10})[1] == {"n": 10, "job_keys": [], "dry": False}
        assert queue(conn, "tailor", {"job_keys": ["k3"]})[1] == {"job_keys": ["k3"], "force": False}
        assert queue(conn, "rate")[1] == {"fresh": False}
        assert queue(conn, "rate", {"fresh": True})[1] == {"fresh": True}
        assert queue(conn, "pause")[1] == {"hours": None}
        assert queue(conn, "pause", {"hours": 0.5})[1] == {"hours": 0.5}
        assert queue(conn, "resume")[1] == {}


BAD = [
    ("bogus", {}, "22023"), (None, {}, "22023"),
    ("apply", {}, "22023"), ("apply", {"n": 0}, "22023"), ("apply", {"n": 11}, "22023"),
    ("apply", {"n": 1.5}, "22023"), ("apply", {"n": "3"}, "22023"), ("apply", {"n": 1, "dry": "yes"}, "22023"),
    ("apply", {"n": 1, "job_keys": ["k1", "k2"]}, "22023"),  # n < len
    ("apply", {"n": 10, "job_keys": [f"k{i}" for i in range(11)]}, "22023"),
    ("apply", {"n": 1, "extra": 1}, "22023"), ("apply", {"n": 1, "job_keys": "k1"}, "22023"),
    ("apply", {"n": 1, "job_keys": None}, "22023"),
    ("apply", {"n": 1, "job_keys": [1]}, "22023"), ("apply", {"n": 1, "job_keys": ["bad key"]}, "22023"),
    ("apply", {"n": 1, "job_keys": ["a" * 301]}, "22023"), ("apply", {"n": 1, "job_keys": ["x;drop"]}, "22023"),
    ("apply", {"n": 1, "job_keys": ["-rf"]}, "22023"), ("tailor", {"job_keys": ["-k1"]}, "22023"),
    ("apply", {"n": 1, "job_keys": ["nope"]}, "P0002"), ("apply", {"n": 1, "job_keys": ["bk1"]}, "P0002"),
    ("apply", {"n": 1, "job_keys": ["arch"]}, "P0002"),
    ("tailor", {}, "22023"), ("tailor", {"job_keys": []}, "22023"), ("tailor", {"job_keys": ["k1"], "x": 1}, "22023"),
    ("tailor", {"job_keys": [f"k{i}" for i in range(26)]}, "22023"),
    ("tailor", {"job_keys": ["k1"], "force": 1}, "22023"), ("tailor", {"job_keys": ["nope"]}, "P0002"),
    ("rate", {"fresh": "x"}, "22023"), ("rate", {"hours": 1}, "22023"),
    ("pause", {"hours": 0.4}, "22023"), ("pause", {"hours": 169}, "22023"), ("pause", {"hours": "2"}, "22023"),
    ("resume", {"hours": 1}, "22023"),
]


@pytest.mark.parametrize(("kind", "payload", "code"), BAD)
def test_queue_rejects_bad_input(env, kind, payload, code):
    dsn, a, _ = env
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        with expect(conn, psycopg.Error, code):
            queue(conn, kind, payload)
        assert conn.execute("select count(*) from public.commands").fetchone()[0] == 0


def test_queue_rejects_non_object_payload(env):
    dsn, a, _ = env
    with psycopg.connect(dsn) as conn, as_user(conn, a), expect(conn, psycopg.Error, "22023"):
        conn.execute("select * from public.queue_command('rate', '[1]'::jsonb)")


def test_queue_accepts_25_tailor_keys_and_key_charset(env):
    dsn, a, _ = env
    odd = "https://x.io/a-b_c.d:e?f=g~h+i%20/j"
    seed_jobs(dsn, a, odd, *[f"t{i}" for i in range(25)])
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        queue(conn, "tailor", {"job_keys": [f"t{i}" for i in range(25)]})
        queue(conn, "tailor", {"job_keys": [odd], "force": True})


def test_queue_dedupes_and_caps(env):
    dsn, a, b = env
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        first = queue(conn, "tailor", {"job_keys": ["k1"]})
        again = queue(conn, "tailor", {"job_keys": ["k1"], "force": False})
        assert first[0] == again[0]
        assert conn.execute("select count(*) from public.commands").fetchone()[0] == 1
        # one job_events row per queue (the duplicate logged nothing)
        assert conn.execute("select count(*) from public.job_events where action = 'queue:tailor'").fetchone()[0] == 1
        for i in range(19):
            queue(conn, "pause", {"hours": 1 + i})
        assert conn.execute("select count(*) from public.commands where status = 'queued'").fetchone()[0] == 20
        assert queue(conn, "pause", {"hours": 1})[0]  # an identical one is still deduped, not capped
        with expect(conn, psycopg.Error, "54000"):
            queue(conn, "resume")
    with psycopg.connect(dsn) as conn, as_user(conn, b):  # the cap is per user
        queue(conn, "resume")


def test_queue_logs_events(env):
    dsn, a, _ = env
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        cid, _ = queue(conn, "apply", {"n": 2, "job_keys": ["k1", "k2"]})
        queue(conn, "rate")
        rows = conn.execute("select job_key, action, actor, detail from public.job_events "
                            "where action like 'queue:%' order by action, job_key").fetchall()
        assert [(r[0], r[1], r[2]) for r in rows] == [("k1", "queue:apply", "web"), ("k2", "queue:apply", "web"),
                                                      ("", "queue:rate", "web")]
        assert rows[0][3] == {"command_id": cid}


# ── cancel_command ──────────────────────────────────────────────────────────────────────────────────────────────────
def test_cancel_command(env):
    dsn, a, b = env
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        cid = queue(conn, "rate")[0]
        row = conn.execute("select status, finished_at is not null, cancel_requested "
                           "from public.cancel_command(%s)", (cid,)).fetchone()
        assert row == ("cancelled", True, False)
        with expect(conn, psycopg.Error, "55000"):
            conn.execute("select * from public.cancel_command(%s)", (cid,))
        with expect(conn, psycopg.Error, "P0002"):
            conn.execute("select * from public.cancel_command(999999)")
    with psycopg.connect(dsn, autocommit=True) as conn:
        running = conn.execute("insert into public.commands (user_id, kind, status) values (%s, 'rate', 'running') "
                               "returning id", (a,)).fetchone()[0]
        done = conn.execute("insert into public.commands (user_id, kind, status) values (%s, 'rate', 'done') "
                            "returning id", (a,)).fetchone()[0]
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        row = conn.execute("select status, cancel_requested from public.cancel_command(%s)", (running,)).fetchone()
        assert row == ("running", True)
        with expect(conn, psycopg.Error, "55000"):
            conn.execute("select * from public.cancel_command(%s)", (done,))
    with psycopg.connect(dsn) as conn, as_user(conn, b), expect(conn, psycopg.Error, "P0002"):
        conn.execute("select * from public.cancel_command(%s)", (running,))  # someone else's command is invisible


def test_authenticated_cannot_write_commands_directly(env):
    dsn, a, _ = env
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        cid = queue(conn, "rate")[0]
        with expect(conn, DENIED):
            conn.execute("insert into public.commands (kind) values ('rate')")
        with expect(conn, DENIED):
            conn.execute("update public.commands set status = 'done' where id = %s", (cid,))
        with expect(conn, DENIED):
            conn.execute("delete from public.commands where id = %s", (cid,))
        with expect(conn, DENIED):
            conn.execute("insert into public.agents (agent_id) values ('x')")
        assert conn.execute("select count(*) from public.commands").fetchone()[0] == 1


# ── answer_approval ─────────────────────────────────────────────────────────────────────────────────────────────────
VERDICTS = [
    ("submit", "go", "", True), ("submit", "go", "  ", True), ("submit", "skip", "", True),
    ("submit", "fix", "change the phone", True), ("submit", "fix", "", False), ("submit", "fix", "   ", False),
    ("submit", "answer", "x", False), ("submit", "yes", "", False), ("submit", "bogus", "", False),
    ("submit", None, "", False), ("submit", "go", "x" * 2001, False),
    ("question", "answer", "42", True), ("question", "skip", "", True), ("question", "answer", "", False),
    ("question", "go", "", False), ("question", "yes", "", False),
    ("confirm", "yes", "", True), ("confirm", "no", "", True), ("confirm", "go", "", False),
    ("confirm", "answer", "x", False),
]


@pytest.mark.parametrize(("kind", "verdict", "answer", "ok"), VERDICTS)
def test_answer_approval_verdicts(env, kind, verdict, answer, ok):
    dsn, a, _ = env
    aid = new_approval(dsn, a, kind)
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        if not ok:
            with expect(conn, psycopg.Error, "22023"):
                conn.execute("select * from public.answer_approval(%s, %s, %s)", (aid, verdict, answer))
            return
        row = conn.execute("select status, verdict, answer, answered_by, answered_at is not null "
                           "from public.answer_approval(%s, %s, %s)", (aid, verdict, answer)).fetchone()
        assert row == ("answered", verdict, answer.strip(), "web", True)
        ev = conn.execute("select actor, detail from public.job_events where action = %s",
                          (f"approval:{verdict}",)).fetchone()
        assert ev == ("web", {"approval_id": aid})


def test_answer_approval_default_answer_and_double_answer(env):
    dsn, a, _ = env
    aid = new_approval(dsn, a)
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        assert conn.execute("select answer from public.answer_approval(%s, 'go')", (aid,)).fetchone()[0] == ""
        with expect(conn, psycopg.Error, "55000"):
            conn.execute("select * from public.answer_approval(%s, 'skip')", (aid,))


def test_answer_approval_expired_and_unavailable(env):
    dsn, a, b = env
    old = new_approval(dsn, a, expires_at="2020-01-01")
    cancelled = new_approval(dsn, a, status="cancelled")
    other = new_approval(dsn, a)
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        with expect(conn, psycopg.Error, "55000"):
            conn.execute("select * from public.answer_approval(%s, 'go')", (old,))
        with expect(conn, psycopg.Error, "55000"):
            conn.execute("select * from public.answer_approval(%s, 'go')", (cancelled,))
        with expect(conn, psycopg.Error, "P0002"):
            conn.execute("select * from public.answer_approval(999999, 'go')")
    with psycopg.connect(dsn) as conn, as_user(conn, b), expect(conn, psycopg.Error, "P0002"):
        conn.execute("select * from public.answer_approval(%s, 'go')", (other,))


def test_answer_approval_refuses_aal1_anon_and_agent(env):
    dsn, a, _ = env
    aid = new_approval(dsn, a)
    with psycopg.connect(dsn) as conn, as_user(conn, a, aal="aal1"), expect(conn, psycopg.Error):
        conn.execute("select * from public.answer_approval(%s, 'go')", (aid,))  # RLS hides the row
    with psycopg.connect(dsn) as conn, as_user(conn, None, role="anon"), expect(conn, DENIED):
        conn.execute("select * from public.answer_approval(%s, 'go')", (aid,))
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn:
        with pytest.raises(DENIED):
            conn.execute("select * from public.answer_approval(%s, 'go')", (aid,))
        with pytest.raises(DENIED):
            conn.execute("select * from jobbot_private.answer_approval_w(%s, 'go', '')", (aid,))
    with psycopg.connect(dsn, autocommit=True) as conn:
        assert conn.execute("select status from public.approvals where id = %s", (aid,)).fetchone()[0] == "pending"


def test_aal1_and_anon_cannot_queue_or_call_helpers(env):
    dsn, a, _ = env
    with psycopg.connect(dsn) as conn, as_user(conn, a, aal="aal1"):
        with expect(conn, psycopg.Error, "42501"):
            queue(conn, "rate")
        with expect(conn, psycopg.Error, "42501"):
            conn.execute("select * from jobbot_private.insert_command('rate', '{}')")
    with psycopg.connect(dsn) as conn, as_user(conn, None, role="anon"), expect(conn, DENIED):
        queue(conn, "rate")


# ── RLS ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_rls_other_user_aal1_and_anon(env):
    dsn, a, b = env
    commit_as(dsn, a, "select id from public.queue_command('rate', '{}')")
    new_approval(dsn, a, has_screenshot=True)
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn:
        conn.execute("insert into public.agents (agent_id) values ('h')")
        conn.execute("insert into public.documents (job_key, kind, file_name, sha256, size, content) "
                     "values ('k1', 'resume', 'r.pdf', 'x', 3, 'abc')")
    for table in ("commands", "approvals", "agents", "documents"):
        with psycopg.connect(dsn) as conn, as_user(conn, a):
            assert conn.execute(f"select count(*) from public.{table}").fetchone()[0] == 1
        with psycopg.connect(dsn) as conn, as_user(conn, b):
            assert conn.execute(f"select count(*) from public.{table}").fetchone()[0] == 0
        with psycopg.connect(dsn) as conn, as_user(conn, a, aal="aal1"):
            assert conn.execute(f"select count(*) from public.{table}").fetchone()[0] == 0
        with psycopg.connect(dsn) as conn, as_user(conn, None, role="anon"), expect(conn, DENIED):
            conn.execute(f"select count(*) from public.{table}")


def test_agent_sees_only_its_owners_rows(env):
    dsn, a, b = env
    new_approval(dsn, b, job_key="bk1")
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn:
        assert conn.execute("select count(*) from public.approvals").fetchone()[0] == 0
        aid = conn.execute("insert into public.approvals (job_key, kind, title) values ('k1', 'submit', 't') "
                           "returning id").fetchone()[0]
        assert conn.execute("select user_id::text from public.approvals where id = %s", (aid,)).fetchone()[0] == a


# ── forgery: the agent role cannot answer or alter an approval ────────────────────────────────────────────────────
FORGERIES = [
    "update public.approvals set verdict = 'go' where id = %s",
    "update public.approvals set answer = 'forged' where id = %s",
    "update public.approvals set answered_at = now() where id = %s",
    "update public.approvals set answered_by = 'web' where id = %s",
    "update public.approvals set status = 'answered' where id = %s",
    "update public.approvals set status = 'answered', verdict = 'go', answered_by = 'web', answered_at = now() "
    "where id = %s",
    "update public.approvals set title = 'x' where id = %s",
    "update public.approvals set user_id = gen_random_uuid() where id = %s",
    "delete from public.approvals where id = %s",
]


@pytest.mark.parametrize("sql", FORGERIES)
def test_agent_cannot_forge_or_alter(env, sql):
    dsn, a, _ = env
    aid = new_approval(dsn, a)
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn, pytest.raises(DENIED):
        conn.execute(sql, (aid,))
    with psycopg.connect(dsn, autocommit=True) as conn:
        assert conn.execute("select status, verdict, answer from public.approvals where id = %s",
                            (aid,)).fetchone() == ("pending", None, "")


INSERT_COLS = [("status", "'answered'"), ("verdict", "'go'"), ("answered_by", "'web'"), ("answered_at", "now()"),
               ("answer", "'x'"), ("consumed_at", "now()"), ("user_id", "gen_random_uuid()")]


@pytest.mark.parametrize(("col", "val"), INSERT_COLS)
def test_agent_cannot_insert_an_answered_approval(env, col, val):
    dsn, a, _ = env
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn, pytest.raises(DENIED):
        conn.execute(f"insert into public.approvals (job_key, kind, title, {col}) values ('k1', 'submit', 't', {val})")


def test_guard_trigger_blocks_the_agent_even_with_table_privileges(env):
    dsn, a, _ = env
    aid = new_approval(dsn, a)
    with psycopg.connect(dsn, autocommit=True) as conn:  # superuser: grant the columns, then act as the agent role
        conn.execute("grant update (verdict, answer, answered_by, answered_at, status) on public.approvals "
                     "to jobbot_agent")
        conn.execute("select set_config('request.jwt.claims', %s, false)", (json.dumps({"sub": a}),))  # RLS: the owner
        conn.execute("set role jobbot_agent")
        for sql in ("update public.approvals set verdict = 'go' where id = %s",
                    "update public.approvals set status = 'answered' where id = %s",
                    "update public.approvals set answer = 'x' where id = %s",
                    "update public.approvals set answered_by = 'web' where id = %s",
                    "update public.approvals set answered_at = now() where id = %s"):
            with pytest.raises(DENIED):
                conn.execute(sql, (aid,))
        conn.execute("update public.approvals set status = 'cancelled' where id = %s", (aid,))  # allowed from pending
        with pytest.raises(DENIED):
            conn.execute("update public.approvals set status = 'pending' where id = %s", (aid,))
        conn.execute("reset role")


def test_agent_close_only_from_pending(env):
    dsn, a, _ = env
    answered = new_approval(dsn, a)
    commit_as(dsn, a, "select id from public.answer_approval(%s, 'go')", (answered,))
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn:
        with pytest.raises(DENIED):
            conn.execute("update public.approvals set status = 'expired' where id = %s", (answered,))
        with pytest.raises(DENIED):
            conn.execute("update public.approvals set status = 'cancelled' where id = %s", (answered,))
        pending = conn.execute("insert into public.approvals (job_key, kind, title) values ('k1', 'confirm', 't') "
                               "returning id").fetchone()[0]
        conn.execute("update public.approvals set status = 'expired' where id = %s", (pending,))


@pytest.mark.parametrize("setup", ["pending", "skip", "fix", "question", "confirm_yes"])
def test_agent_cannot_consume_a_non_go_or_unanswered(env, setup):
    dsn, a, _ = env
    kind = {"question": "question", "confirm_yes": "confirm"}.get(setup, "submit")
    aid = new_approval(dsn, a, kind)
    answer = {"skip": "'skip'", "fix": "'fix', 'x'", "question": "'answer', 'x'", "confirm_yes": "'yes'"}.get(setup)
    if answer:
        commit_as(dsn, a, f"select id from public.answer_approval(%s, {answer})", (aid,))
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn, pytest.raises(DENIED):
        conn.execute("update public.approvals set consumed_at = now() where id = %s", (aid,))


def test_agent_consumes_a_go_once(env):
    dsn, a, _ = env
    aid = new_approval(dsn, a)
    commit_as(dsn, a, "select id from public.answer_approval(%s, 'go')", (aid,))
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn:
        conn.execute("update public.approvals set consumed_at = now() where id = %s", (aid,))
        for sql in ("update public.approvals set consumed_at = now() where id = %s",
                    "update public.approvals set consumed_at = null where id = %s",
                    "update public.approvals set status = 'cancelled' where id = %s"):
            with pytest.raises(DENIED):
                conn.execute(sql, (aid,))
        assert conn.execute("select consumed_at is not null from public.approvals where id = %s",
                            (aid,)).fetchone()[0]


def test_agent_voids_an_answered_approval_once_and_cannot_unvoid_or_consume_it(env):
    dsn, a, _ = env
    aid = new_approval(dsn, a)
    commit_as(dsn, a, "select id from public.answer_approval(%s, 'go')", (aid,))
    pending = new_approval(dsn, a)
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn:
        with pytest.raises(DENIED):  # only answered rows can be voided
            conn.execute("update public.approvals set voided_at = now() where id = %s", (pending,))
        conn.execute("update public.approvals set voided_at = now() where id = %s", (aid,))
        for sql in ("update public.approvals set voided_at = null where id = %s",
                    "update public.approvals set voided_at = now() where id = %s",
                    "update public.approvals set consumed_at = now() where id = %s"):
            with pytest.raises(DENIED):
                conn.execute(sql, (aid,))
        with pytest.raises(DENIED):  # not at insert either
            conn.execute("insert into public.approvals (job_key, kind, title, voided_at) "
                         "values ('k', 'confirm', 't', now())")
        with pytest.raises(psycopg.Error):  # the column grant stops the other columns as before
            conn.execute("update public.approvals set verdict = 'skip' where id = %s", (aid,))


def test_agent_cannot_consume_a_go_on_a_non_submit_approval(env):
    dsn, a, _ = env
    aid = new_approval(dsn, a, "confirm")
    with psycopg.connect(dsn, autocommit=True) as conn:  # the owner role, which skips answer_approval's kind check
        conn.execute("update public.approvals set status = 'answered', verdict = 'go', answered_at = now(), "
                     "answered_by = 'web' where id = %s", (aid,))
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn, pytest.raises(DENIED):
        conn.execute("update public.approvals set consumed_at = now() where id = %s", (aid,))


def test_authenticated_cannot_void(env):
    dsn, a, _ = env
    aid = new_approval(dsn, a)
    with pytest.raises(psycopg.Error):
        commit_as(dsn, a, "update public.approvals set voided_at = now() where id = %s returning id", (aid,))


def test_answered_approval_cannot_be_reanswered_by_the_owner(env):
    dsn, a, _ = env
    aid = new_approval(dsn, a)
    commit_as(dsn, a, "select id from public.answer_approval(%s, 'skip')", (aid,))
    with psycopg.connect(dsn) as conn, as_user(conn, a), expect(conn, psycopg.Error, "55000"):
        conn.execute("select * from public.answer_approval(%s, 'go')", (aid,))


def test_agent_cannot_touch_commands_columns_it_does_not_own(env):
    dsn, a, _ = env
    cid = commit_as(dsn, a, "select id from public.queue_command('rate', '{}')")[0]
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn:
        for sql in ("update public.commands set payload = '{}' where id = %s",
                    "update public.commands set kind = 'pause' where id = %s",
                    "update public.commands set cancel_requested = true where id = %s",
                    "delete from public.commands where id = %s"):
            with pytest.raises(DENIED):
                conn.execute(sql, (cid,))
        with pytest.raises(DENIED):
            conn.execute("insert into public.commands (kind) values ('rate')")
        conn.execute("update public.commands set status = 'running', picked_at = now(), agent_id = 'h' where id = %s",
                     (cid,))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("update public.commands set status = 'weird' where id = %s", (cid,))


# ── byte readers, documents, publication ───────────────────────────────────────────────────────────────────────────
def test_screenshot_and_document_only_for_the_owner(env):
    dsn, a, b = env
    aid = new_approval(dsn, a, has_screenshot=True)
    png = bytes(range(256)) * 3
    pdf = b"%PDF-" * 40
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn:
        conn.execute("insert into public.approval_media (approval_id, screenshot) values (%s, %s)", (aid, png))
        doc = conn.execute("insert into public.documents (job_key, kind, file_name, sha256, size, content) "
                           "values ('k1', 'resume', 'r.pdf', 'x', 3, %s) returning id", (pdf,)).fetchone()[0]
        assert conn.execute("select approval_screenshot(%s)", (aid,)).fetchone()[0].startswith("data:image/png;base64,")
        assert conn.execute("select document_content(%s)", (doc,)).fetchone()[0]
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        shot = conn.execute("select public.approval_screenshot(%s)", (aid,)).fetchone()[0]
        assert shot == "data:image/png;base64," + base64.b64encode(png).decode()
        assert base64.b64decode(conn.execute("select public.document_content(%s)", (doc,)).fetchone()[0]) == pdf
        assert conn.execute("select public.approval_screenshot(999999)").fetchone()[0] is None
        with expect(conn, DENIED):
            conn.execute("select screenshot from public.approval_media")
        with expect(conn, DENIED):
            conn.execute("select content from public.documents")
        with expect(conn, DENIED):
            conn.execute("select * from public.documents")
        assert conn.execute("select id, job_key, kind, file_name, sha256, size, updated_at from public.documents"
                            ).fetchall()
        with expect(conn, DENIED):
            conn.execute("insert into public.documents (job_key, kind, file_name, sha256, size, content) "
                         "values ('k1', 'resume', 'r', 'x', 1, 'a')")
    for who, kw in ((b, {}), (a, {"aal": "aal1"})):
        with psycopg.connect(dsn) as conn, as_user(conn, who, **kw):
            assert conn.execute("select public.approval_screenshot(%s)", (aid,)).fetchone()[0] is None
            assert conn.execute("select public.document_content(%s)", (doc,)).fetchone()[0] is None
    with psycopg.connect(dsn) as conn, as_user(conn, None, role="anon"), expect(conn, DENIED):
        conn.execute("select public.approval_screenshot(%s)", (aid,))
    with psycopg.connect(agent_dsn(dsn, b), autocommit=True) as conn:  # an agent linked to someone else
        assert conn.execute("select approval_screenshot(%s)", (aid,)).fetchone()[0] is None
        assert conn.execute("select document_content(%s)", (doc,)).fetchone()[0] is None


def test_size_limits(env):
    dsn, a, _ = env
    aid = new_approval(dsn, a)
    doc = ("insert into public.documents (job_key, kind, file_name, sha256, size, content) "
           "values ('k1', %s, 'r', 'x', 1, %s)")
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("insert into public.approval_media (approval_id, screenshot) values (%s, %s)",
                         (aid, b"x" * 1_572_865))
        conn.execute("insert into public.approval_media (approval_id, screenshot) values (%s, %s)",
                     (aid, b"x" * 1_572_864))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(doc, ("resume", b"x" * 2_097_153))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(doc, ("letter", b"a"))


def test_realtime_publication(pg_db):
    with psycopg.connect(pg_db, autocommit=True) as conn:
        tables = {r[0] for r in conn.execute("select tablename from pg_publication_tables "
                                              "where pubname = 'supabase_realtime' and schemaname = 'public'")}
    assert {"commands", "approvals"} <= tables and "agents" not in tables
    assert not tables & {"approval_media", "documents"}


def test_authenticated_has_no_privilege_on_the_private_helpers(env):
    dsn, a, _ = env
    with psycopg.connect(dsn) as conn, as_user(conn, a):
        with expect(conn, DENIED):
            conn.execute("update public.approvals set status = 'answered'")


def test_commands_updated_at_follows_updates(env):
    dsn, a, _ = env
    cid = commit_as(dsn, a, "select id from public.queue_command('rate', '{}')")[0]
    with psycopg.connect(agent_dsn(dsn, a), autocommit=True) as conn:
        before = conn.execute("select updated_at from public.commands where id = %s", (cid,)).fetchone()[0]
        conn.execute("update public.commands set status = 'running' where id = %s", (cid,))
        after = conn.execute("select updated_at from public.commands where id = %s", (cid,)).fetchone()[0]
    assert after > before
