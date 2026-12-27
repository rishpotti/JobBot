"""The submit gate and `approve --approval` against the real approvals table (shared test Postgres). Only an approval
answered through public.answer_approval by the signed-in user ever yields "allow", and only once."""
import json

import psycopg
import pytest
from pgutil import add_auth_user, agent_dsn
from test_agent_sql import commit_as, seed_jobs
from test_submit_gate import KEY, click, setup_job

from jobbot import config
from jobbot.store import pg, remote
from scripts import apply_tools as at
from scripts import submit_gate as sg
from scripts.guard_helpers import SUBMIT_FILE, guard_dir, stamp_awaiting

pytestmark = pytest.mark.pg


@pytest.fixture
def env(pg_db, monkeypatch, tmp_path):
    a = add_auth_user(pg_db, "a@example.com")
    b = add_auth_user(pg_db, "b@example.com")
    seed_jobs(pg_db, a, KEY, "other:job")
    seed_jobs(pg_db, b, "bk1")
    monkeypatch.setattr(config, "load_env", lambda: None)
    monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, a))
    monkeypatch.setenv("JOBBOT_APPROVAL_CHANNEL", "app")
    work = tmp_path / "work"
    d = setup_job(work)
    stamp_awaiting(work, d.name)
    yield pg_db, a, b, work, d
    pg.close_all()


def sql(dsn, text, params=()):
    with psycopg.connect(dsn, autocommit=True) as conn:
        cur = conn.execute(text, params)
        return cur.fetchall() if cur.description else []


def answer(dsn, user, aid, verdict="go", text=""):
    return commit_as(dsn, user, "select id from public.answer_approval(%s, %s, %s)", (aid, verdict, text))


def ask(key=KEY):
    return remote.create_approval(key, "submit", "Acme: Engineer", "CHECKS: pass")


def forge_armed(work, d, **over):
    """What a forged submit.armed would look like (the applier cannot write there, but the gate must not trust it)."""
    rec = {"job_key": KEY, "action": "left_click", "tab_id": 77, "ref": "ref_12", "probe": False, "approval_id": 1,
           "ts": json.loads((guard_dir(work, d.name) / "awaiting.json").read_text(encoding="utf-8"))["ts"], **over}
    (guard_dir(work, d.name) / SUBMIT_FILE).write_text(json.dumps(rec), encoding="utf-8")


def test_a_web_go_allows_exactly_one_click(env):
    dsn, a, _, work, d = env
    aid = ask()
    with pytest.raises(at.ToolError, match="not a usable go"):  # not answered yet: cannot even arm
        at.cmd_arm_submit(work, KEY, False, aid)
    answer(dsn, a, aid, "go")
    at.cmd_arm_submit(work, KEY, False, aid)
    assert sql(dsn, "select consumed_at from public.approvals where id = %s", (aid,)) == [(None,)]  # arming != using
    assert click(work) == "allow"
    assert sql(dsn, "select consumed_at is not null from public.approvals where id = %s", (aid,)) == [(True,)]
    assert click(work) == "deny"  # the armed click is gone
    forge_armed(work, d, approval_id=aid)  # a replayed arming with the same approval: the go is already used
    assert click(work) == "deny"
    with pytest.raises(at.ToolError, match="not a usable go"):
        at.cmd_arm_submit(work, KEY, False, aid)


@pytest.mark.parametrize("verdict, text", [("fix", "Name: Al"), ("skip", "")])
def test_other_verdicts_never_allow(env, verdict, text):
    dsn, a, _, work, d = env
    aid = ask()
    answer(dsn, a, aid, verdict, text)
    with pytest.raises(at.ToolError):
        at.cmd_arm_submit(work, KEY, False, aid)
    forge_armed(work, d, approval_id=aid)
    assert click(work) == "deny"


def test_unanswered_approval_denies_a_forged_arming(env):
    dsn, a, _, work, d = env
    aid = ask()
    forge_armed(work, d, approval_id=aid)
    assert click(work) == "deny"
    assert sql(dsn, "select consumed_at from public.approvals where id = %s", (aid,)) == [(None,)]


def test_a_go_for_another_job_never_allows(env):
    dsn, a, _, work, d = env
    aid = ask("other:job")
    answer(dsn, a, aid, "go")
    with pytest.raises(at.ToolError, match="another job"):
        at.cmd_arm_submit(work, KEY, False, aid)
    forge_armed(work, d, approval_id=aid)
    assert click(work) == "deny"
    assert sql(dsn, "select consumed_at from public.approvals where id = %s", (aid,)) == [(None,)]  # not burned


