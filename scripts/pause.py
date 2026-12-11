"""Pause switch for the scheduled runs (rating, fresh rating, contacts).

    python -m scripts.pause on [--hours N] [--now]   # pause (optionally auto-expire); --now also stops a running task
    python -m scripts.pause off
    python -m scripts.pause status                   # prints "paused until ..." / "paused" / "running"; exit 0
    python -m scripts.pause check                    # exit 10 when paused, 0 otherwise (used by the .ps1 runners)

The flag is the file work/PAUSE (git-ignored). Its content is an ISO time the pause ends, or empty for "until off".
The runners check it before each rating chunk, so a running chunk finishes first unless --now stops the task.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAUSE_FILE = ROOT / "work" / "PAUSE"
TASKS = ("JobBot Rating", "JobBot Fresh Rating", "JobBot Contacts")
PAUSED_EXIT = 10


def _now() -> datetime:
    return datetime.now().astimezone()


def state(path: Path | None = None, now: datetime | None = None) -> tuple[bool, datetime | None]:
    """(paused, until). An expired pause file is removed and reported as not paused."""
    path = path or PAUSE_FILE

    if not path.exists():
        return False, None
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return True, None
    try:
        until = datetime.fromisoformat(raw)
    except ValueError:
        return True, None  # unreadable content: stay paused until "off"
    if until.tzinfo is None:
        until = until.astimezone()
    if (now or _now()) >= until:
        path.unlink(missing_ok=True)
        return False, None
    return True, until


def pause_on(hours: float | None = None, path: Path | None = None, now: datetime | None = None) -> datetime | None:
    path = path or PAUSE_FILE
    if hours is not None and hours <= 0:
        raise ValueError("--hours must be positive")
    path.parent.mkdir(parents=True, exist_ok=True)
    until = (now or _now()) + timedelta(hours=hours) if hours else None
    path.write_text(until.isoformat(timespec="minutes") if until else "", encoding="utf-8")
    return until


def pause_off(path: Path | None = None) -> None:
    path = path or PAUSE_FILE
    path.unlink(missing_ok=True)


def describe(path: Path | None = None, now: datetime | None = None) -> str:
    path = path or PAUSE_FILE
    paused, until = state(path, now)
    if not paused:
        return "running"
    return f"paused until {until.strftime('%Y-%m-%d %H:%M')}" if until else "paused (until 'pause off')"


def stop_tasks() -> list[str]:
    """Stops any running JobBot scheduled task (Windows only). The chunk in progress is lost; rated rows are kept."""
    if sys.platform != "win32":
        return []
    stopped = []
    for name in TASKS:
        res = subprocess.run(["powershell", "-NoProfile", "-Command",
                              f"$t = Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue; "
                              "if ($t -and $t.State -eq 'Running') "
                              "{ Stop-ScheduledTask -TaskName $t.TaskName; 'stopped' }"],
                             capture_output=True, text=True, timeout=60)
        if "stopped" in res.stdout:
            stopped.append(name)
    return stopped


def main(argv: list[str] | None = None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    p = argparse.ArgumentParser(prog="python -m scripts.pause", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    on = sub.add_parser("on", help="pause scheduled runs")
    on.add_argument("--hours", type=float, default=None, help="auto-resume after N hours")
    on.add_argument("--now", action="store_true", help="also stop a JobBot task that is running right now")
    on.add_argument("--dry-run", action="store_true")
    off = sub.add_parser("off", help="resume scheduled runs")
    off.add_argument("--dry-run", action="store_true")
    for name in ("status", "check"):
        sub.add_parser(name).add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)

    if a.cmd == "on":
        if a.dry_run:
            extra = (f" for {a.hours}h" if a.hours else "") + (" and stop running tasks" if a.now else "")
            print(f"[dry-run] would pause{extra}")
            return 0
        try:
            pause_on(a.hours)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        print(describe())
        if a.now:
            stopped = stop_tasks()
            print("stopped: " + (", ".join(stopped) if stopped else "nothing was running"))
        return 0
    if a.cmd == "off":
        if not a.dry_run:
            pause_off()
        print(("[dry-run] " if a.dry_run else "") + "running")
        return 0
    if a.cmd == "status":
        print(describe())
        return 0
    paused, _ = state()
    print(describe())
    return PAUSED_EXIT if paused else 0


if __name__ == "__main__":
    sys.exit(main())
