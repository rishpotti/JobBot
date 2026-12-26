"""Copies the records that move to Postgres in phase 1 from today's storage into the target store.

    python -m scripts.migrate {questions,runs,accounts,events,jobs,all} [--update] [--dry-run]

Sources: questions and runs from the Google Sheet (Questions / Runs tabs), accounts from work/apply/accounts.jsonl
(plus the legacy workday_accounts.jsonl), events from logs/dashboard_actions.jsonl. Target: the pg backend
(JOBBOT_PG_DSN). Never deletes or changes a source. Re-running is safe (idempotent): it copies whatever is new.

One line per entity: source count, inserted, already present, target count, checksum (sha256 of the sorted natural
keys). Exit 1 when a checksum differs.

`jobs` (phase 2, Postgres target only; `all` runs it too, but not with the hidden `--to memory`) copies the Google
Sheet's Archive tab, then its Jobs tab, into public.postings + public.user_jobs with the Sheet's exact cell strings
(see jobbot/store/jobs_schema.py). A job_key the user already has is left alone unless --update (overwrites its 47
values and the tab). Duplicates: the Jobs row wins over Archive, the first row wins within a tab. The checksum is
sha256 over the sorted per-row hashes of `job_key|tab|<47 values joined by \\x1f>` (Archive description counted as
""), computed from the Sheet and from Postgres (in SQL, so the check does not download the descriptions again).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENTITIES = ("questions", "runs", "accounts", "events", "jobs")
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


# ---- jobs (phase 2): Google Sheet Jobs + Archive tabs -> public.postings / public.user_jobs ---------------------

SEP = "\x1f"
PG_BATCH = 300


def _line_hash(job_key: str, tab: str, values: list[str], mask_archive_description: bool) -> str:
    from jobbot.sinks.sheet import JOBS_COLUMNS

    if mask_archive_description and tab == "Archive":
        values = ["" if c == "description" else v for c, v in zip(JOBS_COLUMNS, values, strict=True)]
    return hashlib.sha256(f"{job_key}|{tab}|{SEP.join(values)}".encode()).hexdigest()


def read_jobs_tab(sh, title: str) -> list[list[str]]:
    """The tab's rows as full 47-value lists in JOBS_COLUMNS order (a column the tab lacks reads as ""); rows with no
    job_key are dropped. A missing tab is empty."""
    from jobbot.sinks.sheet import JOBS_COLUMNS

    ws = next((w for w in sh.worksheets() if w.title == title), None)
    values = ws.get_all_values() if ws else []
    if not values:
        return []
    header = [h.strip() for h in values[0]]
    if "job_key" not in header:
        raise ValueError(f"{title} tab has no job_key column")
    idx = [header.index(c) if c in header else -1 for c in JOBS_COLUMNS]
    out = []
    for row in values[1:]:
        rec = [row[i] if 0 <= i < len(row) else "" for i in idx]
        if rec[0].strip():
            out.append(rec)
    return out


def sheet_jobs(sh) -> tuple[list[tuple[str, str, list[str]]], dict]:
    """Winning rows as (job_key, tab, values) in insertion order (Archive first) and the counts."""
    jobs, archive = read_jobs_tab(sh, "Jobs"), read_jobs_tab(sh, "Archive")
    seen: set[str] = set()
    win_jobs, dup = [], 0
    for rec in jobs:
        if rec[0] in seen:
            dup += 1
        else:
            seen.add(rec[0])
            win_jobs.append(rec)
    win_arch = []
    for rec in archive:
        if rec[0] in seen:
            dup += 1
        else:
            seen.add(rec[0])
            win_arch.append(rec)
    rows = [(r[0], "Archive", r) for r in win_arch] + [(r[0], "Jobs", r) for r in win_jobs]
    return rows, {"in_jobs": len(jobs), "in_archive": len(archive), "duplicates": dup}


def _pg_hash_select() -> str:
    """SQL (over postings p join user_jobs u): the two row hashes, in step with _line_hash. Two %s params (SEP)."""
    from jobbot.sinks.sheet import JOBS_COLUMNS
    from jobbot.store.jobs_schema import POSTING_COLUMNS

    tab = "case when u.archived_at is null then 'Jobs' else 'Archive' end"

    def h(mask: bool) -> str:
        parts = []
        for c in JOBS_COLUMNS:
            col = f'{"p" if c in POSTING_COLUMNS else "u"}."{c}"'
            parts.append(f"case when u.archived_at is null then {col} else '' end" if mask and c == "description"
                         else col)
        return (f"encode(sha256(convert_to(p.job_key || '|' || {tab} || '|' || concat_ws(%s::text, "
                f"{', '.join(parts)}), 'UTF8')), 'hex')")

    return f"{h(False)} as h_full, {h(True)} as h_chk"


def pg_jobs_state() -> dict[str, dict]:
    """job_key -> {posting_id, archived, h_full, h_chk} for the connected owner's user_jobs rows."""
    from jobbot.store import pg

    rows = pg._run(f"select p.job_key, p.id as posting_id, u.archived_at is not null as archived, {_pg_hash_select()} "
                   "from public.user_jobs u join public.postings p on p.id = u.posting_id", (SEP, SEP))
    return {r["job_key"]: r for r in rows}


