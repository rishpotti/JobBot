"""jobbot.store.remote against a real database, as the jobbot_agent role (the laptop agent's view of the queue)."""

from __future__ import annotations

import hashlib
import threading

import psycopg
import pytest
from pgutil import add_auth_user, agent_dsn
from test_agent_sql import commit_as, new_approval, seed_jobs

from jobbot.store import pg, remote

pytestmark = pytest.mark.pg


@pytest.fixture
def env(pg_db, monkeypatch):
    a = add_auth_user(pg_db, "a@example.com")
    b = add_auth_user(pg_db, "b@example.com")
    seed_jobs(pg_db, a, "k1", "k2")
    seed_jobs(pg_db, b, "bk1")
    seed_jobs(pg_db, a, "arch", archived=True)
    monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, a))
    yield pg_db, a, b
    pg.close_all()


def queue(dsn, owner, kind="rate", payload="{}"):
    return commit_as(dsn, owner, "select id from public.queue_command(%s, %s::jsonb)", (kind, payload))[0]


def sql(dsn, text, params=()):
    with psycopg.connect(dsn, autocommit=True) as conn:
        cur = conn.execute(text, params)
        return cur.fetchall() if cur.description else []


def test_no_dsn_raises(monkeypatch):
    monkeypatch.delenv("JOBBOT_PG_DSN", raising=False)
    with pytest.raises(RuntimeError, match="JOBBOT_PG_DSN"):
        remote.claim_next_command("h")


def test_heartbeat_upserts_one_row(env):
    dsn, a, _ = env
    for paused, until in ((False, None), (True, "2026-12-30T12:00:00Z")):
        remote.heartbeat("laptop", version="1.2", host="PC", paused=paused, paused_until=until,
                         running=[{"command_id": 5, "kind": "apply", "started_at": "t", "job_keys": ["k1"]}],
                         info={"python": "3.12"})
    rows = sql(dsn, "select agent_id, version, host, paused, paused_until, running, info, user_id::text "
                    "from public.agents")
    assert len(rows) == 1
    assert rows[0][:4] == ("laptop", "1.2", "PC", True) and rows[0][4].isoformat().startswith("2026-12-30T12:00:00")
    assert rows[0][5][0]["command_id"] == 5 and rows[0][6] == {"python": "3.12"} and rows[0][7] == a
    remote.heartbeat("laptop", version="1.3", host="PC", paused=False, paused_until=None, running=[])
    assert sql(dsn, "select version, paused_until, running, info from public.agents") == [("1.3", None, [], {})]


def test_claim_is_oldest_first_and_marks_running(env):
    dsn, a, b = env
    first = queue(dsn, a, "pause", '{"hours": 1}')
    second = queue(dsn, a, "rate")
    queue(dsn, b, "resume")  # another user's command is not visible to this agent
    got = remote.claim_next_command("laptop")
    assert got["id"] == first and got["status"] == "running" and got["agent_id"] == "laptop"
    assert got["kind"] == "pause" and got["payload"] == {"hours": 1.0} and got["picked_at"].endswith("Z")
    assert got["cancel_requested"] is False and got["created_at"].endswith("Z")
    assert remote.claim_next_command("laptop")["id"] == second
    assert remote.claim_next_command("laptop") is None


def test_claim_expires_commands_older_than_24h(env):
    dsn, a, _ = env
    old = queue(dsn, a, "pause", '{"hours": 2}')
    fresh = queue(dsn, a, "rate")
    sql(dsn, "update public.commands set created_at = now() - interval '25 hours' where id = %s", (old,))
    assert remote.claim_next_command("laptop")["id"] == fresh
    assert sql(dsn, "select status, finished_at is not null, error from public.commands where id = %s", (old,)) == [
        ("expired", True, "queued for more than 24 hours")]
    assert remote.claim_next_command("laptop") is None


def test_claim_skip_locked_gives_each_command_once(env):
    dsn, a, _ = env
    ids = {queue(dsn, a, "pause", f'{{"hours": {h}}}') for h in (1, 2, 3, 4)}
    got: list[int] = []
    agent = agent_dsn(dsn, a)
    lock = threading.Lock()

    def worker(name):
        with psycopg.connect(agent, autocommit=True) as conn:
            for _ in range(5):
                row = conn.execute(
                    "with c as (select id from public.commands where status = 'queued' order by created_at, id "
                    "for update skip locked limit 1) update public.commands m set status = 'running', "
                    "agent_id = %s from c where m.id = c.id returning m.id", (name,)).fetchone()
                if row:
                    with lock:
                        got.append(row[0])

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(3)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(got) == sorted(ids)  # every command claimed exactly once

    # and a row locked by another transaction is skipped, not waited for
    queue(dsn, a, "rate")
    with psycopg.connect(agent_dsn(dsn, a)) as holder:
        holder.execute("select id from public.commands where status = 'queued' for update")
        assert remote.claim_next_command("laptop") is None
        holder.rollback()
    assert remote.claim_next_command("laptop")["kind"] == "rate"


