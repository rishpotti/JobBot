"""Copies the records that move to Postgres in phase 1 from today's storage into the target store.

    python -m scripts.migrate {questions,runs,accounts,events,all} [--dry-run]

Sources: questions and runs from the Google Sheet (Questions / Runs tabs), accounts from work/apply/accounts.jsonl
(plus the legacy workday_accounts.jsonl), events from logs/dashboard_actions.jsonl. Target: the pg backend
(JOBBOT_PG_DSN). Never deletes or changes a source. Re-running is safe (idempotent): it copies whatever is new.

One line per entity: source count, inserted, already present, target count, checksum (sha256 of the sorted natural
keys). Exit 1 when a checksum differs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENTITIES = ("questions", "runs", "accounts", "events")
ALL = 10**9  # "every record" for the stores' recent(n)


def _s(v) -> str:
    return "" if v is None else str(v).strip()


def _int(v) -> int:
    try:
        return int(float(_s(v) or 0))
    except ValueError:
        return 0


def _truthy(v) -> bool:
    return _s(v).lower() in ("true", "yes", "1", "y", "x")


def checksum(keys) -> str:
    return hashlib.sha256("\n".join(sorted(keys)).encode("utf-8")).hexdigest()


# ---- sources: each returns (records, natural keys, skipped) ------------------------------------------------------

def read_questions(sh) -> tuple[list, list[str], int]:
    from jobbot import jobqueue as q
    from jobbot.store.base import Question

    tab = q.open_tab(sh, "Questions")
    items = [Question(job_key=_s(r.get("job_key")), question=_s(r.get("question")), company=_s(r.get("company")),
                      field_type=_s(r.get("field_type")), options=_s(r.get("options")), answer=_s(r.get("answer")),
                      asked_at=_s(r.get("asked_at")), copied_to_bank=_truthy(r.get("copied_to_bank")))
             for r in (tab.rows if tab else [])]
    items = [i for i in items if i.job_key and i.question]
    return items, [question_key(i) for i in items], 0


def question_key(i) -> str:
    return f"{i.job_key}|{i.question.strip()}|{i.answer}"


def run_status(errors: str, sources: str) -> str:
    return "error" if errors or "status=error" in sources else "ok"


def read_runs(sh) -> tuple[list, list[str], int]:
    from jobbot import jobqueue as q
    from jobbot.store.base import Run

    tab = q.open_tab(sh, "Runs")
    items, skipped = [], 0
    for r in (tab.rows if tab else []):
        if q.parse_ts(_s(r.get("run_at"))) is None:
            skipped += 1
            continue
        errors, sources = _s(r.get("errors")), _s(r.get("sources"))
        items.append(Run(mode=_s(r.get("mode")), status=run_status(errors, sources), run_at=_s(r.get("run_at")),
                         slot=_s(r.get("slot")), sources=sources, filters=_s(r.get("filters")),
                         rows_written=_int(r.get("rows_written")), errors=errors, duration_s=_int(r.get("duration_s"))))
    return items, [run_key(i) for i in items], skipped


def run_key(i) -> str:
    return f"{i.run_at}|{i.mode}|{i.slot}"


def _jsonl(path: Path):
    if not path.is_file():
        return
    for ln in path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            yield None
            continue
        yield rec if isinstance(rec, dict) else None


def read_accounts(work: Path) -> tuple[list, list[str], int]:
    found: dict[str, str] = {}
    skipped = 0
    for name, key in (("accounts.jsonl", "site"), ("workday_accounts.jsonl", "tenant")):
        for rec in _jsonl(work / "apply" / name):
            site = _s(rec.get(key) or rec.get("tenant")).lower() if rec else ""
            if not site:
                skipped += 1
                continue
            found.setdefault(site, _s(rec.get("created_at")))
    return sorted(found.items()), sorted(found), skipped


def event_key(e: dict) -> str:
    return f"{e.get('time', '')}|{e.get('action', '')}|{e.get('job_key') or ''}"


def read_events(path: Path) -> tuple[list, list[str], int]:
    from jobbot import jobqueue as q

    items, skipped = [], 0
    for rec in _jsonl(path):
        when = _s(rec.get("time") or rec.get("ts")) if rec else ""
        if q.parse_ts(when) is None:
            skipped += 1
            continue
        e = {k: v for k, v in rec.items() if k != "ts"}
        e["time"] = when
        items.append(e)
    return items, [event_key(e) for e in items], skipped


# ---- target side -------------------------------------------------------------------------------------------------

def target_keys(entity: str, store) -> list[str]:
    if entity == "questions":
        return [question_key(i) for i in store.all()]
    if entity == "runs":
        return [run_key(i) for i in store.recent(ALL)]
    if entity == "accounts":
        return sorted(store.sites())
    return [event_key(e) for e in store.recent(ALL)]


def migrate_entity(entity: str, items: list, keys: list[str], store, dry_run: bool) -> dict:
    inserted = store.import_many(items, dry_run=dry_run)
    out = {"source": len(items), "inserted": inserted, "present": len(items) - inserted}
    if dry_run:
        out.update(target=None, ok=None)
        return out
    have = target_keys(entity, store)
    out["target"] = len(have)
    wanted = set(keys)
    out["ok"] = checksum(wanted) == checksum(wanted & set(have))
    return out


def format_line(entity: str, r: dict, skipped: int, src_label: str, dst_label: str) -> str:
    line = f"{entity}: {r['source']} in {src_label}, {r['inserted']} " + ("would be inserted" if r["target"] is None
                                                                        else "inserted")
    line += f", {r['present']} already there"
    if r["target"] is None:
        line += ", dry run (nothing written)"
    else:
        line += f", {r['target']} in {dst_label}, checksum " + ("ok" if r["ok"] else "MISMATCH")
    if skipped:
        line += f", {skipped} skipped (no site, or no valid time)"
    return line


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="migrate", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("entity", choices=[*ENTITIES, "all"])
    p.add_argument("--dry-run", action="store_true", help="read and report; write nothing")
    p.add_argument("--to", choices=["pg", "memory"], default="pg", help=argparse.SUPPRESS)
    return p


def main(argv: list[str] | None = None, sh=None, work: Path | None = None, events_path: Path | None = None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    args = build_parser().parse_args(argv)
    wanted = list(ENTITIES) if args.entity == "all" else [args.entity]
    work = work or ROOT / "work"
    events_path = events_path or ROOT / "logs" / "dashboard_actions.jsonl"
    from jobbot import config

    config.load_env()
    if sh is None and any(e in ("questions", "runs") for e in wanted):
        from jobbot.sinks.sheet import open_sheet

        sh = open_sheet()
    from jobbot import jobqueue as q
    from jobbot.store import make_store

    dst_label = "Postgres" if args.to == "pg" else "memory"
    bad = False
    try:
        for entity in wanted:
            if entity == "questions":
                items, keys, skipped = read_questions(sh)
            elif entity == "runs":
                items, keys, skipped = read_runs(sh)
            elif entity == "accounts":
                items, keys, skipped = read_accounts(work)
            else:
                items, keys, skipped = read_events(events_path)
            src = "Sheet" if entity in ("questions", "runs") else ("ledger" if entity == "accounts" else "log")
            res = migrate_entity(entity, items, keys, make_store(entity, args.to), args.dry_run)
            print(format_line(entity, res, skipped, src, dst_label))
            bad = bad or res["ok"] is False
    except q.SheetNotSetUp as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