def migrate_jobs(sh, update: bool = False, dry_run: bool = False) -> dict:
    """Copies the Sheet's Archive then Jobs rows into Postgres (see the module docstring). Returns the counts."""
    from datetime import UTC, datetime

    from jobbot.sinks.sheet import JOBS_COLUMNS
    from jobbot.store import pg
    from jobbot.store.jobs_schema import POSTING_COLUMNS, USER_COLUMNS

    rows, res = sheet_jobs(sh)
    have = pg_jobs_state()
    ids = {r["job_key"]: r["posting_id"] for r in pg._run('select id as posting_id, job_key from public.postings')}
    now_ts = datetime.now(UTC)
    posting_cols = list(POSTING_COLUMNS)
    pos = {c: JOBS_COLUMNS.index(c) for c in JOBS_COLUMNS}
    new, upd = [], []
    present = 0
    for key, tab, vals in rows:
        cur = have.get(key)
        if cur is None:
            new.append((key, tab, vals))
        elif update and cur["h_full"] != _line_hash(key, tab, vals, False):
            upd.append((key, tab, vals))
        else:
            present += 1
    res.update(inserted=len(new), updated=len(upd), present=present, dry_run=dry_run)
    if dry_run:
        res.update(total=None, active=None, archived=None, ok=None)
        return res
    fresh = [(k, t, v) for k, t, v in new if k not in ids]
    pg._multi(f"insert into public.postings ({', '.join(posting_cols)})",
              [tuple(v[pos[c]] for c in posting_cols) for _, _, v in fresh], "on conflict (job_key) do nothing")
    if fresh:
        ids = {r["job_key"]: r["posting_id"] for r in pg._run("select id as posting_id, job_key from public.postings")}
    user_cols = list(USER_COLUMNS)
    pg._multi(f"insert into public.user_jobs (posting_id, archived_at, {', '.join(user_cols)})",
              [(ids[k], now_ts if t == "Archive" else None, *(v[pos[c]] for c in user_cols)) for k, t, v in new],
              "on conflict (user_id, posting_id) do nothing")
    if upd:
        set_p = ", ".join(f"{c} = %s" for c in posting_cols)
        set_u = ", ".join(f"{c} = %s" for c in user_cols)
        pg._run(f"update public.postings set {set_p} where job_key = %s", many=[
            (*(v[pos[c]] for c in posting_cols), k) for k, _, v in upd])
        pg._run(f"update public.user_jobs set archived_at = case when %s then coalesce(archived_at, %s) end, {set_u} "
                "where posting_id = %s", many=[
                    (t == "Archive", now_ts, *(v[pos[c]] for c in user_cols), ids[k]) for k, t, v in upd])
    after = pg_jobs_state()
    n_arch = sum(1 for r in after.values() if r["archived"])
    res.update(total=len(after), active=len(after) - n_arch, archived=n_arch)
    checked = [(k, t, v) for k, t, v in rows if update or k not in have]  # rows left alone are not compared
    want = [_line_hash(k, t, v, True) for k, t, v in checked]
    got = [after[k]["h_chk"] for k, _, _ in checked if k in after]
    res["ok"] = len(got) == len(want) and checksum(want) == checksum(got)
    return res


def format_jobs_line(r: dict) -> str:
    line = (f"jobs: {r['in_jobs']} in Jobs + {r['in_archive']} in Archive, {r['inserted']} "
            f"{'would be inserted' if r['dry_run'] else 'inserted'}, {r['updated']} "
            f"{'would be updated' if r['dry_run'] else 'updated'}, {r['present']} already there, "
            f"{r['duplicates']} duplicates")
    if r["dry_run"]:
        return line + ", dry run (nothing written)"
    return (line + f", {r['total']} in Postgres ({r['active']} active, {r['archived']} archived), checksum "
            + ("ok" if r["ok"] else "MISMATCH"))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="migrate", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("entity", choices=[*ENTITIES, "all"])
    p.add_argument("--dry-run", action="store_true", help="read and report; write nothing")
    p.add_argument("--update", action="store_true", help="jobs: overwrite rows Postgres already has from the Sheet")
    p.add_argument("--to", choices=["pg", "memory"], default="pg", help=argparse.SUPPRESS)
    return p


def main(argv: list[str] | None = None, sh=None, work: Path | None = None, events_path: Path | None = None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    args = build_parser().parse_args(argv)
    wanted = list(ENTITIES) if args.entity == "all" else [args.entity]
    if args.to == "memory" and "jobs" in wanted:
        if args.entity == "jobs":
            print("ERROR: jobs only migrates to Postgres", file=sys.stderr)
            return 2
        wanted.remove("jobs")
    work = work or ROOT / "work"
    events_path = events_path or ROOT / "logs" / "dashboard_actions.jsonl"
    from jobbot import config

    config.load_env()
    jobs_sh = sh  # the jobs migration always reads the real Google Sheet (open_sheet may be the Postgres view)
    if sh is None and any(e in ("questions", "runs") for e in wanted):
        from jobbot.sinks.sheet import open_sheet

        sh = open_sheet()
    from jobbot import jobqueue as q
    from jobbot.store import make_store

    dst_label = "Postgres" if args.to == "pg" else "memory"
    bad = False
    try:
        for entity in wanted:
            if entity == "jobs":
                if jobs_sh is None:
                    from jobbot.sinks.sheet import open_google_sheet

                    jobs_sh = open_google_sheet()
                res = migrate_jobs(jobs_sh, update=args.update, dry_run=args.dry_run)
                print(format_jobs_line(res))
                bad = bad or res["ok"] is False
                continue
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
    except (q.SheetNotSetUp, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
