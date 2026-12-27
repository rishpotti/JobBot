"""The laptop agent: runs the commands the web app queues (apply / tailor / rate sessions, pause, resume).

    python -m scripts.agent run [--once] [--poll 5] [--dry-run]
    python -m scripts.agent status

One instance (work/agent.lock). Every 30 s and on every change it writes a heartbeat (paused state, running
sessions); every `--poll` seconds it claims the oldest queued command, re-validates the payload (it is data from the
database, never trusted), and starts the same Claude Code session the dashboard starts: an argument list for
PowerShell (never a shell string), in a new console. A running session is tracked until it exits or the app asks to
cancel it (the process tree is killed). Approvals of a finished session are closed, its documents are synced, and an
ntfy push says how it went. Only the laptop's own rules apply: paused, a live rating run, or another session running
refuse a command (the same checks as scripts/dashboard.py).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK_FILE = ROOT / "work" / "agent.lock"
LOG_FILE = ROOT / "logs" / "agent.log"
VERSION = "1"
HEARTBEAT_S = 30
DOCS_EVERY_S = 30 * 60
DOCS_TIMEOUT_S = 15 * 60       # one documents-sync subprocess may run this long, then it is killed
FINISH_RETRY_MAX_S = 300      # backoff cap for an unwritten finished outcome / heartbeat
INSTANT_KINDS = ("pause", "resume")  # claimed and applied even while a session runs
KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._\-/%?=~+]{0,299}")  # never a leading "-" (it would parse as a parameter)
KINDS = ("apply", "tailor", "rate", "pause", "resume")
SESSION_KINDS = ("apply", "tailor", "rate")  # one at a time
log = logging.getLogger("jobbot.agent")


class Refused(Exception):
    """The command cannot run (bad payload, paused, busy, ineligible). The text goes to the command's error."""


@dataclass
class Session:
    command_id: int
    kind: str
    proc: object
    started_at: str
    job_keys: list[str]
    dry: bool = False
    skipped: list[dict] = field(default_factory=list)
    cancelled: bool = False
    ctime: int | None = None   # process creation time (FILETIME); with the pid it identifies the console
    adopted: bool = False


class Adopted:
    """Stands in for the Popen of a session console started by a previous agent process (poll() is None while alive)."""

    def __init__(self, pid: int, ctime: int | None, alive):
        self.pid, self.ctime, self._alive = pid, ctime, alive

    def poll(self):
        # the exit code of a console we did not start is unknown; -1 is never recorded as success (see close())
        return None if self._alive(self.pid, self.ctime) else -1


def utc_iso(ts: datetime | None = None) -> str:
    return (ts or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _taskkill(pid: int) -> None:
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))], capture_output=True, check=False)  # noqa: S603,S607


def _peek_alive(pid: int, ctime: int | None, proc_start=None) -> bool:
    """True when `pid` is alive and (when a creation time was recorded) is still the same process (not a reused pid)."""
    from scripts import runlock

    start = (proc_start or runlock.process_start)(int(pid))
    if start is None:
        return False
    if not ctime:
        return True
    return abs(start - int(ctime)) <= runlock.START_TOLERANCE


def _running_ids(agent_id: str) -> list[int]:
    """The ids of this agent's `running` commands (read before they are failed, so their approvals can be closed)."""
    from jobbot.store import pg

    return [int(r["id"]) for r in pg._run("select id from public.commands where agent_id = %s and status = 'running' "
                                          "order by id", (agent_id,))]


def _claim_instant(agent_id: str) -> dict | None:
    """Claims the oldest queued pause/resume command younger than 24 h (older ones are left for claim_next_command,
    which expires them). Kind-filtered, so a session command is never touched; used only while a session runs."""
    from jobbot.store import pg, remote

    rows = pg._run("with c as (select id from public.commands where status = 'queued' and kind = any(%s) "
                   "and created_at > now() - interval '24 hours' "
                   "order by created_at, id for update skip locked limit 1) "
                   "update public.commands m set status = 'running', picked_at = now(), agent_id = %s "
                   "from c where m.id = c.id returning m.*", (list(INSTANT_KINDS), agent_id))
    return remote._clean(rows[0]) if rows else None


