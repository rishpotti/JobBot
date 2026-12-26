"""Copies the targets the web app needs (the section thresholds) from candidate/targets.yaml into user_settings.

    python -m scripts.sync_settings [--dry-run]

Uses the agent connection (JOBBOT_PG_DSN), so it writes the owner's row. Keys already in `user_settings.targets` that
are not synced here are kept. `jobs_board.section` reads `top_fit_min` from this row; `timezone` (only when set in
targets.yaml) decides the date of the `manual-apply:` note.
"""

from __future__ import annotations

import argparse
import json
import sys

KEYS = ("top_fit_min", "min_fit_ready", "min_fit_tailor")
OPTIONAL_KEYS = ("timezone",)  # synced only when non-empty

UPSERT = ("insert into public.user_settings (targets) values (%s::jsonb) on conflict (user_id) do update "
          "set targets = public.user_settings.targets || excluded.targets returning targets")


def subset(targets: dict) -> dict:
    out = {k: targets[k] for k in KEYS if k in targets}
    out.update({k: targets[k] for k in OPTIONAL_KEYS if targets.get(k)})
    return out


def sync(targets: dict, dry_run: bool = False) -> dict:
    """The subset written (or that would be). Raises ValueError on an unusable value."""
    from jobbot.store import pg

    want = subset(targets)
    for k in KEYS:
        v = want.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError(f"targets.{k} must be a number, got {v!r}")
    if not dry_run:
        pg._run(UPSERT, (json.dumps(want),))
    return want


def main(argv: list[str] | None = None) -> int:
    from jobbot import config

    config.utf8_stdio()
    p = argparse.ArgumentParser(prog="sync_settings", description=__doc__)
    p.add_argument("--dry-run", action="store_true", help="print what would be written; write nothing")
    args = p.parse_args(argv)
    config.load_env()
    try:
        from jobbot import jobqueue

        want = sync(jobqueue.get_targets(), args.dry_run)
    except (ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(("would sync (dry run, nothing written): " if args.dry_run else "synced: ") + json.dumps(want))
    return 0


if __name__ == "__main__":
    sys.exit(main())
