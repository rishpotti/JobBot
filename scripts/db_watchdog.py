"""Database watchdog: notices a stalled Supabase database and restarts it, without the user.

    python -m scripts.db_watchdog [--dry-run] [--no-restart]

Runs every 15 minutes in GitHub Actions (db_watchdog.yml). It probes the database the way the scheduled jobs reach
it (the scraper login, through the pooler) with `select 1`. Only when every probe fails (3 probes, 60 s apart), which
rules out a short blip that the jobs' own connect retries ride out, does it act:

1. Restarts the project through the Supabase Management API (`POST /v1/projects/{ref}/restart`), using the secret
   SUPABASE_ACCESS_TOKEN: a scoped personal access token limited to this project and "Project settings: read and
   write". Without the token it only reports.
2. Waits up to 12 minutes for the probe to pass again.
3. Re-runs Backup and Sheet mirror when their latest run failed (GITHUB_TOKEN, `actions: write`).

At most one restart per RESTART_COOLDOWN_H: each restart leaves a `db-watchdog-restart` artifact, and a newer one
means a second stall is reported instead of restarted again (a restart that does not hold needs a person).
Exit 0 when the database is healthy and nothing was done; exit 1 after any restart (the red run makes GitHub send its
failure email, so the user hears about it) and when the database stays down. No secret is ever printed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

API = "https://api.supabase.com/v1"
PROBES = 3
PROBE_GAP_S = 60
SLOW_S = 10.0                  # a `select 1` slower than this counts as a failed probe
RECOVER_WAIT_S = 12 * 60
RECOVER_GAP_S = 30
RESTART_COOLDOWN_H = 6
MARKER_ARTIFACT = "db-watchdog-restart"
MARKER_FILE = Path("work/db-watchdog-restart.txt")
RERUN_WORKFLOWS = ("backup.yml", "sheet_mirror.yml")

_sleep = time.sleep
_now = lambda: datetime.now(UTC)  # noqa: E731


def say(msg: str) -> None:
    print(msg, flush=True)


def scrub(text: str, *secrets: str) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def project_ref(supabase_url: str) -> str:
    m = re.match(r"^https://([a-z0-9]{20})\.supabase\.co/?$", (supabase_url or "").strip())
    if not m:
        raise ValueError("SUPABASE_URL is not a https://<project-ref>.supabase.co address")
    return m.group(1)


# ── probing ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def probe(dsn: str) -> tuple[bool, str]:
    """One `select 1` through the pooler. (ok, short reason)."""
    import psycopg

    t = time.monotonic()
    try:
        with psycopg.connect(dsn, connect_timeout=15, application_name="jobbot-watchdog") as conn:
            conn.execute("set statement_timeout = '10s'")
            conn.execute("select 1").fetchone()
    except Exception as e:  # noqa: BLE001 - any failure is a failed probe
        first = (str(e).strip().splitlines() or [""])[0]
        return False, f"{type(e).__name__}: {scrub(first, dsn)[:160]}"
    took = time.monotonic() - t
    if took > SLOW_S:
        return False, f"select 1 took {took:.1f}s"
    return True, f"select 1 in {took:.1f}s"


def stalled(dsn: str, probes: int = PROBES, gap: float = PROBE_GAP_S, check=probe) -> tuple[bool, list[str]]:
    """True only when every probe fails; stops at the first success."""
    notes = []
    for i in range(probes):
        ok, why = check(dsn)
        notes.append(f"probe {i + 1}: {'ok' if ok else 'FAILED'} ({why})")
        say(notes[-1])
        if ok:
            return False, notes
        if i < probes - 1:
            _sleep(gap)
    return True, notes


# ── HTTP (Supabase Management API, GitHub API) ───────────────────────────────────────────────────────────────────────

def _http(method: str, url: str, token: str, body: dict | None = None, timeout: float = 30) -> tuple[int, object]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": "jobbot-watchdog",
        **({"Content-Type": "application/json"} if data is not None else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        try:  # the API's own error message (never holds the token), for the log
            detail = json.loads(e.read() or b"{}")
        except (ValueError, OSError):
            detail = {}
        msg = detail.get("message") if isinstance(detail, dict) else None
        return e.code, {"message": scrub(str(msg), token)[:200]} if msg else {}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return 0, {"error": type(e).__name__}


def api_health(ref: str, token: str, http=_http) -> tuple[int, str]:
    """Supabase's own view of the database, for the log only (the decision is the probe's). (HTTP code, text)."""
    code, body = http("GET", f"{API}/projects/{ref}/health?services=db", token)
    if code != 200 or not isinstance(body, list):
        msg = body.get("message") if isinstance(body, dict) else None
        return code, f"health endpoint answered {code}" + (f": {msg}" if msg else "")
    return code, ", ".join(f"{s.get('name')}={s.get('status')}" for s in body if isinstance(s, dict))


def restart(ref: str, token: str, http=_http) -> tuple[bool, str]:
    code, body = http("POST", f"{API}/projects/{ref}/restart", token, body={})
    hints = {401: "token rejected", 403: "token lacks Project settings write on this project", 429: "rate limited"}
    msg = body.get("message") if isinstance(body, dict) else None
    return code in (200, 201), (f"restart answered {code}" + (f" ({hints[code]})" if code in hints else "")
                                + (f": {msg}" if msg else ""))


def last_restart(repo: str, gh_token: str, http=_http) -> datetime | None:
    """Newest unexpired restart marker artifact, or None."""
    code, body = http("GET", f"https://api.github.com/repos/{repo}/actions/artifacts?name={MARKER_ARTIFACT}&per_page=20",
                      gh_token)
    if code != 200 or not isinstance(body, dict):
        raise RuntimeError(f"cannot list artifacts ({code}); refusing to restart without the cooldown check")
    stamps = [datetime.fromisoformat(a["created_at"].replace("Z", "+00:00"))
              for a in body.get("artifacts", []) if not a.get("expired")]
    return max(stamps) if stamps else None


def rerun_failed(repo: str, gh_token: str, ref_name: str = "main", http=_http) -> list[str]:
    """Dispatches each RERUN_WORKFLOWS whose latest run failed. Returns what was dispatched."""
    done = []
    for wf in RERUN_WORKFLOWS:
        base = f"https://api.github.com/repos/{repo}/actions/workflows/{wf}"
        code, body = http("GET", f"{base}/runs?per_page=1", gh_token)
        runs = body.get("workflow_runs", []) if code == 200 and isinstance(body, dict) else []
        if not runs or runs[0].get("conclusion") != "failure":
            continue
        code, _ = http("POST", f"{base}/dispatches", gh_token, body={"ref": ref_name})
        say(f"re-run {wf}: {'dispatched' if code == 204 else f'dispatch answered {code}'}")
        if code == 204:
            done.append(wf)
    return done


def token_check(env: dict, http=_http) -> int:
    """Dry run on a healthy database: proves the Management API token works (read-only health call, no restart)."""
    token = env.get("SUPABASE_ACCESS_TOKEN", "")
    if not token:
        say("SUPABASE_ACCESS_TOKEN is not set: a stall would be reported, not restarted")
        return 0
    try:
        ref = project_ref(env.get("SUPABASE_URL", ""))
    except ValueError as e:
        say(f"::error::{e}")
        return 1
    code, health = api_health(ref, token, http)
    say(f"Supabase health (token check): {health}")
    if code in (0, 401, 403):
        say("::error::the Management API token did not work (or the API was unreachable); a stall could not be "
            "restarted")
        return 1
    if code != 200:
        say(f"::warning::the token was accepted but the health call answered {code}")
    return 0


# ── main flow ────────────────────────────────────────────────────────────────────────────────────────────────────────

def run(env: dict, dry_run: bool = False, no_restart: bool = False, check=probe, http=_http) -> int:
    dsn = env.get("JOBBOT_PG_DSN", "")
    if not dsn:
        say("::error::JOBBOT_PG_DSN is not set")
        return 2
    is_stalled, _ = stalled(dsn, check=check)
    if not is_stalled:
        say("database healthy")
        if dry_run:
            return token_check(env, http)
        return 0

    token, gh_token = env.get("SUPABASE_ACCESS_TOKEN", ""), env.get("GITHUB_TOKEN", "")
    repo = env.get("GITHUB_REPOSITORY", "")
    try:
        ref = project_ref(env.get("SUPABASE_URL", ""))
    except ValueError as e:
        say(f"::error::database stalled; cannot restart: {e}")
        return 1
    if token:
        say(f"Supabase health: {api_health(ref, token, http)[1]}")
    if no_restart or not token:
        say("::error::database stalled (every probe failed); not restarting: "
            + ("--no-restart" if no_restart else "SUPABASE_ACCESS_TOKEN is not set"))
        return 1
    if not (gh_token and repo):
        say("::error::database stalled; GITHUB_TOKEN/GITHUB_REPOSITORY missing, so the cooldown cannot be checked")
        return 1
    try:
        prev = last_restart(repo, gh_token, http)
    except RuntimeError as e:
        say(f"::error::database stalled; {e}")
        return 1
    if prev and _now() - prev < timedelta(hours=RESTART_COOLDOWN_H):
        say(f"::error::database stalled again after the watchdog restarted it at {prev:%Y-%m-%d %H:%M} UTC; "
            f"not restarting twice within {RESTART_COOLDOWN_H} h: it needs a look (Supabase dashboard, memory/swap)")
        return 1
    if dry_run:
        say(f"dry run: would restart project {ref}, wait up to {RECOVER_WAIT_S // 60} min, re-run failed "
            + ", ".join(RERUN_WORKFLOWS))
        return 1

    ok, why = restart(ref, token, http)
    say(why)
    if not ok:
        say(f"::error::database stalled and the restart failed: {why}")
        return 1
    MARKER_FILE.parent.mkdir(parents=True, exist_ok=True)
    MARKER_FILE.write_text(f"restarted {_now().isoformat()}\n", encoding="utf-8")

    deadline = time.monotonic() + RECOVER_WAIT_S
    while True:
        _sleep(RECOVER_GAP_S)
        healthy, detail = check(dsn)
        say(f"after restart: {'ok' if healthy else 'not yet'} ({detail})")
        if healthy:
            break
        if time.monotonic() >= deadline:
            say(f"::error::restarted the database but it is still down after {RECOVER_WAIT_S // 60} min: needs a look")
            return 1
    rerun = rerun_failed(repo, gh_token, env.get("GITHUB_REF_NAME") or "main", http)
    say("::error::the database had stalled; the watchdog restarted it and it is healthy again"
        + (f"; re-ran {', '.join(rerun)}" if rerun else "") + ". Nothing to do unless this keeps happening.")
    return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="scripts.db_watchdog", description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="probe and decide, never restart or re-run")
    ap.add_argument("--no-restart", action="store_true", help="detect and report only")
    args = ap.parse_args(argv)
    from jobbot import config

    config.load_env()
    return run(dict(os.environ), dry_run=args.dry_run, no_restart=args.no_restart)


if __name__ == "__main__":
    sys.exit(main())
