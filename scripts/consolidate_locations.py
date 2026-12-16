"""One-off: fold Jobs-tab rows that are the same role (same company + normalized title) in several places into one.

    python -m scripts.consolidate_locations            # prints the groups, writes nothing (default)
    python -m scripts.consolidate_locations --apply    # writes

Both modes refuse to run while a scheduled run holds work/rating.lock.

Per group the keeper is the most advanced row (applied > applying > manual > ready > needs_human > rated > new >
skip/expired; ties: highest priority, then fit_score, then oldest scraped_at, then first row). Its location gets all
the group's locations. Every other row becomes `skip` with `dup-of:<keeper job_key>` appended to apply_notes. Rows
are never deleted, and applied/applying rows are never changed unless they are the keeper (then only their location).
"""

from __future__ import annotations

import argparse
import sys

from jobbot import dedup
from jobbot import jobqueue as q

STATUS_RANK = {"applied": 0, "applying": 1, "manual": 2, "ready": 3, "needs_human": 4, "rated": 5, "new": 6,
               "": 6, "skip": 7, "expired": 7}
PROTECTED = ("applied", "applying")


def _status(row: dict) -> str:
    return str(row.get("status") or "").strip().lower()


def _sort_key(row: dict):
    pri = q.num(row.get("priority"))
    fit = q.num(row.get("fit_score"))
    return (STATUS_RANK.get(_status(row), 6), -(pri if pri is not None else -1.0),
            -(fit if fit is not None else -1.0), str(row.get("scraped_at") or "9999"), row["_row"])


def find_groups(rows: list[dict], matcher) -> list[list[dict]]:
    """Groups of 2+ rows sharing company + normalized title, each sorted best-first (keeper at index 0)."""
    buckets: dict[tuple, list[dict]] = {}
    for r in rows:
        key = dedup.title_key(r, matcher)
        if key[0] and key[1]:
            buckets.setdefault(key, []).append(r)
    return [sorted(g, key=_sort_key) for g in buckets.values() if len(g) > 1]


def plan(rows: list[dict], matcher) -> list[dict]:
    out = []
    for g in find_groups(rows, matcher):
        keeper, rest = g[0], g[1:]
        merged = dedup.merge_locations(keeper.get("location"), *(r.get("location") for r in rest))
        out.append({"keeper": keeper, "location": merged,
                    "skip": [r for r in rest if _status(r) not in PROTECTED and _status(r) not in ("skip", "expired")],
                    "left_alone": [r for r in rest if _status(r) in PROTECTED]})
    return out


def run(sh, matcher, apply: bool) -> int:
    jobs = q.need_tab(sh, "Jobs")
    for col in ("location", "status", "apply_notes"):
        if col not in jobs.index:
            raise SystemExit(f"error: Jobs tab has no {col!r} column")
    groups = plan(jobs.rows, matcher)
    n_skip = 0
    for g in groups:
        k = g["keeper"]
        print(f"{k['company']} | {k['title']}: keep {k['job_key']} (row {k['_row']}, {_status(k) or 'new'}) "
              f"location -> {g['location']!r}")
        for r in g["skip"]:
            print(f"    skip row {r['_row']} {r['job_key']} ({_status(r) or 'new'}, {r.get('location', '')!r})")
        for r in g["left_alone"]:
            print(f"    leave row {r['_row']} {r['job_key']} ({_status(r)}; applied/applying rows are never touched)")
        n_skip += len(g["skip"])
        if not apply:
            continue
        if g["location"] != str(k.get("location") or ""):
            jobs.set(k, "location", g["location"])
        for r in g["skip"]:
            note = f"dup-of:{k['job_key']}"
            old = str(r.get("apply_notes") or "").strip()
            jobs.set(r, "status", "skip")
            jobs.set(r, "apply_notes", f"{old} | {note}" if old else note)
    writes = jobs.flush(dry_run=not apply)
    print(f"{len(groups)} duplicate group(s), {n_skip} row(s) to mark skip; "
          + (f"{writes} cell write(s) done." if apply else "dry run, nothing written (pass --apply to write)."))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="write the changes (default: print the groups only)")
    p.add_argument("--dry-run", action="store_true", help="print the groups only (the default; wins over --apply)")
    return p


def main(argv: list[str] | None = None, sh=None, matcher=None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    args = build_parser().parse_args(argv)
    apply = args.apply and not args.dry_run
    from scripts import runlock

    if runlock.lock_is_live():
        print("error: a scheduled run holds work/rating.lock (python -m scripts.runlock status says live); "
              "refusing to run. Try again when it is free.", file=sys.stderr)
        return 3
    if sh is None:
        from jobbot import config
        from jobbot.sinks.sheet import open_sheet

        config.load_env()
        sh = open_sheet()
    if matcher is None:
        from jobbot.companies import get_matcher

        matcher = get_matcher()
    return run(sh, matcher, apply)


if __name__ == "__main__":
    sys.exit(main())
