"""The one-run-at-a-time lock shared by run_rating.ps1, run_contacts.ps1 and the dashboard (work/rating.lock).

    python -m scripts.runlock status [--dry-run]
    python -m scripts.runlock lease-take [--holder H] [--minutes N]     # exit 0 held / not needed, 11 busy
    python -m scripts.runlock lease-release [--holder H]

The lock file holds `PID|StartFileTimeUtc` (the holder's process id and its start time as a Windows FILETIME). It is
live only when a process with that PID exists AND started at that time, so a killed run (which never reaches its
`finally`) or a reused PID leaves a stale lock that is ignored and replaced.
"""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK_FILE = ROOT / "work" / "rating.lock"
START_TOLERANCE = 20_000_000  # 2 seconds in FILETIME ticks (100 ns)

# Phase 3c: with the Jobs backend in Postgres, the rating lock is paired with a database lease so that GitHub Actions
# maintenance (scripts.maintenance) and the laptop never write Jobs at the same time. Sheet backend: no lease at all.
LEASE_NAME = "jobs-writer"
LEASE_MINUTES = 150          # the laptop: longer than one rating chunk (a single claude -p call, where the Jobs writes
                             # happen), renewed at each chunk start; a crashed run frees it in <= 2.5 h (P3C-R2-02)
LEASE_BUSY_EXIT = 11


def process_start(pid: int) -> int | None:
    """Start time of process `pid` as a FILETIME (100 ns ticks since 1601 UTC); None when it does not exist.
    Off Windows there is no FILETIME: returns 0 for a live PID, None otherwise."""
    if pid <= 0:
        return None
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except OSError:
            return None
        return 0
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = wintypes.HANDLE
    handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not k32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel),
                                   ctypes.byref(user)):
            return None
        if exited.dwLowDateTime or exited.dwHighDateTime:
            return None  # already finished (a handle can outlive the process)
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        k32.CloseHandle(handle)


def parse_lock(text: str) -> tuple[int, int | None]:
    """(pid, start filetime) from `PID|START`; a bare `PID` (an old lock) has no start time."""
    first = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    pid_s, _, start_s = first.partition("|")
    try:
        pid = int(pid_s.strip())
    except ValueError:
        return 0, None
    try:
        return pid, int(start_s.strip())
    except ValueError:
        return pid, None


def lock_is_live(path: Path | None = None) -> bool:
    """True when the lock file names a running process with the recorded start time. A lock without a start time
    (written by an older script) counts as live only while its PID exists."""
    path = Path(path or LOCK_FILE)
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return False
    pid, start = parse_lock(text)
    actual = process_start(pid)
    if actual is None:
        return False
    return start is None or abs(actual - start) <= START_TOLERANCE


def lease_enabled() -> bool:
    """True when the Jobs backend is Postgres (the only backend with a shared lease)."""
    from jobbot.store.jobs_schema import jobs_backend

    try:
        return jobs_backend() == "pg"
    except ValueError:
        return False


def laptop_holder(pid: int | None = None) -> str:
    return f"laptop:{socket.gethostname()}:{pid if pid is not None else os.getpid()}"


def take_lease(holder: str, minutes: int = LEASE_MINUTES, name: str = LEASE_NAME, run=None) -> bool:
    """True when `holder` now holds the lease (free, expired or already its own: then it is extended). `run` is the
    SQL runner (tests); default the Postgres store's."""
    if run is None:
        from jobbot.store import pg

        run = pg._run
    rows = run("select jobbot_private.take_lease(%s, %s, %s) as ok", (name, holder, int(minutes)))
    return bool(rows and rows[0]["ok"])


def release_lease(holder: str, name: str = LEASE_NAME, run=None) -> None:
    """Releases the lease when `holder` holds it; never raises (a lease that is not released expires on its own)."""
    if run is None:
        from jobbot.store import pg

        run = pg._run
    try:
        run("select jobbot_private.release_lease(%s, %s)", (name, holder))
    except Exception as exc:  # noqa: BLE001
        print(f"warning: could not release lease {name}: {type(exc).__name__}", file=sys.stderr)


def _lease_cli(cmd: str, argv: list[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog=f"runlock {cmd}")
    ap.add_argument("--holder", default="", help="default laptop:<host>:<this pid>; run_rating.ps1 passes its own pid")
    ap.add_argument("--minutes", type=int, default=LEASE_MINUTES)
    ap.add_argument("--dry-run", action="store_true", help="report only; touch nothing")
    args = ap.parse_args(argv)
    holder = args.holder or laptop_holder()
    from jobbot import config

    config.load_env()   # JOBBOT_STORE_JOBS may live only in .env: load it before deciding whether a lease applies
    if not lease_enabled():
        print("lease not needed (Jobs backend is not Postgres)")
        return 0
    if args.dry_run:
        print(f"would {cmd} {LEASE_NAME} as {holder}")
        return 0
    if cmd == "lease-release":
        release_lease(holder)
        print(f"released {LEASE_NAME}")
        return 0
    try:
        got = take_lease(holder, args.minutes)
    except Exception as exc:  # noqa: BLE001 - a database outage must not stop the laptop's runs
        print(f"warning: lease unavailable ({type(exc).__name__}); continuing without it")
        return 0
    if not got:
        print(f"busy: {LEASE_NAME} is held by Actions maintenance or another writer")
        return LEASE_BUSY_EXIT
    print(f"took {LEASE_NAME} as {holder}")
    return 0


def main(argv: list[str] | None = None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    argv = list(argv if argv is not None else sys.argv[1:])
    cmd = argv[:1]
    if cmd in (["lease-take"], ["lease-release"]):
        return _lease_cli(cmd[0], argv[1:])
    if cmd != ["status"]:
        print("usage: python -m scripts.runlock status|lease-take|lease-release [--holder H] [--dry-run]",
              file=sys.stderr)
        return 2
    live = lock_is_live()
    print("live" if live else "free")
    return 0


if __name__ == "__main__":
    sys.exit(main())
