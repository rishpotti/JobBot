"""
Deterministic Sheet operations between pipeline stages. Every subcommand takes --dry-run.

    python -m scripts.sheet export-new --max 60
    python -m scripts.sheet export-new --fresh-hours 24     (only rows posted in the last 24h; fresh_max_per_run cap)
    python -m scripts.sheet hot --json [--all]              (hot rows not yet applied)
    python -m scripts.sheet import-ratings work/ratings.jsonl
    python -m scripts.sheet claim [--ats workday] [--job-key KEY] [--out PATH]
    python -m scripts.sheet release JOB_KEY [--note "..."]
    python -m scripts.sheet finish JOB_KEY --status applied --confirmation "..." [--force]
    python -m scripts.sheet mark-applied JOB_KEY            (an application Rish did by hand)
    python -m scripts.sheet not-interested JOB_KEY
    python -m scripts.sheet add-question JOB_KEY --question "..." --type text
    python -m scripts.sheet bank-sync | expire | reclaim | reserve-manual | archive
    python -m scripts.sheet outreach-export | outreach-import FILE | followups
    python -m scripts.sheet outreach-mark JOB_KEY NAME [--gmail-draft-id ID] [--followup-draft-id ID]
                                       [--status S] [--sent-on DATE]
    python -m scripts.sheet log-run --mode rating --status ok|error --note "..."
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobbot import jobqueue as q  # noqa: E402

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
    sp = add("hot")
    sp.add_argument("--json", action="store_true", help="print JSON (default)")
    sp.add_argument("--all", action="store_true", help="also list hot rows still `rated` (awaiting tailoring)")
    sp = add("import-ratings")
    sp.add_argument("file", type=Path)
    sp = add("claim")
    sp.add_argument("--ats")
    sp.add_argument("--job-key", default=None, help="claim this row (dry run: any non-applied status)")
    sp.add_argument("--out", type=Path, default=None, help="also write the claimed row JSON here")
    sp = add("release")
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
    elif cmd == "hot":
        _emit(q.hot_rows(sh, include_rated=args.all))
    elif cmd == "import-ratings":
        res = q.import_ratings(sh, args.file, dry)
        print(f"{tag}rated {res['rated']}; rejected {len(res['rejected'])}; cell writes {res['cell_writes']}")
        for ln, why in res["rejected"]:
            print(f"  line {ln}: {why}", file=sys.stderr)
    elif cmd == "claim":
        row = q.claim(sh, args.ats, dry, job_key=args.job_key)
        if row is None:
            print("null")
            return 3
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
        _emit(row)
    elif cmd == "release":
        _emit(q.release(sh, args.job_key, args.note, dry))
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
        added = q.add_question(sh, args.job_key, args.question, args.type, args.options, dry)
        print(f"{tag}{'added' if added else 'already present'}")
    elif cmd == "bank-sync":
        bank = args.bank
        if bank is None:
            from jobbot import candidate

            bank = Path(candidate.candidate_dir()) / "answer_bank.md"
        done = q.bank_sync(sh, bank, dry)
        print(f"{tag}copied {len(done)} answered questions to {bank}")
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
        row = q.log_run(sh, args.mode, args.status, args.note, args.rows, args.duration, dry)
        print(f"{tag}logged run: mode={row['mode']} status={args.status}")
    return 0


def main(argv: list[str] | None = None, sh=None) -> int:
    args = build_parser().parse_args(argv)
    if sh is None:
        from jobbot import config
        from jobbot.sinks.sheet import open_sheet

        config.load_env()
        sh = open_sheet()
    return run(args, sh)


if __name__ == "__main__":
    sys.exit(main())
