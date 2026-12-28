"""scripts/agent.py: dispatch, refusals, cancel, crash recovery, locks and the exact PowerShell argument lists.
No test starts a process, window, Claude session, scheduled task or network call."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import agent
from scripts.agent import Agent, Refused, validate

ROOT = Path(__file__).resolve().parent.parent
PS = "powershell.exe"
CLAUDE = "C:/bin/claude.exe"


class FakeProc:
    _next = 1000

    def __init__(self, args=None, **kw):
        FakeProc._next += 1
        self.pid, self.args, self.kw, self.code = FakeProc._next, args, kw, None

    def poll(self):
        return self.code


class FakeStore:
    def __init__(self, owned=()):
        self.queue, self.owned = [], set(owned)
        self.finished, self.beats, self.closed, self.state = {}, [], [], {}
        self.running, self.docs = [], []   # running: ids of this agent's `running` commands in the database
        self.fail_claim = False

    def claim_next_command(self, agent_id):
        if self.fail_claim:
            raise RuntimeError("db down")
        return self.queue.pop(0) if self.queue else None

    def heartbeat(self, agent_id, **kw):
        self.beats.append(kw)

    def finish_command(self, cid, status, *, result=None, error=""):
        self.finished[cid] = (status, result, error)

    def command_state(self, cid):
        return self.state.get(cid, {"status": "running", "cancel_requested": False})

    def owned_job_keys(self, keys):
        return {k for k in keys if k in self.owned}

    def close_approvals(self, cid, status="cancelled"):
        self.closed.append((cid, status))
        return 0


class FakePause:
    def __init__(self, paused=False):
        self.paused, self.on_calls, self.off_calls = paused, [], 0

    def state(self):
        return self.paused, None

    def describe(self):
        return "paused (until 'pause off')" if self.paused else "running"

    def pause_on(self, hours=None):
        self.on_calls.append(hours)
        self.paused = True
        return datetime(2026, 12, 28, 12, 0, tzinfo=UTC) + timedelta(hours=hours) if hours else None

    def pause_off(self):
        self.off_calls += 1
        self.paused = False


class FakeLock:
    def __init__(self, live=False):
        self.live = live

    def lock_is_live(self, path=None):
        return self.live


ROWS = [
    {"job_key": "ready1", "status": "ready", "company": "A", "resume_file": "r.pdf", "url": "https://a.io/1"},
    {"job_key": "ready2", "status": "ready", "company": "B", "resume_file": "r2.pdf", "url": "https://b.io/2"},
    {"job_key": "rated1", "status": "rated", "company": "C", "resume_file": "", "url": "https://c.io/3"},
    {"job_key": "rated2", "status": "rated", "company": "D", "resume_file": "", "url": "https://d.io/4"},
    {"job_key": "applied1", "status": "applied", "company": "E", "resume_file": "x.pdf", "url": "https://e.io/5"},
]
OWNED = {r["job_key"] for r in ROWS}


@pytest.fixture
def env(tmp_path):
    spawned, killed, pushes, docs = [], [], [], []
    store = FakeStore(OWNED)
    now = [0.0]

    def popen(args, **kw):
        p = FakeProc(args, **kw)
        spawned.append(p)
        return p

    alive = set()  # (pid) the fake process table says are alive; tests add to it

    def instant(agent_id):
        for i, c in enumerate(store.queue):
            if c["kind"] in ("pause", "resume"):
                return store.queue.pop(i)
        return None

    def make(paused=False, lock_live=False, **kw):
        kw.setdefault("state_path", tmp_path / "agent_state.json")
        kw.setdefault("proc_start", lambda pid: 5000 + pid if pid in alive or pid > 1000 else None)
        kw.setdefault("claim_instant", instant)
        kw.setdefault("running_ids", lambda agent_id: list(store.running))
        ag = Agent(store=store, agent_id="PC", root=ROOT, popen=popen, kill=killed.append, clock=lambda: now[0],
                   sleep=lambda s: None, push=lambda t, m, u: pushes.append((t, m, u)), rows=lambda: ROWS,
                   docs=docs.append, pause=FakePause(paused), runlock=FakeLock(lock_live), claude_path=CLAUDE,
                   powershell=PS, app_url="https://app.example.com/", host="PC", **kw)
        return ag

    return type("E", (), {"store": store, "spawned": spawned, "killed": killed, "pushes": pushes, "docs": docs,
                          "now": now, "make": staticmethod(make), "alive": alive,
                          "state": tmp_path / "agent_state.json"})


def cmd(cid, kind, payload):
    return {"id": cid, "kind": kind, "payload": payload}


def script(name):
    return str(ROOT / "scripts" / name)


# ── exact argument lists ─────────────────────────────────────────────────────

def test_apply_args_exact(env):
    ag = env.make()
    env.store.queue.append(cmd(7, "apply", {"n": 3, "job_keys": ["ready1", "ready2"], "dry": True}))
    ag.tick()
    p = env.spawned[0]
    assert p.args == [PS, "-ExecutionPolicy", "Bypass", "-File", script("apply_session.ps1"), "-Phone", "-CommandId",
                      "7", "-N", "3", "-Job", "ready1,ready2", "-Dry", "-ClaudePath", CLAUDE]
    assert p.kw["cwd"] == str(ROOT)
    assert p.kw["creationflags"] == getattr(__import__("subprocess"), "CREATE_NEW_CONSOLE", 0x10)


def test_apply_top_n_has_no_job_or_dry(env):
    ag = env.make()
    env.store.queue.append(cmd(8, "apply", {"n": 2}))
    ag.tick()
    assert env.spawned[0].args[4:11] == [script("apply_session.ps1"), "-Phone", "-CommandId", "8", "-N", "2",
                                         "-ClaudePath"][:7]
    assert "-Job" not in env.spawned[0].args and "-Dry" not in env.spawned[0].args


def test_tailor_args_exact_and_force(env):
    ag = env.make()
    env.store.queue.append(cmd(9, "tailor", {"job_keys": ["rated1", "rated2"]}))
    ag.tick()
    assert env.spawned[0].args == [PS, "-ExecutionPolicy", "Bypass", "-File", script("tailor_session.ps1"), "-Phone",
                                   "-CommandId", "9", "-Job", "rated1,rated2", "-ClaudePath", CLAUDE]
    env.spawned[0].code = 0
    ag.tick()
    env.store.queue.append(cmd(10, "tailor", {"job_keys": ["ready1", "rated1"], "force": True}))
    ag.tick()
    assert env.spawned[1].args[-4:] == ["ready1,rated1", "-Force", "-ClaudePath", CLAUDE]


def test_rate_args(env):
    ag = env.make()
    env.store.queue.append(cmd(11, "rate", {"fresh": True}))
    ag.tick()
    assert env.spawned[0].args == [PS, "-ExecutionPolicy", "Bypass", "-File", script("run_rating.ps1"), "-Fresh",
                                   "-ClaudePath", CLAUDE]


def test_no_claude_path_omits_flag(env):
    ag = env.make()
    ag.claude = None
    env.store.queue.append(cmd(12, "rate", {"fresh": False}))
    ag.tick()
    assert env.spawned[0].args[-1] == script("run_rating.ps1")


def test_payload_text_never_reaches_a_shell_string(env):
    ag = env.make()
    env.store.queue.append(cmd(13, "apply", {"n": 1, "job_keys": ["ready1;calc"]}))
    ag.tick()
    assert env.spawned == [] and env.store.finished[13][0] == "failed"


# ── pause / resume ───────────────────────────────────────────────────────────

def test_pause_and_resume_are_immediate(env):
    ag = env.make()
    env.store.queue += [cmd(1, "pause", {"hours": 2}), cmd(2, "resume", {})]
    ag.tick()
    ag.tick()
    assert ag.pause.on_calls == [2] and ag.pause.off_calls == 1
    assert env.store.finished[1][0] == "done" and env.store.finished[1][1]["until"] == "2026-12-28T14:00:00Z"
    assert env.store.finished[2] == ("done", {}, "")
    assert env.spawned == []


# ── refusals ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("kind", "payload"), [("apply", {"n": 1}), ("rate", {"fresh": False})])
def test_refused_when_paused(env, kind, payload):
    ag = env.make(paused=True)
    env.store.queue.append(cmd(3, kind, payload))
    ag.tick()
    assert env.spawned == []
    status, _, error = env.store.finished[3]
    assert status == "failed" and "resume" in error
    assert env.pushes[0][0] == f"JobBot: {kind} failed"


@pytest.mark.parametrize(("kind", "payload"), [("apply", {"n": 1}), ("rate", {"fresh": False}),
                                               ("tailor", {"job_keys": ["rated1"]})])
def test_refused_when_runlock_live(env, kind, payload):
    ag = env.make(lock_live=True)
    env.store.queue.append(cmd(4, kind, payload))
    ag.tick()
    assert env.spawned == [] and env.store.finished[4][0] == "failed"
    assert "rating or contacts run" in env.store.finished[4][2]


def test_tailor_allowed_while_paused(env):
    ag = env.make(paused=True)
    env.store.queue.append(cmd(5, "tailor", {"job_keys": ["rated1"]}))
    ag.tick()
    assert len(env.spawned) == 1


def test_second_session_is_left_queued(env):
    ag = env.make()
    env.store.queue += [cmd(1, "apply", {"n": 1}), cmd(2, "tailor", {"job_keys": ["rated1"]})]
    ag.tick()
    ag.tick()  # busy: nothing is claimed
    assert len(env.spawned) == 1 and [c["id"] for c in env.store.queue] == [2]
    env.spawned[0].code = 0
    ag.tick()  # exit tracked, then the next command is claimed
    assert len(env.spawned) == 2


def test_dispatch_refuses_when_a_session_is_running(env):
    ag = env.make()
    env.store.queue.append(cmd(1, "apply", {"n": 1}))
    ag.tick()
    ag.dispatch(cmd(2, "rate", {"fresh": False}))
    assert env.store.finished[2][0] == "failed" and "still running" in env.store.finished[2][2]


def test_apply_ineligible_key_refused(env):
    ag = env.make()
    for cid, key in ((1, "applied1"), (2, "rated1"), (3, "ghost")):
        env.store.queue.append(cmd(cid, "apply", {"n": 1, "job_keys": [key]}))
        ag.tick()
        assert env.store.finished[cid][0] == "failed"
    assert env.spawned == []


def test_apply_skips_ineligible_and_runs_the_rest(env):
    ag = env.make()
    env.store.queue.append(cmd(4, "apply", {"n": 3, "job_keys": ["ready1", "applied1", "ghost"]}))
    ag.tick()
    p = env.spawned[0]
    assert p.args[p.args.index("-N") + 1] == "1" and p.args[p.args.index("-Job") + 1] == "ready1"
    sess = ag.sessions[4]
    assert {s["job_key"] for s in sess.skipped} == {"applied1", "ghost"}


def test_apply_key_not_owned_refused(env):
    env.store.owned.discard("ready1")
    ag = env.make()
    env.store.queue.append(cmd(1, "apply", {"n": 1, "job_keys": ["ready1"]}))
    ag.tick()
    assert env.store.finished[1][0] == "failed" and "not one of your" in env.store.finished[1][2]


def test_apply_indeed_link_refused(env):
    rows = [{"job_key": "ind", "status": "ready", "company": "I", "url": "https://www.indeed.com/viewjob?jk=1"}]
    env.store.owned.add("ind")
    ag = env.make()
    ag._rows = lambda: rows
    env.store.queue.append(cmd(1, "apply", {"n": 1, "job_keys": ["ind"]}))
    ag.tick()
    assert env.store.finished[1][0] == "failed"


def test_tailor_skips_ineligible_and_runs_the_rest(env):
    ag = env.make()
    env.store.queue.append(cmd(1, "tailor", {"job_keys": ["rated1", "ready1", "applied1", "ghost"]}))
    ag.tick()
    assert env.spawned[0].args[env.spawned[0].args.index("-Job") + 1] == "rated1"
    env.spawned[0].code = 0
    ag.tick()
    status, result, _ = env.store.finished[1]
    assert status == "done"
    assert {s["job_key"] for s in result["skipped"]} == {"ready1", "applied1", "ghost"}


def test_tailor_all_ineligible_fails(env):
    ag = env.make()
    env.store.queue.append(cmd(1, "tailor", {"job_keys": ["applied1", "ready1"]}))
    ag.tick()
    assert env.spawned == [] and env.store.finished[1][0] == "failed"
    assert "applied1" in env.store.finished[1][2]


# Payload rules themselves are tested against the real SQL in tests/test_agent_sql.py; only what the agent
# checks on top of that (non-object payloads, wrong types, key shape) is repeated here.
BAD = [
    ("apply", [1]), ("apply", None), ("apply", {"n": True}), ("apply", {"n": 1, "job_keys": [1]}),
    ("apply", {"n": 1, "job_keys": ["a" * 301]}), ("apply", {"n": 1, "job_keys": ["-x"]}),
    ("pause", {"hours": True}),
]


@pytest.mark.parametrize(("kind", "payload"), BAD)
def test_bad_payloads_fail_without_starting_anything(env, kind, payload):
    with pytest.raises(Refused):
        validate(kind, payload)
    ag = env.make()
    ag.dispatch(cmd(1, kind, payload))
    assert env.spawned == [] and env.store.finished[1][0] == "failed" and ag.pause.on_calls == []


def test_validate_normalises():
    assert validate("apply", {"n": 10}) == {"n": 10, "job_keys": [], "dry": False}
    assert validate("tailor", {"job_keys": ["a", "a"]}) == {"job_keys": ["a"], "force": False}
    assert validate("pause", {"hours": None}) == {"hours": None}
    assert validate("pause", {"hours": 0.5}) == {"hours": 0.5}
    assert validate("tailor", {"job_keys": ["u:https://x.io/a-b_c.d?f=g~h+i%20/j"]})


# ── tracking, cancel, finish ─────────────────────────────────────────────────

@pytest.mark.parametrize(("code", "status", "error"), [(0, "done", ""), (1, "failed", "exit 1"),
                                                       (10, "failed", "exit 10")])
def test_exit_codes(env, code, status, error):
    ag = env.make()
    env.store.queue.append(cmd(6, "apply", {"n": 1, "job_keys": ["ready1"]}))
    ag.tick()
    assert 6 not in env.store.finished
    env.spawned[0].code = code
    ag.tick()
    assert env.store.finished[6][0] == status and env.store.finished[6][2] == error
    assert env.store.closed == [(6, "expired")]
    assert env.docs == [["ready1"]]
    assert env.pushes[-1][0] == f"JobBot: apply {status}"
    assert env.pushes[-1][2] == "https://app.example.com/activity"
    assert not ag.sessions


def test_push_without_app_url_has_no_link(env):
    ag = env.make()
    ag.app_url = ""
    env.store.queue.append(cmd(6, "rate", {"fresh": False}))
    ag.tick()
    env.spawned[0].code = 0
    ag.tick()
    assert env.pushes[-1] == ("JobBot: rate done", "rate finished", None)
    assert env.docs == [None]  # rate: every document


def test_dry_apply_is_marked(env):
    ag = env.make()
    env.store.queue.append(cmd(6, "apply", {"n": 1, "dry": True}))
    ag.tick()
    assert env.store.beats[-1]["running"][0]["dry"] is True
    env.spawned[0].code = 0
    ag.tick()
    assert env.store.finished[6][1]["dry"] is True and "dry run" in env.pushes[-1][1]


def test_cancel_flow(env):
    ag = env.make()
    env.store.queue.append(cmd(20, "apply", {"n": 1}))
    ag.tick()
    proc = env.spawned[0]
    ag.tick()
    assert env.killed == []
    env.store.state[20] = {"status": "running", "cancel_requested": True}

    def kill(pid):
        env.killed.append(pid)
        proc.code = 1

    ag.kill = kill
    ag.tick()
    assert env.killed == [proc.pid]
    assert env.store.finished[20][0] == "cancelled"
    assert env.store.closed == [(20, "expired")]
    assert not ag.sessions
    assert not any(t.endswith("failed") or t.endswith("done") for t, _, _ in env.pushes)


def test_cancel_waits_for_the_process_to_die(env):
    ag = env.make()
    env.store.queue.append(cmd(21, "rate", {"fresh": False}))
    ag.tick()
    env.store.state[21] = {"status": "running", "cancel_requested": True}
    ag.tick()  # kill did not end it yet
    assert env.killed == [env.spawned[0].pid] and 21 not in env.store.finished
    ag.tick()  # no second kill
    assert len(env.killed) == 1
    env.spawned[0].code = 1
    ag.tick()
    assert env.store.finished[21][0] == "cancelled"


def test_missing_command_row_kills_the_session(env):
    ag = env.make()
    env.store.queue.append(cmd(22, "rate", {"fresh": False}))
    ag.tick()
    env.store.state[22] = {"status": "missing", "cancel_requested": False}
    ag.tick()
    assert env.killed == [env.spawned[0].pid]


def test_finishing_failure_does_not_lose_the_loop(env):
    ag = env.make()
    env.store.queue.append(cmd(23, "rate", {"fresh": False}))
    ag.tick()
    env.spawned[0].code = 0
    env.store.finish_command = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db"))
    ag.tick()
    assert not ag.sessions


def test_db_error_in_claim_is_survived(env):
    ag = env.make()
    env.store.fail_claim = True
    assert ag.tick() is False


# ── startup, heartbeat, once ─────────────────────────────────────────────────

def test_start_fails_stale_running_and_closes_their_approvals(env):
    env.store.running = [21, 22]
    ag = env.make()
    ag.start()
    assert [env.store.finished[c][0] for c in (21, 22)] == ["failed", "failed"]
    assert "no longer tracked" in env.store.finished[21][2]
    assert env.store.closed == [(21, "expired"), (22, "expired")]


def test_heartbeat_content_and_cadence(env):
    ag = env.make(paused=True)
    ag.heartbeat()
    beat = env.store.beats[-1]
    assert beat["paused"] is True and beat["paused_until"] is None and beat["running"] == []
    assert beat["host"] == "PC" and beat["version"] == agent.VERSION
    n = len(env.store.beats)
    ag.tick()
    assert len(env.store.beats) == n  # not due
    env.now[0] += agent.HEARTBEAT_S
    ag.tick()
    assert len(env.store.beats) == n + 1
    env.store.queue.append(cmd(1, "tailor", {"job_keys": ["rated1"]}))
    ag.tick()  # a state change beats at once
    run = env.store.beats[-1]["running"]
    assert len(env.store.beats) == n + 2
    assert run == [{"command_id": 1, "kind": "tailor", "started_at": run[0]["started_at"], "job_keys": ["rated1"],
                    "pid": env.spawned[-1].pid, "proc_start": 5000 + env.spawned[-1].pid}]
    assert run[0]["started_at"].endswith("Z")


def test_documents_every_30_minutes(env):
    ag = env.make()
    ag.tick()
    assert env.docs == []
    env.now[0] += agent.DOCS_EVERY_S
    ag.tick()
    assert env.docs == [None]
    ag.tick()
    assert env.docs == [None]


def test_once_exits_when_idle_and_waits_for_a_session(env):
    ag = env.make()
    env.store.queue.append(cmd(1, "rate", {"fresh": False}))
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        if env.spawned:
            env.spawned[0].code = 0

    ag.sleep = sleep
    ag.run(once=True)
    assert env.store.finished[1][0] == "done" and sleeps


def test_once_with_empty_queue_returns(env):
    ag = env.make()
    ag.run(once=True)
    assert env.spawned == []


# ── lock ─────────────────────────────────────────────────────────────────────

def test_lock_acquire_release_and_stale(tmp_path):
    lock = tmp_path / "work" / "agent.lock"
    assert agent.acquire_lock(lock)
    assert lock.read_text().split("|")[0] == str(os.getpid())
    assert agent.acquire_lock(lock)  # our own pid is not a rival
    agent.release_lock(lock)
    assert not lock.exists()
    lock.write_text("99999999|1")  # a pid that does not exist: stale
    assert agent.acquire_lock(lock)


def test_lock_held_by_a_live_process_refuses(tmp_path, monkeypatch):
    from scripts import runlock

    lock = tmp_path / "agent.lock"
    lock.write_text("4242|0")
    monkeypatch.setattr(runlock, "lock_is_live", lambda path=None: True)
    assert agent.acquire_lock(lock) is False
    agent.release_lock(lock)  # not ours: left alone
    assert lock.exists()


def test_main_dry_run_touches_nothing(capsys, monkeypatch):
    monkeypatch.setattr(agent, "acquire_lock", lambda *a: pytest.fail("lock"))
    assert agent.main(["run", "--dry-run", "--once"]) == 0
    assert '"would_run": "agent"' in capsys.readouterr().out


def test_main_second_instance_exits_1(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(agent, "setup_logging", lambda *a: None)
    monkeypatch.setattr(agent, "acquire_lock", lambda *a: False)
    assert agent.main(["run"]) == 1
    assert "already running" in capsys.readouterr().err


def test_status_text_runs(monkeypatch):
    monkeypatch.setenv("JOBBOT_PG_DSN", "")
    monkeypatch.delenv("JOBBOT_APP_URL", raising=False)
    text = agent.status_text()
    assert "agent:" in text and "JOBBOT_PG_DSN not set" in text


# ── PowerShell scripts (text) ────────────────────────────────────────────────

def ps(name):
    return (ROOT / "scripts" / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["apply_session.ps1", "tailor_session.ps1"])
def test_session_scripts_phone_switches(name):
    """Phone-started sessions keep approvals in the chat, answered from the Claude app over Remote Control."""
    text = ps(name)
    assert "[switch]$Phone" in text and "[long]$CommandId" in text
    assert "-Phone needs -CommandId" in text
    assert "$env:JOBBOT_APPROVAL_CHANNEL = " not in text and "scripts.approvals" not in text
    assert "Remove-Item Env:JOBBOT_APPROVAL_CHANNEL" in text
    kind = "apply" if name.startswith("apply") else "tailor"
    assert f'"JobBot {kind} #$CommandId"' in text and "--remote-control $rcName" in text


def test_apply_session_phone_is_supervised():
    text = ps("apply_session.ps1")
    assert 'if ($Phone -and $Unattended) { throw "-Phone is always supervised' in text


def test_install_scripts_text():
    inst, un = ps("install_agent.ps1"), ps("uninstall_agent.ps1")
    assert "JobBot Agent" in inst and "-AtLogOn" in inst and "-RestartCount 3" in inst and "scripts.agent run" in inst
    assert "[switch]$DryRun" in inst and "[switch]$DryRun" in un and "Unregister-ScheduledTask" in un
    assert "-Hidden" in inst and "WorkingDirectory $Repo" in inst


# ── round 1 fixes ────────────────────────────────────────────────────────────

import json  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402


@pytest.mark.parametrize("name", ["apply_session.ps1", "tailor_session.ps1"])
def test_phone_sessions_never_wait_for_enter_and_exit_with_claudes_code(name):
    text = ps(name)
    assert "if (-not $Phone) { Read-Host 'Press Enter to close' }; exit 1 }" in text.split("trap {")[1].splitlines()[0]
    assert "elseif ($code -and -not $Phone)" in text           # interactive keeps its pause
    tail = text[text.index("if ($Phone) {\n    if ($doneMarker)"):]
    assert "Read-Host" not in tail and "exit 0" in tail and "exit [int]$code" in tail


@pytest.mark.skipif(not shutil.which("powershell"), reason="needs Windows PowerShell")
@pytest.mark.parametrize("name", ["apply_session.ps1", "tailor_session.ps1"])
def test_phone_startup_error_exits_nonzero_without_blocking(name):
    args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "scripts" / name), "-Phone"]
    if name == "tailor_session.ps1":
        args += ["-Job", "x"]
    r = subprocess.run(args, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, check=False)
    assert r.returncode == 1  # the trap exits 1 at once (before: Read-Host waits for Enter forever)


@pytest.mark.parametrize("key", ["-Unattended", "-", "--x", ":a", "a b", "a;b"])
def test_job_key_must_start_alphanumeric(key):
    assert not agent.KEY_RE.fullmatch(key)
    with pytest.raises(Refused):
        validate("tailor", {"job_keys": [key]})
    for name in ("apply_session.ps1", "tailor_session.ps1"):
        assert "'^[A-Za-z0-9][A-Za-z0-9:._\\-/%?=~+]{0,299}$'" in ps(name)
    assert agent.KEY_RE.fullmatch("ashby:abc-1") and agent.KEY_RE.fullmatch("9x")


# R1-02: a console that survived an agent restart

def test_state_file_records_pid_and_creation_time(env):
    ag = env.make()
    env.store.queue.append(cmd(5, "apply", {"n": 1, "job_keys": ["ready1"]}))
    ag.tick()
    pid = env.spawned[0].pid
    data = json.loads(env.state.read_text())
    assert data["sessions"] == [{"command_id": 5, "kind": "apply", "started_at": data["sessions"][0]["started_at"],
                                 "job_keys": ["ready1"], "dry": False, "skipped": [], "pid": pid,
                                 "proc_start": 5000 + pid}]
    env.spawned[0].code = 0
    ag.tick()
    assert json.loads(env.state.read_text())["sessions"] == []


def _crashed_agent(env, kind="apply", payload=None):
    ag = env.make()
    env.store.queue.append(cmd(5, kind, payload or {"n": 1, "job_keys": ["ready1"]}))
    ag.tick()
    return env.spawned[0].pid


def test_restart_adopts_a_live_console_and_does_not_fail_it(env):
    pid = _crashed_agent(env)
    env.alive.add(pid)
    ag2 = env.make()  # the agent restarted; its predecessor's console is still alive
    ag2.start()
    assert ag2.busy() and 5 not in env.store.finished
    assert ag2.sessions[5].adopted
    # it is busy: a second session command is not started (it stays queued; pause still works)
    env.store.queue.append(cmd(6, "tailor", {"job_keys": ["rated1"]}))
    ag2.tick()
    assert len(env.spawned) == 1 and [c["id"] for c in env.store.queue] == [6]
    assert env.store.beats[-1]["running"][0]["pid"] == pid
    # the console exits: tracked until then, then finished as usual (pending outcome written, state emptied)
    env.alive.discard(pid)
    ag2._proc_start = lambda p: None
    ag2.tick()
    # R2-02: the exit code of an adopted console is unknown, so it is never recorded as done
    status, result, error = env.store.finished[5]
    assert status == "failed" and result["adopted"] is True
    assert error == "outcome unknown (agent restarted during the session)"
    assert env.pushes[-1][0] == "JobBot: apply ended (outcome unknown)"
    assert (5, "expired") in env.store.closed
    # the freed slot goes to the queued tailor, which is now the only session in the state file
    assert len(env.spawned) == 2 and [x["command_id"] for x in json.loads(env.state.read_text())["sessions"]] == [6]


def test_restart_with_a_reused_pid_is_not_adopted(env):
    pid = _crashed_agent(env)
    ag2 = env.make(proc_start=lambda p: 10**9 if p == pid else None)  # same pid, other creation time
    ag2.start()
    assert not ag2.busy() and env.store.closed == [(5, "expired")]  # normal crash recovery


def test_restart_with_a_dead_console_fails_its_running_command(env):
    _crashed_agent(env)
    ag2 = env.make(proc_start=lambda p: None)
    env.store.state[5] = {"status": "running", "cancel_requested": False}
    ag2.start()
    assert env.store.finished[5][0] == "failed" and (5, "expired") in env.store.closed


def test_dead_session_closes_approvals_even_if_already_finished(env):
    _crashed_agent(env)
    ag2 = env.make(proc_start=lambda p: None)
    env.store.state[5] = {"status": "failed", "cancel_requested": False}
    ag2.start()
    assert 5 not in env.store.finished and env.store.closed == [(5, "expired")]


def test_session_without_a_creation_time_is_never_adopted(env):
    pid = _crashed_agent(env)
    data = json.loads(env.state.read_text())
    data["sessions"][0]["proc_start"] = None
    env.state.write_text(json.dumps(data))
    env.alive.add(pid)
    ag2 = env.make()
    ag2.start()
    assert not ag2.busy() and env.store.finished[5][0] == "failed"


def test_stale_commands_are_failed_even_while_a_session_is_adopted(env):
    pid = _crashed_agent(env)
    env.alive.add(pid)
    env.store.running = [5, 31]  # 5 is the adopted console; 31 is not tracked anywhere
    ag2 = env.make()
    ag2.start()
    assert ag2.sessions[5].adopted and 5 not in env.store.finished
    assert env.store.finished[31][0] == "failed" and env.store.closed == [(31, "expired")]


def test_adopted_session_can_be_cancelled(env):
    pid = _crashed_agent(env)
    env.alive.add(pid)
    ag2 = env.make()
    ag2.start()
    env.store.state[5] = {"status": "running", "cancel_requested": True}
    ag2.tick()
    assert env.killed == [pid]


# R1-10: pause / resume while busy

def test_pause_and_resume_apply_while_a_session_runs(env):
    ag = env.make()
    env.store.queue.append(cmd(1, "apply", {"n": 1, "job_keys": ["ready1"]}))
    ag.tick()
    env.store.queue += [cmd(2, "tailor", {"job_keys": ["rated1"]}), cmd(3, "pause", {"hours": 1}),
                        cmd(4, "resume", {})]
    ag.tick()
    ag.tick()
    assert ag.pause.on_calls == [1] and ag.pause.off_calls == 1
    assert env.store.finished[3][0] == "done" and env.store.finished[4][0] == "done"
    assert [c["id"] for c in env.store.queue] == [2] and len(env.spawned) == 1  # the tailor waits its turn


# R1-10: an unwritten outcome is never lost

def test_failed_finish_is_retried_with_backoff_and_kept_on_disk(env, monkeypatch):
    ag = env.make()
    calls = []
    real = env.store.finish_command

    def flaky(cid, status, *, result=None, error=""):
        calls.append(env.now[0])
        if len(calls) < 3:
            raise RuntimeError("db down")
        real(cid, status, result=result, error=error)

    monkeypatch.setattr(env.store, "finish_command", flaky)
    env.store.queue.append(cmd(7, "rate", {"fresh": False}))
    ag.tick()
    env.spawned[0].code = 0
    ag.tick()                                   # first attempt fails
    assert 7 not in env.store.finished and json.loads(env.state.read_text())["pending"][0]["command_id"] == 7
    ag.tick()                                   # backoff not elapsed: no attempt
    assert len(calls) == 1
    env.now[0] += 10
    ag.tick()                                   # second attempt fails, longer backoff
    env.now[0] += 10
    ag.tick()
    assert env.store.finished[7][0] == "done" and json.loads(env.state.read_text())["pending"] == []


def test_pending_outcome_survives_an_agent_restart(env, monkeypatch):
    ag = env.make()
    real = env.store.finish_command
    monkeypatch.setattr(env.store, "finish_command", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    env.store.queue.append(cmd(7, "rate", {"fresh": False}))
    ag.tick()
    env.spawned[0].code = 1
    ag.tick()
    monkeypatch.setattr(env.store, "finish_command", real)
    ag2 = env.make()
    ag2.start()
    assert env.store.finished[7][0] == "failed" and env.store.finished[7][2] == "exit 1"


def test_heartbeat_failure_is_retried_and_does_not_stop_the_tick(env, monkeypatch):
    ag = env.make()
    n = {"fail": 2}
    real = env.store.heartbeat

    def flaky(agent_id, **kw):
        if n["fail"]:
            n["fail"] -= 1
            raise RuntimeError("db down")
        real(agent_id, **kw)

    monkeypatch.setattr(env.store, "heartbeat", flaky)
    env.store.queue.append(cmd(1, "pause", {"hours": 1}))
    ag.tick()                                  # claim works, heartbeat fails
    assert ag.pause.on_calls == [1]
    ag.tick()                                  # backoff
    env.now[0] += 5
    ag.tick()
    env.now[0] += 5
    ag.tick()
    assert env.store.beats


# R1-08: the documents sync is a subprocess outside the tick

class FakeDocsProc:
    def __init__(self, args, **kw):
        self.args, self.kw, self.code, self.pid = args, kw, None, 4242

    def poll(self):
        return self.code


def test_documents_sync_runs_as_one_subprocess_at_a_time(env):
    procs = []

    def popen(args, **kw):
        procs.append(FakeDocsProc(args, **kw))
        return procs[-1]

    ag = Agent(store=env.store, agent_id="PC", root=ROOT, popen=env.spawned.append, kill=env.killed.append,
               clock=lambda: env.now[0], sleep=lambda s: None, push=lambda *a: None, rows=lambda: ROWS,
               pause=FakePause(), runlock=FakeLock(), claude_path=CLAUDE, powershell=PS, state_path=env.state,
               proc_start=lambda p: None, claim_instant=lambda a: None, docs_popen=popen)
    env.now[0] += agent.DOCS_EVERY_S
    ag.tick()
    assert len(procs) == 1 and procs[0].args[1:] == ["-m", "scripts.docs_sync", "--all"]
    ag.sync_docs(["ready1", "bad key", "-x"])      # while one runs: remembered, not started
    ag.tick()
    assert len(procs) == 1
    procs[0].code = 0
    ag.tick()                                      # finished: the pending request starts
    assert len(procs) == 2 and procs[1].args[1:] == ["-m", "scripts.docs_sync", "--keys=ready1"]
    # a hung one is killed after its timeout
    env.now[0] += agent.DOCS_TIMEOUT_S + 1
    ag.tick()
    assert env.killed == [4242]


def test_documents_sync_never_runs_in_the_tick(env, monkeypatch):
    from scripts import docs_sync

    monkeypatch.setattr(docs_sync, "sync", lambda *a, **k: pytest.fail("sync ran inside the agent process"))
    ag = Agent(store=env.store, agent_id="PC", root=ROOT, popen=env.spawned.append, kill=env.killed.append,
               clock=lambda: env.now[0], sleep=lambda s: None, push=lambda *a: None, rows=lambda: ROWS,
               pause=FakePause(), runlock=FakeLock(), claude_path=CLAUDE, powershell=PS, state_path=env.state,
               proc_start=lambda p: None, claim_instant=lambda a: None, docs_popen=lambda a, **k: FakeDocsProc(a))
    env.now[0] += agent.DOCS_EVERY_S
    ag.tick()


@pytest.mark.pg
def test_claim_instant_takes_only_pause_resume_against_postgres(pg_db, monkeypatch):  # also skips >24 h old
    import psycopg
    from pgutil import add_auth_user, agent_dsn
    from test_agent_sql import commit_as, queue  # noqa: F401

    from jobbot.store import pg

    owner = add_auth_user(pg_db, "i@example.com")
    with psycopg.connect(pg_db, autocommit=True) as c:
        for kind, payload in (("rate", {}), ("resume", {}), ("pause", {"hours": 1})):
            c.execute("insert into public.commands (user_id, kind, payload) values (%s, %s, %s::jsonb)",
                      (owner, kind, json.dumps(payload)))
        c.execute("insert into public.commands (user_id, kind, payload, created_at) "
                  "values (%s, 'pause', '{\"hours\": 2}'::jsonb, now() - interval '25 hours')", (owner,))
    monkeypatch.setenv("JOBBOT_PG_DSN", agent_dsn(pg_db, owner))
    try:
        first, second = agent._claim_instant("PC"), agent._claim_instant("PC")
        assert (first["kind"], second["kind"]) == ("resume", "pause") and agent._claim_instant("PC") is None
        with psycopg.connect(pg_db) as c:
            assert c.execute("select status from public.commands where kind = 'rate'").fetchone()[0] == "queued"
    finally:
        pg.close_all()
