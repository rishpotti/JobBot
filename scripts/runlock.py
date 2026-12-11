"""The one-run-at-a-time lock shared by run_rating.ps1, run_contacts.ps1 and the dashboard (work/rating.lock).

    python -m scripts.runlock status [--dry-run]

The lock file holds `PID|StartFileTimeUtc` (the holder's process id and its start time as a Windows FILETIME). It is
live only when a process with that PID exists AND started at that time, so a killed run (which never reaches its
`finally`) or a reused PID leaves a stale lock that is ignored and replaced.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK_FILE = ROOT / "work" / "rating.lock"
START_TOLERANCE = 20_000_000  # 2 seconds in FILETIME ticks (100 ns)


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


def main(argv: list[str] | None = None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    cmd = (argv if argv is not None else sys.argv[1:])[:1]
    if cmd != ["status"]:
        print("usage: python -m scripts.runlock status [--dry-run]", file=sys.stderr)
        return 2
    live = lock_is_live()
    print("live" if live else "free")
    return 0


if __name__ == "__main__":
    sys.exit(main())