def setup_logging(path: Path = LOG_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


# ── single instance ──────────────────────────────────────────────────────────

def acquire_lock(path: Path = LOCK_FILE) -> bool:
    """False when another live agent holds the lock; a stale lock (its pid is gone) is replaced."""
    from scripts import runlock

    path = Path(path)
    if path.exists() and runlock.lock_is_live(path):
        pid, _ = runlock.parse_lock(path.read_text(encoding="utf-8-sig", errors="replace"))
        if pid != os.getpid():
            return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{os.getpid()}|{runlock.process_start(os.getpid()) or 0}", encoding="utf-8")
    return True


def release_lock(path: Path = LOCK_FILE) -> None:
    from scripts import runlock

    with contextlib.suppress(OSError):
        pid, _ = runlock.parse_lock(Path(path).read_text(encoding="utf-8-sig", errors="replace"))
        if pid == os.getpid():
            Path(path).unlink()


# ── validation ───────────────────────────────────────────────────────────────

def _keys(payload: dict, limit: int, required: bool) -> list[str]:
    keys = payload.get("job_keys", [])
    if not isinstance(keys, list) or not all(isinstance(k, str) and KEY_RE.fullmatch(k) for k in keys):
        raise Refused("job_keys must be a list of job keys")
    keys = list(dict.fromkeys(keys))
    if len(keys) > limit or (required and not keys):
        raise Refused(f"give {1 if required else 0} to {limit} job keys")
    return keys


def _only(payload, allowed: set[str]) -> dict:
    if not isinstance(payload, dict) or set(payload) - allowed:
        raise Refused("unexpected payload")
    return payload


def validate(kind: str, payload) -> dict:
    """Normalised payload for `kind`, or Refused. Mirrors queue_command in the database."""
    if kind not in KINDS:
        raise Refused(f"unknown command kind {kind!r}")
    if kind == "apply":
        p = _only(payload, {"n", "job_keys", "dry"})
        n, dry = p.get("n"), p.get("dry", False)
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 10:
            raise Refused("n must be an integer from 1 to 10")
        if not isinstance(dry, bool):
            raise Refused("dry must be true or false")
        keys = _keys(p, 10, False)
        if n < len(keys):
            raise Refused("n is smaller than the number of job_keys")
        return {"n": n, "job_keys": keys, "dry": dry}
    if kind == "tailor":
        p = _only(payload, {"job_keys", "force"})
        force = p.get("force", False)
        if not isinstance(force, bool):
            raise Refused("force must be true or false")
        return {"job_keys": _keys(p, 25, True), "force": force}
    if kind == "rate":
        p = _only(payload, {"fresh"})
        if not isinstance(p.get("fresh", False), bool):
            raise Refused("fresh must be true or false")
        return {"fresh": p.get("fresh", False)}
    if kind == "pause":
        p = _only(payload, {"hours"})
        h = p.get("hours")
        if h is not None and (isinstance(h, bool) or not isinstance(h, (int, float)) or not 0.5 <= h <= 168):
            raise Refused("hours must be 0.5 to 168 or null")
        return {"hours": h}
    _only(payload, set())
    return {}


# ── the agent ────────────────────────────────────────────────────────────────

class Agent:
    """Everything with a side effect outside the database is injectable (tests never start a process or push)."""

    def __init__(self, *, store=None, agent_id: str | None = None, root: Path = ROOT, popen=subprocess.Popen,
                 kill=_taskkill, clock=time.monotonic, sleep=time.sleep, push=None, rows=None, docs=None,
                 pause=None, runlock=None, claude_path: str | None = None, powershell: str | None = None,
                 app_url: str | None = None, poll: float = 5.0, host: str | None = None,
                 state_path: Path | None = None, proc_start=None, claim_instant=None, docs_popen=None,
                 running_ids=None):
        if store is None:
            from jobbot.store import remote as store
        if pause is None:
            from scripts import pause
        if runlock is None:
            from scripts import runlock
        self.store, self.pause, self.runlock = store, pause, runlock
        self.agent_id = agent_id or socket.gethostname()
        self.host = host or socket.gethostname()
        self.root, self.popen, self.kill, self.clock, self.sleep = root, popen, kill, clock, sleep
        self._push, self._rows, self._docs = push, rows, docs
        self.claude = claude_path if claude_path is not None else shutil.which("claude")
        self.powershell = powershell or shutil.which("powershell") or "powershell.exe"
        self.app_url = app_url if app_url is not None else os.environ.get("JOBBOT_APP_URL", "").strip()
        self.poll = poll
        self.sessions: dict[int, Session] = {}
        self._beat_at = -1e9
        self._docs_at = self.clock()
        self._dirty = True
        self.state_path = Path(state_path) if state_path else root / "work" / "agent_state.json"
        self._proc_start = proc_start
        self._claim_instant = claim_instant or _claim_instant
        self._running_ids = running_ids or _running_ids
        self._docs_popen = docs_popen or subprocess.Popen
        self.pending: list[dict] = []          # finished outcomes not yet written to the database
        self._beat_retry_at, self._beat_fails = -1e9, 0
        self._docs_proc, self._docs_started, self._docs_want = None, 0.0, False  # want: False | None (all) | set

    # -- helpers
    def rows(self) -> dict[str, dict]:
        if self._rows is not None:
            data = self._rows()
        else:
            from scripts.docs_sync import load_rows

            data = load_rows()
        return {str(r.get("job_key", "")): r for r in data}

    def push(self, title: str, message: str) -> None:
        url = self.app_url.rstrip("/") + "/activity" if self.app_url else None
        try:
            if self._push is not None:
                self._push(title, message, url)
            else:
                from scripts import notify

                notify.push(title, message, url)
        except Exception:  # noqa: BLE001 - a push never breaks the loop
            log.warning("push failed", exc_info=True)

    def sync_docs(self, keys: list[str] | None) -> None:
        """Asks for a documents sync. With no injected `docs` it runs as `python -m scripts.docs_sync` in a subprocess,
        never in the tick: at most one at a time, requests made meanwhile are merged and started when it ends."""
        if self._docs is not None:
            try:
                self._docs(keys)
            except Exception:  # noqa: BLE001
                log.warning("documents sync failed", exc_info=True)
            return
        if keys is None or self._docs_want is None:
            self._docs_want = None
        else:
            self._docs_want = (self._docs_want or set()) | {k for k in keys if KEY_RE.fullmatch(k)}
        self.pump_docs()

    def pump_docs(self) -> None:
        proc = self._docs_proc
        if proc is not None:
            code = proc.poll()
            if code is None:
                if self.clock() - self._docs_started > DOCS_TIMEOUT_S:
                    log.warning("documents sync timed out; killing it")
                    with contextlib.suppress(Exception):
                        self.kill(proc.pid)
                return
            log.info("documents sync finished (exit %s)", code)
            self._docs_proc = None
        want = self._docs_want
        if want is False or (isinstance(want, set) and not want):
            self._docs_want = False
            return
        self._docs_want = False
        scope = ["--all"] if want is None else ["--keys=" + ",".join(sorted(want))]
        args = [sys.executable, "-m", "scripts.docs_sync", *scope]
        try:
            self._docs_proc = self._docs_popen(args, cwd=str(self.root), stdin=subprocess.DEVNULL,
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))  # noqa: S603
            self._docs_started = self.clock()
        except Exception:  # noqa: BLE001
            log.warning("could not start the documents sync", exc_info=True)

    def running_entries(self) -> list[dict]:
        return [{"command_id": s.command_id, "kind": s.kind, "started_at": s.started_at, "job_keys": s.job_keys,
                 "pid": getattr(s.proc, "pid", None), "proc_start": s.ctime,
                 **({"dry": True} if s.dry else {})} for s in self.sessions.values()]

    def heartbeat(self) -> None:
        paused, until = self.pause.state()
        self.store.heartbeat(self.agent_id, version=VERSION, host=self.host, paused=paused,
                             paused_until=utc_iso(until.astimezone(UTC)) if until else None,
                             running=self.running_entries(), info={"pid": os.getpid()})
        self._beat_at, self._dirty = self.clock(), False

    def beat_if_due(self) -> None:
        """Heartbeat when changed or every HEARTBEAT_S; a failure is retried with backoff and never stops the tick."""
        now = self.clock()
        if not (self._dirty or now - self._beat_at >= HEARTBEAT_S) or now < self._beat_retry_at:
            return
        try:
            self.heartbeat()
            self._beat_fails = 0
        except Exception:  # noqa: BLE001
            self._beat_fails += 1
            self._beat_retry_at = now + min(FINISH_RETRY_MAX_S, 2 ** self._beat_fails)
            log.warning("heartbeat failed (retry in %ss)", min(FINISH_RETRY_MAX_S, 2 ** self._beat_fails),
                        exc_info=True)

    # -- local state (work/agent_state.json): live session consoles and unwritten outcomes
    def _alive(self, pid: int, ctime: int | None) -> bool:
        return _peek_alive(pid, ctime, self._proc_start)

    def _start_time(self, pid: int) -> int | None:
        from scripts import runlock

        try:
            return (self._proc_start or runlock.process_start)(int(pid))
        except Exception:  # noqa: BLE001
            return None

    def save_state(self) -> None:
        data = {"sessions": [{"command_id": s.command_id, "kind": s.kind, "started_at": s.started_at,
                              "job_keys": s.job_keys, "dry": s.dry, "skipped": s.skipped,
                              "pid": getattr(s.proc, "pid", None), "proc_start": s.ctime}
                             for s in self.sessions.values()],
                "pending": [{k: p[k] for k in ("command_id", "status", "result", "error")} for p in self.pending]}
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except OSError:
            log.warning("could not write %s", self.state_path, exc_info=True)

    def load_state(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def busy(self) -> bool:
        return bool(self.sessions)

    # -- command handling
    def _command_line(self, script: str, *extra: str) -> list[str]:
        args = [self.powershell, "-ExecutionPolicy", "Bypass", "-File", str(self.root / "scripts" / script), *extra]
        if self.claude:
            args += ["-ClaudePath", self.claude]
        return args

    def build(self, kind: str, p: dict, command_id: int) -> tuple[list[str], list[str], list[dict]]:
        """(argument list, job keys, skipped) for a session command after the laptop's own checks."""
        from scripts import dashboard

        if self.pause.state()[0] and kind in ("apply", "rate"):
            raise Refused(f"JobBot is {self.pause.describe()}; resume it first")
        if self.runlock.lock_is_live():
            raise Refused("a rating or contacts run is active right now")
        if self.busy():
            raise Refused("another session started by the agent is still running")
        if kind == "rate":
            return self._command_line("run_rating.ps1", *(["-Fresh"] if p["fresh"] else [])), [], []
        keys, skipped = p["job_keys"], []
        if keys:
            owned = self.store.owned_job_keys(keys)
            rows = self.rows()
        if kind == "apply":
            # Like tailor: jobs the laptop refuses are skipped with a reason and the rest go ahead. The web app cannot
            # see the private referral list, so a Select-mode batch may include a referral company (P3B-R2-04).
            picked = []
            for k in keys:
                row = rows.get(k)
                if k not in owned or row is None:
                    skipped.append({"job_key": k, "reason": "not one of your open jobs"})
                elif not dashboard.pickable(row):
                    status = str(row.get("status", "")).strip().lower() or "unknown"
                    why = "only ready or manual rows, not a referral company or an Indeed link"
                    skipped.append({"job_key": k, "reason": f"status {status!r}: {why}"})
                else:
                    picked.append(k)
            if keys and not picked:
                raise Refused("no eligible job: " + "; ".join(f"{s['job_key']}: {s['reason']}" for s in skipped)[:600])
            n = max(1, p["n"] - len(skipped))
            args = self._command_line("apply_session.ps1", "-Phone", "-CommandId", str(command_id), "-N", str(n),
                                      *(["-Job", ",".join(picked)] if picked else []), *(["-Dry"] if p["dry"] else []))
            return args, picked, skipped
        eligible, rebuild = [], False
        for k in keys:
            row = rows.get(k)
            if k not in owned or row is None:
                skipped.append({"job_key": k, "reason": "not found"})
            elif dashboard.tailorable(row):
                eligible.append(k)
            elif p["force"] and dashboard.retailorable(row):
                eligible.append(k)
                rebuild = True
            else:
                skipped.append({"job_key": k, "reason": "status " + (str(row.get("status", "")).strip() or "?")
                                + (" (no resume to rebuild)" if p["force"] else ", already has a resume")})
        if not eligible:
            raise Refused("no eligible job: " + "; ".join(f"{s['job_key']}: {s['reason']}" for s in skipped)[:600])
        args = self._command_line("tailor_session.ps1", "-Phone", "-CommandId", str(command_id),
                                  "-Job", ",".join(eligible), *(["-Force"] if rebuild else []))
        return args, eligible, skipped

    def finish(self, command_id: int, status: str, *, result: dict | None = None, error: str = "") -> None:
        """Records the outcome locally first, then writes it; a failed write is retried with backoff (flush_pending)
        until it succeeds, across agent restarts too (work/agent_state.json). An outcome is never dropped."""
        self.pending.append({"command_id": int(command_id), "status": status, "result": result, "error": error,
                             "attempts": 0, "next_at": 0.0})
        self.save_state()
        self.flush_pending()

    def flush_pending(self) -> None:
        if not self.pending:
            return
        now, changed = self.clock(), False
        for p in list(self.pending):
            if p["next_at"] > now:
                continue
            try:
                self.store.finish_command(p["command_id"], p["status"], result=p["result"], error=p["error"])
            except Exception:  # noqa: BLE001
                p["attempts"] += 1
                p["next_at"] = now + min(FINISH_RETRY_MAX_S, 2 ** p["attempts"])
                log.warning("could not finish command %s (attempt %d); retrying", p["command_id"], p["attempts"],
                            exc_info=p["attempts"] == 1)
                continue
            self.pending.remove(p)
            changed = True
        if changed:
            self.save_state()

    def dispatch(self, cmd: dict) -> None:
        cid, kind = int(cmd["id"]), str(cmd.get("kind", ""))
        try:
            p = validate(kind, cmd.get("payload"))
            if kind == "pause":
                until = self.pause.pause_on(p["hours"])
                self.finish(cid, "done", result={"until": utc_iso(until.astimezone(UTC)) if until else None})
                self._dirty = True
                return
            if kind == "resume":
                self.pause.pause_off()
                self.finish(cid, "done", result={})
                self._dirty = True
                return
            args, keys, skipped = self.build(kind, p, cid)
            flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10)
            proc = self.popen(args, cwd=str(self.root), creationflags=flags)  # noqa: S603 - fixed argument list
        except Refused as exc:
            log.info("command %s (%s) refused: %s", cid, kind, exc)
            self.finish(cid, "failed", error=str(exc))
            self.push(f"JobBot: {kind} failed", str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("command %s (%s) could not start", cid, kind, exc_info=True)
            self.finish(cid, "failed", error=f"could not start: {exc}"[:300])
            self.push(f"JobBot: {kind} failed", "could not start")
            return
        dry = bool(p.get("dry"))
        self.sessions[cid] = Session(cid, kind, proc, utc_iso(), keys, dry, skipped,
                                     ctime=self._start_time(getattr(proc, "pid", 0)))
        self.save_state()
        log.info("command %s: started %s%s for %d job(s)", cid, kind, " (DRY RUN)" if dry else "", len(keys))
        self._dirty = True

    def track(self) -> None:
        for cid, s in list(self.sessions.items()):
            code = s.proc.poll()
            if code is None and not s.cancelled:
                try:
                    st = self.store.command_state(cid)
                except Exception:  # noqa: BLE001 - a network blip: check again next tick
                    log.warning("command_state failed", exc_info=True)
                    continue
                if st["cancel_requested"] or st["status"] == "missing":
                    s.cancelled = True
                    log.info("command %s: cancel requested", cid)
                    with contextlib.suppress(Exception):
                        self.kill(s.proc.pid)
                    code = s.proc.poll()
                    if code is None:
                        continue  # the process is going down; the next tick picks up its exit
            if code is None:
                continue
            del self.sessions[cid]
            self._dirty = True
            self.close(s, code)  # records the outcome (pending + state) before the session leaves the state file

    def close(self, s: Session, code: int) -> None:
        with contextlib.suppress(Exception):
            self.store.close_approvals(s.command_id, "expired")
        label = f"{s.kind}{' (dry run)' if s.dry else ''}"
        result = {"job_keys": s.job_keys, **({"skipped": s.skipped} if s.skipped else {}),
                  **({"dry": True} if s.dry else {}), **({"adopted": True} if s.adopted else {})}
        if s.cancelled:
            self.finish(s.command_id, "cancelled", result=result)
            log.info("command %s: cancelled", s.command_id)
        elif s.adopted and isinstance(s.proc, Adopted):
            self.finish(s.command_id, "failed", result=result,
                        error="outcome unknown (agent restarted during the session)")
            self.push(f"JobBot: {s.kind} ended (outcome unknown)", f"{label} ended while the agent was restarting")
        elif code == 0:
            self.finish(s.command_id, "done", result=result)
            note = f", {len(s.skipped)} skipped" if s.skipped else ""
            self.push(f"JobBot: {s.kind} done", f"{label} finished{note}")
        else:
            self.finish(s.command_id, "failed", result=result, error=f"exit {code}")
            self.push(f"JobBot: {s.kind} failed", f"{label} exit {code}")
        self.sync_docs(s.job_keys or None if s.kind != "rate" else None)

    # -- loop
    def start(self) -> None:
        """Re-adopts a session console of a previous agent process that is still alive (same pid and creation time),
        retries outcomes that were never written, then fails what is left of this agent's `running` commands (not the
        adopted ones). Every ended command gets its approvals closed. A recorded session without a creation time is
        never adopted (a reused pid could not be told apart)."""
        state = self.load_state()
        for p in state.get("pending", []):
            if isinstance(p, dict) and isinstance(p.get("command_id"), int) and p.get("status"):
                self.pending.append({"command_id": p["command_id"], "status": p["status"], "result": p.get("result"),
                                     "error": str(p.get("error", "")), "attempts": 0, "next_at": 0.0})
        dead = []
        for e in state.get("sessions", []):
            try:
                cid, pid = int(e["command_id"]), int(e["pid"])
            except (KeyError, TypeError, ValueError):
                continue
            if e.get("proc_start") and self._alive(pid, e.get("proc_start")):
                proc = Adopted(pid, e.get("proc_start"), self._alive)
                self.sessions[cid] = Session(cid, str(e.get("kind", "")), proc,
                                             str(e.get("started_at", utc_iso())), list(e.get("job_keys", [])),
                                             bool(e.get("dry")), list(e.get("skipped", [])), ctime=e.get("proc_start"),
                                             adopted=True)
                log.info("command %s: adopted the session console still running (pid %s)", cid, pid)
            else:
                dead.append(cid)
        for cid in dead:
            self._close_approvals(cid)
            try:
                if self.store.command_state(cid)["status"] == "running":
                    self.finish(cid, "failed", error="the session ended while the agent was not running")
            except Exception:  # noqa: BLE001
                log.warning("could not check command %s", cid, exc_info=True)
        self.flush_pending()
        self.save_state()
        try:
            stale = [c for c in self._running_ids(self.agent_id) if c not in self.sessions]
        except Exception:  # noqa: BLE001
            log.warning("could not list this agent's running commands", exc_info=True)
            stale = []
        for cid in stale:  # close approvals first (voids unused goes), then fail; adopted sessions are left alone
            self._close_approvals(cid)
            self.finish(cid, "failed", error="the agent restarted; the session is no longer tracked")
        if stale:
            log.info("marked %d stale running command(s) failed", len(stale))
        if self.sessions:
            log.info("%d adopted session(s) kept", len(self.sessions))

    def _close_approvals(self, command_id: int) -> None:
        with contextlib.suppress(Exception):
            self.store.close_approvals(command_id, "expired")

    def tick(self) -> bool:
        """One pass; True when a command was claimed."""
        claimed = False
        try:
            self.flush_pending()
            self.track()
            # Idle: the oldest queued command. Busy: only pause/resume (instant, spawn nothing), kind-filtered.
            cmd = self.store.claim_next_command(self.agent_id) if not self.busy() \
                else self._claim_instant(self.agent_id)
            if cmd:
                claimed = True
                self.dispatch(cmd)
            self.beat_if_due()
            self.pump_docs()
            if self.clock() - self._docs_at >= DOCS_EVERY_S:
                self._docs_at = self.clock()
                self.sync_docs(None)
        except Exception:  # noqa: BLE001 - keep the loop alive through a dropped connection
            log.warning("tick failed", exc_info=True)
        return claimed

    def run(self, once: bool = False) -> None:
        self.start()
        self.heartbeat()
        while True:
            claimed = self.tick()
            if once and not claimed and not self.busy() and not self.pending:
                return
            self.sleep(self.poll)


# ── CLI ──────────────────────────────────────────────────────────────────────

def status_text() -> str:
    from scripts import pause, runlock

    live = LOCK_FILE.exists() and runlock.lock_is_live(LOCK_FILE)
    pid = runlock.parse_lock(LOCK_FILE.read_text(encoding="utf-8-sig", errors="replace"))[0] if live else None
    lines = [f"agent: {'running (pid ' + str(pid) + ')' if live else 'not running'}",
             f"agent id: {socket.gethostname()}", f"jobbot: {pause.describe()}",
             f"rating run: {'live' if runlock.lock_is_live() else 'free'}",
             f"database: {'configured' if os.environ.get('JOBBOT_PG_DSN', '').strip() else 'JOBBOT_PG_DSN not set'}",
             f"app url: {os.environ.get('JOBBOT_APP_URL', '').strip() or '(not set; pushes carry no link)'}"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    from jobbot import config

    config.utf8_stdio()
    ap = argparse.ArgumentParser(prog="scripts.agent", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run the agent")
    r.add_argument("--once", action="store_true", help="handle what is queued (and wait for it), then exit")
    r.add_argument("--poll", type=float, default=5.0, help="seconds between queue polls (default 5)")
    r.add_argument("--dry-run", action="store_true", help="print what would run; no lock, no database, no process")
    sub.add_parser("status", help="show whether the agent is running")
    args = ap.parse_args(argv)
    config.load_env()
    if args.cmd == "status":
        print(status_text())
        return 0
    if args.poll < 0.5:
        print("--poll must be at least 0.5 seconds", file=sys.stderr)
        return 2
    if args.dry_run:
        print(json.dumps({"would_run": "agent", "agent_id": socket.gethostname(), "poll_s": args.poll,
                          "once": args.once, "lock": str(LOCK_FILE), "heartbeat_s": HEARTBEAT_S,
                          "documents_every_s": DOCS_EVERY_S}))
        return 0
    setup_logging()
    if not acquire_lock():
        print("another agent is already running (work/agent.lock)", file=sys.stderr)
        return 1
    try:
        Agent(poll=args.poll).run(once=args.once)
    except KeyboardInterrupt:
        pass
    except RuntimeError as exc:  # no JOBBOT_PG_DSN
        log.error("%s", exc)
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        release_lock()
    return 0


if __name__ == "__main__":
    sys.exit(main())