def test_an_old_go_never_allows(env):
    dsn, a, _, work, d = env
    aid = ask()
    answer(dsn, a, aid, "go")
    sql(dsn, "update public.approvals set answered_at = now() - interval '16 minutes' where id = %s", (aid,))
    with pytest.raises(at.ToolError, match="15 minutes"):
        at.cmd_arm_submit(work, KEY, False, aid)
    forge_armed(work, d, approval_id=aid)
    assert click(work) == "deny"


def test_a_voided_go_never_allows(env):
    """The session ended (close_approvals) with the go unused: a later session cannot use it."""
    dsn, a, _, work, d = env
    cid = commit_as(dsn, a, "select id from public.queue_command('rate', '{}'::jsonb)")[0]
    aid = remote.create_approval(KEY, "submit", "Acme: Engineer", command_id=cid)
    answer(dsn, a, aid, "go")
    remote.close_approvals(cid, "expired")
    with pytest.raises(at.ToolError, match="session ended"):
        at.cmd_arm_submit(work, KEY, False, aid)
    forge_armed(work, d, approval_id=aid)
    assert click(work) == "deny"
    assert sql(dsn, "select consumed_at from public.approvals where id = %s", (aid,)) == [(None,)]


def test_a_go_on_a_non_submit_approval_never_allows(env):
    """verdict go on a confirm row (only reachable by skipping answer_approval's kind check) is refused."""
    dsn, a, _, work, d = env
    aid = remote.create_approval(KEY, "confirm", "ok?")
    sql(dsn, "update public.approvals set status = 'answered', verdict = 'go', answered_at = now(), "
             "answered_by = 'web' where id = %s", (aid,))
    with pytest.raises(at.ToolError, match="not a submit approval"):
        at.cmd_arm_submit(work, KEY, False, aid)
    forge_armed(work, d, approval_id=aid)
    assert click(work) == "deny"
    assert sql(dsn, "select consumed_at from public.approvals where id = %s", (aid,)) == [(None,)]


def test_a_go_not_answered_by_the_web_never_allows(env):
    """Even a row that says verdict go and status answered (as if written by something other than the web path)."""
    dsn, a, _, work, d = env
    aid = ask()
    sql(dsn, "update public.approvals set status = 'answered', verdict = 'go', answered_at = now(), "
             "answered_by = 'agent' where id = %s", (aid,))  # superuser here; the real agent role cannot do this
    with pytest.raises(at.ToolError, match="web app"):
        at.cmd_arm_submit(work, KEY, False, aid)
    forge_armed(work, d, approval_id=aid)
    assert click(work) == "deny"


def test_the_agent_role_cannot_answer_an_approval(env):
    dsn, a, _, work, d = env
    aid = ask()
    for stmt in ("update public.approvals set status = 'answered', verdict = 'go', answered_at = now(), "
                 "answered_by = 'web' where id = %s",
                 "update public.approvals set verdict = 'go' where id = %s",
                 "update public.approvals set answered_by = 'web' where id = %s"):
        with pytest.raises(psycopg.errors.Error):
            pg._run(stmt, (aid,))
    with pytest.raises(psycopg.errors.Error):
        pg._run("select * from public.answer_approval(%s, 'go', '')", (aid,))  # authenticated only
    forge_armed(work, d, approval_id=aid)
    assert click(work) == "deny"
    assert remote.get_approval(aid)["status"] == "pending"


def test_another_users_answer_does_not_count(env):
    dsn, a, b, work, d = env
    aid = ask()
    with pytest.raises(psycopg.errors.Error):
        answer(dsn, b, aid, "go")  # not b's row
    forge_armed(work, d, approval_id=aid)
    assert click(work) == "deny"


def test_a_database_error_denies(env, monkeypatch):
    dsn, a, _, work, d = env
    aid = ask()
    answer(dsn, a, aid, "go")
    at.cmd_arm_submit(work, KEY, False, aid)
    pg.close_all()

    def refused(dsn):  # a refused connection, instantly (a real closed port takes seconds on Windows)
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(pg, "_connect", refused)
    assert click(work) == "deny"
    monkeypatch.setenv("JOBBOT_PG_DSN", "")
    forge_armed(work, d, approval_id=aid)
    assert click(work) == "deny"
    assert sg.decide({"tool_name": "mcp__claude-in-chrome__computer",
                      "tool_input": {"action": "left_click", "tabId": 77, "ref": "ref_12"}}, work)[0] == "deny"


def test_chat_mode_is_unchanged(env, monkeypatch):
    dsn, a, _, work, d = env
    monkeypatch.delenv("JOBBOT_APPROVAL_CHANNEL")
    aid = ask()
    answer(dsn, a, aid, "go")
    at.cmd_arm_submit(work, KEY, False)
    assert click(work) == "ask"
    assert sql(dsn, "select consumed_at from public.approvals where id = %s", (aid,)) == [(None,)]