def test_finish_command_and_state(env):
    dsn, a, _ = env
    cid = queue(dsn, a)
    remote.claim_next_command("laptop")
    assert remote.command_state(cid) == {"status": "running", "cancel_requested": False}
    commit_as(dsn, a, "select id from public.cancel_command(%s)", (cid,))
    assert remote.command_state(cid) == {"status": "running", "cancel_requested": True}
    remote.finish_command(cid, "done", result={"applied": 2})
    assert remote.command_state(cid)["status"] == "done"
    assert sql(dsn, "select result, error, finished_at is not null from public.commands where id = %s", (cid,)) == [
        ({"applied": 2}, "", True)]
    remote.finish_command(cid, "failed", error="boom")
    assert sql(dsn, "select status, error from public.commands where id = %s", (cid,)) == [("failed", "boom")]
    with pytest.raises(ValueError):
        remote.finish_command(cid, "running")
    assert remote.command_state(999999) == {"status": "missing", "cancel_requested": False}


def test_fail_stale_running(env):
    dsn, a, _ = env
    one, two, three = queue(dsn, a, "pause", '{"hours": 1}'), queue(dsn, a), queue(dsn, a, "resume")
    remote.claim_next_command("laptop")
    remote.claim_next_command("laptop")
    sql(dsn, "update public.commands set agent_id = 'other', status = 'running' where id = %s", (three,))
    assert remote.fail_stale_running("laptop", "agent restarted") == 2
    assert sql(dsn, "select id, status, error from public.commands order by id") == [
        (one, "failed", "agent restarted"), (two, "failed", "agent restarted"), (three, "running", "")]
    assert remote.fail_stale_running("laptop", "again") == 0


def test_owned_job_keys(env):
    assert remote.owned_job_keys(["k1", "k2", "bk1", "arch", "nope"]) == {"k1", "k2"}
    assert remote.owned_job_keys([]) == set()


def test_create_and_get_approval(env):
    dsn, a, _ = env
    cid = queue(dsn, a)
    aid = remote.create_approval("k1", "question", "Visa?", "body", options=["Yes", "No"], command_id=cid)
    row = remote.get_approval(aid)
    assert row["status"] == "pending" and row["verdict"] is None and row["options"] == ["Yes", "No"]
    assert row["command_id"] == cid and row["has_screenshot"] is False and row["user_id"] == a
    assert row["created_at"].endswith("Z") and row["expires_at"].endswith("Z") and row["answered_at"] is None
    with pytest.raises(LookupError):
        remote.get_approval(999999)
    assert sql(dsn, "select count(*) from public.approval_media") == [(0,)]


def test_create_approval_with_screenshot_and_expiry(env):
    dsn, a, _ = env
    aid = remote.create_approval("k1", "submit", "Submit?", screenshot=b"\x89PNGdata", mime="image/jpeg",
                                 expires_minutes=5)
    assert remote.get_approval(aid)["has_screenshot"] is True
    assert sql(dsn, "select screenshot, mime from public.approval_media where approval_id = %s", (aid,)) == [
        (b"\x89PNGdata", "image/jpeg")]
    left = sql(dsn, "select extract(epoch from expires_at - now()) from public.approvals where id = %s", (aid,))
    assert 200 < float(left[0][0]) <= 300
    with pytest.raises(ValueError):
        remote.create_approval("k1", "submit", "x", screenshot=b"x" * 1_572_865)
    with pytest.raises(psycopg.errors.CheckViolation):
        remote.create_approval("k1", "weird", "x")


def test_create_approval_expires_stale_pending_rows(env):
    dsn, a, _ = env
    stale = new_approval(dsn, a, expires_at="2020-01-01")
    remote.create_approval("k1", "confirm", "ok?")
    assert remote.get_approval(stale)["status"] == "expired"


def test_consume_go(env):
    dsn, a, _ = env
    aid = remote.create_approval("k1", "submit", "Submit?")
    assert remote.consume_go(aid, "k1") is False  # unanswered
    commit_as(dsn, a, "select id from public.answer_approval(%s, 'go')", (aid,))
    assert remote.consume_go(aid, "k2") is False  # other job
    assert remote.consume_go(aid, "k1") is True
    assert remote.consume_go(aid, "k1") is False  # once
    assert remote.get_approval(aid)["consumed_at"].endswith("Z")


def test_consume_go_refuses_non_go_and_old_answers(env):
    dsn, a, _ = env
    skip = remote.create_approval("k1", "submit", "s")
    commit_as(dsn, a, "select id from public.answer_approval(%s, 'skip')", (skip,))
    assert remote.consume_go(skip, "k1") is False
    yes = remote.create_approval("k1", "confirm", "c")
    commit_as(dsn, a, "select id from public.answer_approval(%s, 'yes')", (yes,))
    assert remote.consume_go(yes, "k1") is False
    old = remote.create_approval("k1", "submit", "o")
    commit_as(dsn, a, "select id from public.answer_approval(%s, 'go')", (old,))
    sql(dsn, "update public.approvals set answered_at = now() - interval '16 minutes' where id = %s", (old,))
    assert remote.consume_go(old, "k1") is False  # default max_age 15 min
    assert remote.consume_go(old, "k1", max_age_s=3600) is True
    forged = remote.create_approval("k1", "submit", "f")
    sql(dsn, "update public.approvals set status = 'answered', verdict = 'go', answered_by = 'agent', "
             "answered_at = now() where id = %s", (forged,))  # answered by a superuser, not through the web function
    assert remote.consume_go(forged, "k1") is False


