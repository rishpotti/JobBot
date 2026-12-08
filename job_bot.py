"""JobBot CLI. See README.md. Example: python job_bot.py --mode boards --slot 1 --dry-run"""

from __future__ import annotations

import argparse
import sys

from jobbot import config, pipeline


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="JobBot scraper")
    p.add_argument("--mode", default="all", help="ats|boards|lists|all|digest (comma list allowed)")
    p.add_argument("--slot", default="all", help="jobspy keyword third: 1|2|3|all")
    p.add_argument("--ats", help="with --mode ats: only these ATS, comma list "
                   "(greenhouse,lever,ashby,workday,smartrecruiters,workable)")
    p.add_argument("--dry-run", action="store_true", help="run everything but write nothing")
    p.add_argument("--email", action="store_true", help="email this run's new rows after writing")
    p.add_argument("--save-raw", metavar="PATH", help="pickle the raw job list after scraping")
    p.add_argument("--load-raw", metavar="PATH", help="load a pickled raw list instead of scraping")
    args = p.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):   # emoji in log lines break cp1252 consoles
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    config.load_env()
    try:
        modes = pipeline.parse_modes(args.mode)
        ats = pipeline.parse_ats_filter(args.ats)
    except ValueError as e:
        p.error(str(e))
    print("---------- JOB BOT STARTING ----------", flush=True)
    return pipeline.run(modes, slot=args.slot, dry_run=args.dry_run, email=args.email,
                        save_raw=args.save_raw, load_raw=args.load_raw, ats=ats)


if __name__ == "__main__":
    sys.exit(main())
