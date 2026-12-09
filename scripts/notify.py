"""
Phone push for hot jobs through ntfy.sh. Only company, title and fit score are sent (plus the job URL as the tap
target): never the description or any candidate data. The topic is a secret read from env NTFY_TOPIC (.env) and is
never logged or committed.

    python -m scripts.notify test
    python -m scripts.notify hot [--dry-run]     push each hot row not yet notified, then stamp hot_notified
"""

from __future__ import annotations

import argparse
import logging
import sys
import urllib.error
import urllib.request
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobbot import config  # noqa: E402
from jobbot import jobqueue as q  # noqa: E402

log = logging.getLogger("jobbot.notify")
NTFY_BASE = "https://ntfy.sh/"
TIMEOUT = 10


def _ascii_header(value: str) -> str:
    """HTTP headers are latin-1; keep them plain ASCII so a stray character never breaks a push."""
    return value.encode("ascii", "ignore").decode().replace("\r", " ").replace("\n", " ").strip()


def push(title: str, message: str, url: str | None = None, dry_run: bool = False) -> bool:
    """Posts one notification. True when sent (or when dry_run); False when skipped or failed. Never raises."""
    topic = config.env("NTFY_TOPIC")
    if not topic:
        log.warning("NTFY_TOPIC is not set; skipping push")
        return False
    if dry_run:
        print(f"[dry-run] would push: {title} | {message}" + (f" | {url}" if url else ""))
        return True
    headers = {"Title": _ascii_header(title), "Priority": "high", "Tags": "briefcase"}
    if url:
        headers["Click"] = url
    req = urllib.request.Request(NTFY_BASE + topic, data=message.encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return 200 <= getattr(resp, "status", 200) < 300
    except (urllib.error.URLError, OSError, ValueError) as exc:
        # never include the request URL: it holds the topic
        log.warning("ntfy push failed: %s", type(exc).__name__)
        return False


def hot_message(row: dict) -> tuple[str, str]:
    fit = row.get("fit_score")
    fit_txt = f"{float(fit):g}" if q.num(fit) is not None else "?"
    return "Hot job", f"{row.get('company', '')} \u2014 {row.get('title', '')} (fit {fit_txt})"


def notify_hot(sh, dry_run: bool = False) -> dict:
    rows = [r for r in q.hot_rows(sh) if not str(r.get("hot_notified", "")).strip()]
    sent: list[str] = []
    for r in rows:
        title, message = hot_message(r)
        if push(title, message, r.get("url") or None, dry_run):
            sent.append(r["job_key"])
    if sent and not dry_run:
        q.mark_notified(sh, sent, False)
    return {"hot_pending": len(rows), "pushed": len(sent), "dry_run": dry_run}


def main(argv: list[str] | None = None, sh=None) -> int:
    p = argparse.ArgumentParser(prog="notify", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("test")
    sp = sub.add_parser("hot")
    sp.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    config.load_env()
    if args.cmd == "test":
        ok = push("JobBot test", "Test push from JobBot (no job data)")
        print("sent" if ok else "not sent (see warning above)")
        return 0
    if not config.env("NTFY_TOPIC"):
        log.warning("NTFY_TOPIC is not set; nothing to do")
        return 0
    try:
        if sh is None:
            from jobbot.sinks.sheet import ensure_tabs, open_sheet

            sh = open_sheet()
            if not args.dry_run:
                ensure_tabs(sh)  # adds the hot / hot_notified columns if the Sheet predates them
        res = notify_hot(sh, args.dry_run)
    except Exception as exc:  # noqa: BLE001 - a push problem must never fail the rating run
        log.warning("notify hot failed: %s", type(exc).__name__)
        return 0
    print(f"{'[dry-run] ' if args.dry_run else ''}hot rows pending {res['hot_pending']}; pushed {res['pushed']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