def test_consume_go_requires_a_submit_approval(env):
    dsn, a, _ = env
    aid = remote.create_approval("k1", "confirm", "c")
    sql(dsn, "update public.approvals set status = 'answered', verdict = 'go', answered_at = now(), "
             "answered_by = 'web' where id = %s", (aid,))  # only reachable around answer_approval's kind check
    assert remote.consume_go(aid, "k1") is False


def test_approval_status_is_lean(env):
    dsn, a, _ = env
    aid = remote.create_approval("k1", "submit", "t", "x" * 5000)
    st = remote.approval_status(aid)
    assert set(st) == {"status", "verdict", "answer", "answered_by", "consumed_at", "expires_at", "job_key", "kind"}
    assert st["status"] == "pending" and st["kind"] == "submit" and st["expires_at"].endswith("Z")
    commit_as(dsn, a, "select id from public.answer_approval(%s, 'go')", (aid,))
    assert remote.approval_status(aid)["verdict"] == "go"
    with pytest.raises(LookupError):
        remote.approval_status(999999)


def test_close_approvals_voids_an_unused_go(env):
    dsn, a, _ = env
    cid = queue(dsn, a)
    used = remote.create_approval("k1", "submit", "u", command_id=cid)
    unused = remote.create_approval("k1", "submit", "n", command_id=cid)
    for i in (used, unused):
        commit_as(dsn, a, "select id from public.answer_approval(%s, 'go')", (i,))
    assert remote.consume_go(used, "k1") is True
    remote.close_approvals(cid, "expired")
    assert remote.consume_go(unused, "k1") is False
    voided = sql(dsn, "select id, voided_at is not null from public.approvals where id in (%s, %s) order by id",
                 (used, unused))
    assert voided == [(used, False), (unused, True)]
    remote.close_approvals(cid, "expired")  # idempotent: nothing to void twice


def test_consume_go_ignores_another_users_approval(env):
    dsn, a, b = env
    other = new_approval(dsn, b, job_key="bk1")
    commit_as(dsn, b, "select id from public.answer_approval(%s, 'go')", (other,))
    assert remote.consume_go(other, "bk1") is False


def test_close_approvals(env):
    dsn, a, _ = env
    cid = queue(dsn, a)
    one = remote.create_approval("k1", "submit", "1", command_id=cid)
    two = remote.create_approval("k1", "confirm", "2", command_id=cid)
    answered = remote.create_approval("k1", "confirm", "3", command_id=cid)
    commit_as(dsn, a, "select id from public.answer_approval(%s, 'yes')", (answered,))
    unrelated = remote.create_approval("k1", "submit", "4")
    assert remote.close_approvals(cid) == 2
    assert [remote.get_approval(i)["status"] for i in (one, two, answered, unrelated)] == [
        "cancelled", "cancelled", "answered", "pending"]
    other = remote.create_approval("k1", "submit", "5", command_id=cid)
    assert remote.close_approvals(cid, "expired") == 1 and remote.get_approval(other)["status"] == "expired"
    with pytest.raises(ValueError):
        remote.close_approvals(cid, "answered")


def test_upsert_document_skips_same_sha(env, tmp_path):
    dsn, a, _ = env
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1 one")
    assert remote.upsert_document("k1", "resume", pdf) is True
    assert remote.upsert_document("k1", "resume", pdf) is False
    row = sql(dsn, "select file_name, sha256, size, content, user_id::text from public.documents")
    assert row == [("resume.pdf", hashlib.sha256(b"%PDF-1 one").hexdigest(), 10, b"%PDF-1 one", a)]
    stamp = sql(dsn, "select updated_at from public.documents")[0][0]
    pdf.write_bytes(b"%PDF-1 two!")
    assert remote.upsert_document("k1", "resume", pdf) is True
    row = sql(dsn, "select size, content, updated_at from public.documents")
    assert len(row) == 1 and row[0][:2] == (11, b"%PDF-1 two!") and row[0][2] >= stamp
    cover = tmp_path / "cover.pdf"
    cover.write_bytes(b"%PDF-1 cover")
    assert remote.upsert_document("k1", "cover_letter", cover) is True
    assert sql(dsn, "select count(*) from public.documents") == [(2,)]
    with pytest.raises(ValueError):
        remote.upsert_document("k1", "photo", pdf)
    big = tmp_path / "big.pdf"
    big.write_bytes(b"x" * 2_097_153)
    with pytest.raises(ValueError):
        remote.upsert_document("k2", "resume", big)


def test_delete_documents(env, tmp_path):
    f = tmp_path / "r.pdf"
    f.write_bytes(b"a")
    remote.upsert_document("k1", "resume", f)
    remote.upsert_document("k1", "cover_letter", f)
    remote.upsert_document("k2", "resume", f)
    assert remote.delete_documents("k1") == 2
    assert remote.delete_documents("k1") == 0
