"""
Weekly: grow data/ats_boards.csv from the posting URLs in the list sources (Simplify, speedyapply,
zapply), verify new boards, and re-check the existing ones.

    python -m scripts.harvest_boards [--dry-run] [--limit N]
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobbot import boards  # noqa: E402
from jobbot.runlog import RunLog  # noqa: E402
from jobbot.sources import simplify, speedyapply, zapply  # noqa: E402

LISTS = {"simplify": simplify, "speedyapply": speedyapply, "zapply": zapply}
SLUG_ATS = {"greenhouse", "lever", "ashby", "smartrecruiters", "workable"}
MAX_WORKERS = 16


def board_from_job(job: dict) -> dict | None:
    """The board a list row points at (from url_direct/url, else zapply's decoded ats+board)."""
    for field in ("url_direct", "url"):
        b = boards.board_from_url(job.get(field) or "")
        if b:
            return b
    if job.get("ats") in SLUG_ATS and job.get("board"):
        return {"ats": job["ats"], "slug_or_tenant": job["board"], "site": ""}
    return None


def collect(log: RunLog, lists: dict | None = None) -> dict[tuple, dict]:
    """Unique candidate boards across the list sources: key -> new_row."""
    found: dict[tuple, dict] = {}
    for name, mod in (lists or LISTS).items():
        try:
            jobs = mod.fetch(log)
        except Exception as e:  # noqa: BLE001 - one list being down must not stop the harvest
            log.error(f"{name}: {e}")
            continue
        for j in jobs:
            b = board_from_job(j)
            if not b:
                continue
            row = boards.new_row(j.get("company") or "", b["ats"], b["slug_or_tenant"], b["site"], name)
            found.setdefault(boards.key(row), row)
    return found


def _check(row: dict) -> bool:
    try:
        return boards.verify(row)
    except Exception:  # noqa: BLE001
        return False


def run(dry_run: bool = False, limit: int | None = None, lists: dict | None = None, today=None) -> dict:
    today = today or date.today()
    log = RunLog("harvest", "weekly")
    rows = boards.load_all()
    existing = {boards.key(r) for r in rows}
    found = collect(log, lists)
    seen = Counter(k[0] for k in found)
    candidates = [r for k, r in found.items() if k not in existing]
    if limit is not None:
        candidates = candidates[:limit]
    print(f"harvest: {len(found)} boards seen, {len(candidates)} new to verify, "
          f"{len(rows)} existing to re-check", flush=True)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        new_ok = list(ex.map(_check, candidates))
        old_ok = list(ex.map(_check, rows))

    stats = {a: Counter() for a in set(seen) | {r["ats"] for r in rows}}
    for ats, n in seen.items():
        stats[ats]["seen"] = n
    for cand, ok in zip(candidates, new_ok, strict=True):
        stats[cand["ats"]]["new"] += 1
        stats[cand["ats"]]["verified" if ok else "failed"] += 1
        if ok:
            boards.record_check(cand, True, today)
            boards.upsert(rows, cand)
    for row, ok in zip(rows[:len(old_ok)], old_ok, strict=True):
        boards.record_check(row, ok, today)
        stats[row["ats"]]["rechecked_ok" if ok else "rechecked_failed"] += 1

    print(f"{'ats':16}{'seen':>6}{'new':>6}{'verified':>10}{'failed':>8}{'recheck_ok':>12}{'recheck_fail':>14}")
    for ats in sorted(stats):
        s = stats[ats]
        print(f"{ats:16}{s['seen']:>6}{s['new']:>6}{s['verified']:>10}{s['failed']:>8}"
              f"{s['rechecked_ok']:>12}{s['rechecked_failed']:>14}")
    active = Counter(r["ats"] for r in rows if r["active"] == "1")
    print(f"active boards: {sum(active.values())} {dict(sorted(active.items()))}", flush=True)
    if dry_run:
        print("dry run: nothing written", flush=True)
    else:
        boards.save_all(rows)
        print("wrote data/ats_boards.csv", flush=True)
    return {"rows": rows, "stats": stats, "errors": log.errors}


def main(argv: list[str] | None = None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="print counts, write nothing")
    ap.add_argument("--limit", type=int, help="verify at most N new boards")
    args = ap.parse_args(argv)
    t0 = time.monotonic()
    run(dry_run=args.dry_run, limit=args.limit)
    print(f"done in {time.monotonic() - t0:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
