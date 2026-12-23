"""
Deterministic Sheet operations between pipeline stages. Every subcommand takes --dry-run.

    python -m scripts.sheet export-new --max 60
    python -m scripts.sheet export-new --fresh-hours 24     (only rows posted in the last 24h; fresh_max_per_run cap)
    python -m scripts.sheet export-tailor-backlog --max 25 [--hot-only] [--no-stale] [--job-key KEY ... [--force]]
                                                            [--out work/backlog.jsonl]
    python -m scripts.sheet resume-check JOB_KEY            (exit 5: resume older than the resume sources)
                                                            (rated rows that never got a resume)
    python -m scripts.sheet hot --json [--all]              (hot rows not yet applied)
    python -m scripts.sheet import-ratings work/ratings.jsonl
    python -m scripts.sheet claim [--ats workday] [--job-key KEY] [--exclude KEY ...] [--out PATH]
                                  [--skip-without-account]
    python -m scripts.sheet alive JOB_KEY                   (exit 4: posting closed, row now expired)
    python -m scripts.sheet release JOB_KEY [--note "..."]
    python -m scripts.sheet finish JOB_KEY --status applied --confirmation "..." [--force]
    python -m scripts.sheet mark-applied JOB_KEY            (an application the user did by hand)
    python -m scripts.sheet not-interested JOB_KEY
    python -m scripts.sheet add-question JOB_KEY --question "..." --type text
    python -m scripts.sheet bank-sync | expire | reclaim | reserve-manual | archive
    python -m scripts.sheet reprioritize                    (recompute priority: recency decays daily)
    python -m scripts.sheet outreach-export | outreach-import FILE | followups
    python -m scripts.sheet outreach-mark JOB_KEY NAME [--gmail-draft-id ID] [--followup-draft-id ID]
                                       [--status S] [--sent-on DATE]
    python -m scripts.sheet log-run --mode rating --status ok|error --note "..." [--unless-scheduled]

Write commands first add any missing header columns to the tabs (`ensure_tabs`: appends only, never reorders or
deletes); read-only commands and --dry-run skip that.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobbot import jobqueue as q  # noqa: E402
from scripts.guard_helpers import session_path  # noqa: E402

WORK = q.ROOT / "work"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sheet", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, **kw):
        sp = sub.add_parser(name, **kw)
        sp.add_argument("--dry-run", action="store_true", help="read and report; write nothing")
        return sp

    sp = add("export-new")
    sp.add_argument("--max", type=int, default=60)
    sp.add_argument("--out", type=Path, default=WORK / "to_rate.jsonl")
    sp.add_argument("--fresh-hours", type=float, default=None,
                    help="only rows posted (else scraped) within N hours; capped by fresh_max_per_run")
    sp = add("export-tailor-backlog")
    sp.add_argument("--max", type=int, default=25)
    sp.add_argument("--out", type=Path, default=WORK / "backlog.jsonl")
    sp.add_argument("--hot-only", action="store_true", help="only rows with a hot stamp (fresh runs)")
    sp.add_argument("--job-key", nargs="+", default=None, metavar="KEY",
                    help="only these rows (untailored, or ready/manual with an outdated resume): re-tailor on demand")
    sp.add_argument("--force", action="store_true",
                    help="with --job-key: re-tailor listed ready/manual rows even when their resume is current")
    sp.add_argument("--no-stale", action="store_true",
                    help="leave out ready/manual rows whose resume predates the resume sources")
    sp = add("resume-check")
    sp.add_argument("job_key")
    sp = add("hot")
    sp.add_argument("--json", action="store_true", help="print JSON (default)")
    sp.add_argument("--all", action="store_true", help="also list hot rows still `rated` (awaiting tailoring)")
    sp = add("import-ratings")
    sp.add_argument("file", type=Path)
    sp = add("claim")
    sp.add_argument("--ats")
    sp.add_argument("--job-key", default=None, help="claim this row (dry run: any non-applied status)")
    sp.add_argument("--out", type=Path, default=None, help="also write the claimed row JSON here")
    sp.add_argument("--exclude", nargs="*", default=[], metavar="JOB_KEY",
                    help="never return these keys (a dry run changes nothing, so it repeats the top row otherwise)")
    sp.add_argument("--skip-without-account", "--skip-workday-without-account", dest="skip_without_account",
                    action="store_true",
                    help="skip ready rows whose login site (Workday tenant, iCIMS, ...) has no entry in "
                         "work/apply/accounts.jsonl")
    sp = add("alive")
    sp.add_argument("job_key")
    sp = add("release")
    sp.add_argument("job_key")
    sp.add_argument("--note", default="")
    sp = add("requeue", help="put a needs_human row back to ready by hand")
    sp.add_argument("job_key")
    sp.add_argument("--note", default="")
    sp = add("finish")
    sp.add_argument("job_key")
    sp.add_argument("--status", required=True, choices=["applied", "needs_human"])
    sp.add_argument("--reason", default="")
    sp.add_argument("--confirmation", default="")
    sp.add_argument("--record-file", default="")
    sp.add_argument("--notes", default="")
    sp.add_argument("--force", action="store_true", help="allow changing a row that is already applied")
    sp = add("mark-applied")
    sp.add_argument("job_key")
    sp = add("not-interested")
    sp.add_argument("job_key")
    sp = add("add-question")
    sp.add_argument("job_key")
    sp.add_argument("--question", required=True)
    sp.add_argument("--type", default="text")
    sp.add_argument("--options", default="")
    sp = add("bank-sync")
    sp.add_argument("--bank", type=Path, help="default: <candidate dir>/answer_bank.md")
    sp = add("expire")
    sp.add_argument("--limit", type=int, default=0)
    add("reclaim")
    add("reserve-manual")
    add("archive")
    add("reprioritize")
    sp = add("outreach-export")
    sp.add_argument("--out", type=Path, default=WORK / "outreach_todo.jsonl")
    sp = add("outreach-import")
    sp.add_argument("file", type=Path)
    add("followups")
    sp = add("outreach-mark")
    sp.add_argument("job_key")
    sp.add_argument("name")
    sp.add_argument("--gmail-draft-id", default=None)
    sp.add_argument("--followup-draft-id", default=None, help="Gmail draft id of the follow-up (kept apart)")
    sp.add_argument("--status", choices=list(q.OUTREACH_STATUSES), default=None)
    sp.add_argument("--sent-on", default=None, help="YYYY-MM-DD; status sent without it uses today")
    sp = add("log-run")
    sp.add_argument("--mode", default="rating")
    sp.add_argument("--status", required=True, choices=["ok", "error"])
    sp.add_argument("--note", default="")
    sp.add_argument("--rows", type=int, default=0)
    sp.add_argument("--duration", type=int, default=0, help="seconds")
    sp.add_argument("--unless-scheduled", action="store_true",
                    help="do nothing when env JOBBOT_SCHEDULED is set (the scheduler script logs the run itself)")
    return p


def _emit(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def run(args, sh) -> int:
    dry = args.dry_run
    tag = "[dry-run] " if dry else ""
    cmd = args.cmd
    if cmd == "export-new":
        res = q.export_new(sh, args.max, args.out, dry, fresh_hours=args.fresh_hours)
        print(f"{tag}exported {len(res['exported'])} rows to {args.out}; skipped {len(res['skipped'])}; "
              f"held (guard did not run) {res['held_guard_failed']}; left new {res['deferred']}; "
              f"cell writes {res['cell_writes']}")
        reasons: dict[str, int] = {}
        for why in res["skipped"].values():
            key = why.split(" ", 1)[0] if why.startswith(("pay", "older")) else why
            reasons[key] = reasons.get(key, 0) + 1
        for why, n in sorted(reasons.items(), key=lambda x: -x[1]):
            print(f"  skip {n:4d}  {why}")
        for rec in res["exported"][:10]:
            print(f"  {rec['company'][:24]:24} | {rec['title'][:44]:44} | "
                  f"desc {len(rec['description'])} chars | {rec['guard'][:30]}")
    elif cmd == "export-tailor-backlog":
        res = q.export_tailor_backlog(sh, args.max, args.out, dry, hot_only=args.hot_only,
                                      include_stale=not args.no_stale, job_keys=args.job_key,
                                      force=bool(args.force and args.job_key))
        print(f"{tag}backlog {len(res['exported'])} rows to tailor -> {args.out}; "
              f"{res['candidates']} candidates; held (guard did not pass) {res['held_guard_failed']}")
    elif cmd == "resume-check":
        row = next((r for r in q.need_tab(sh, "Jobs").rows if r["job_key"] == args.job_key), None)
        if row is None:
            print(f"ERROR: job_key {args.job_key} not found", file=sys.stderr)
            return 2
        stale = q.resume_is_stale(row, q.resume_sources_mtime())
        _emit({"job_key": args.job_key, "resume_file": row.get("resume_file", ""), "stale": stale})
        if stale:
            return 5
    elif cmd == "hot":
        _emit(q.hot_rows(sh, include_rated=args.all))
    elif cmd == "import-ratings":
        if args.file.name == "notes.jsonl" and not args.file.is_file():
            print(f"{tag}{args.file} not found: no notes to import")  # `notes --in` was skipped or wrote nothing
            return 0
        res = q.import_ratings(sh, args.file, dry)
        print(f"{tag}rated {res['rated']}; rejected {len(res['rejected'])}; failed scorer attempts "
              f"{res['failed_attempts']}; cell writes {res['cell_writes']}")
        for ln, why in res["rejected"]:
            print(f"  line {ln}: {why}", file=sys.stderr)
    elif cmd == "claim":
        row = q.claim(sh, args.ats, dry, job_key=args.job_key, exclude=args.exclude,
                      skip_without_account=args.skip_without_account)
        if row is None:
            print("null")
            return 3
        if args.out:
            args.out = session_path(args.out)  # work/apply/claim.json -> this apply session's claim-<id>.json
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
        _emit(row)
    elif cmd == "alive":
        try:
            res = q.check_alive(sh, args.job_key, dry)
        except LookupError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        _emit(res)
        if not res["alive"]:
            return 4
    elif cmd == "release":
        _emit(q.release(sh, args.job_key, args.note, dry))
    elif cmd == "requeue":
        try:
            res = q.requeue(sh, args.job_key, args.note, dry)
        except (LookupError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        _emit(res)
    elif cmd == "finish":
        try:
            res = q.finish(sh, args.job_key, args.status, args.reason, args.confirmation, args.record_file,
                           args.notes, dry, args.force)
        except (LookupError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        _emit(res)
    elif cmd in ("mark-applied", "not-interested"):
        fn = q.mark_manual_applied if cmd == "mark-applied" else q.mark_not_interested
        try:
            res = fn(sh, args.job_key, dry)
        except (LookupError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        _emit(res)
    elif cmd == "add-question":
        try:
            added = q.add_question(sh, args.job_key, args.question, args.type, args.options, dry)
        except LookupError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        print(f"{tag}{'added' if added else 'already present'}")
    elif cmd == "bank-sync":
        bank = args.bank
        if bank is None:
            from jobbot import candidate

            bank = Path(candidate.candidate_dir()) / "answer_bank.md"
        done = q.bank_sync(sh, bank, dry)
        print(f"{tag}copied {len(done)} answered questions to {bank}")
        back = q.requeue_answered(sh, dry)
        print(f"{tag}back to ready (all their questions answered): {len(back)}"
              + (f": {', '.join(back)}" if back else ""))
    elif cmd == "expire":
        dead = q.expire(sh, dry, limit=args.limit)
        print(f"{tag}expired {len(dead)}: {', '.join(dead)}")
    elif cmd == "reclaim":
        freed = q.reclaim(sh, dry)
        print(f"{tag}reclaimed {len(freed)}: {', '.join(freed)}")
    elif cmd == "reserve-manual":
        res = q.reserve_manual(sh, dry)
        print(f"{tag}reserved {len(res['reserved'])} for manual apply ({res['already_today']} already today)")
        for r in res["reserved"]:
            print(f"  {r['priority']:>6}  {r['company']} - {r['title']}  {r['url']}")
    elif cmd == "archive":
        print(f"{tag}archived {q.archive(sh, dry)} rows")
    elif cmd == "reprioritize":
        res = q.reprioritize(sh, dry)
        print(f"{tag}reprioritized {res['changed']} of {res['checked']} rated rows")
    elif cmd == "outreach-export":
        todo = q.outreach_export(sh, args.out, dry)
        print(f"{tag}{len(todo)} jobs need contacts" + ("" if dry else f" -> {args.out}"))
    elif cmd == "outreach-import":
        res = q.outreach_import(sh, args.file, dry)
        print(f"{tag}added {res['added']}; rejected {len(res['rejected'])}")
    elif cmd == "followups":
        _emit(q.followups(sh))
    elif cmd == "outreach-mark":
        try:
            res = q.outreach_mark(sh, args.job_key, args.name, args.gmail_draft_id, args.status, args.sent_on, dry,
                                followup_draft_id=args.followup_draft_id)
        except (LookupError, ValueError, RuntimeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        print(f"{tag}marked {res['job_key']} / {res['name']}: {json.dumps(res['changes'])}")
    elif cmd == "log-run":
        if args.unless_scheduled and os.environ.get("JOBBOT_SCHEDULED"):
            print("scheduled run: the scheduler script logs this run itself; nothing logged")
            return 0
        row = q.log_run(sh, args.mode, args.status, args.note, args.rows, args.duration, dry)
        print(f"{tag}logged run: mode={row['mode']} status={args.status}")
    return 0


READ_ONLY = {"hot", "followups", "outreach-export", "export-tailor-backlog", "resume-check"}


def main(argv: list[str] | None = None, sh=None, ensure=None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    args = build_parser().parse_args(argv)
    if sh is None:
        from jobbot import config
        from jobbot.sinks.sheet import open_sheet

        config.load_env()
        sh = open_sheet()
    if args.cmd not in READ_ONLY and not args.dry_run and not (
            args.cmd == "log-run" and args.unless_scheduled and os.environ.get("JOBBOT_SCHEDULED")):
        # Sheets that predate a column (hot, hot_notified, rated_at, ...) get it added before any write.
        if ensure is None:
            from jobbot.sinks.sheet import ensure_tabs as ensure
        ensure(sh)
    from jobbot.jobqueue import SheetChangedError

    try:
        return run(args, sh)
    except SheetChangedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except q.SheetNotSetUp as exc:  # a read-only command on a Sheet that has no tabs yet
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
