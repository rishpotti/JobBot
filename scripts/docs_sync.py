"""Copies each job's tailored resume / cover-letter PDF into Postgres (public.documents) so the web app can open it.

    python -m scripts.docs_sync [--keys K1,K2] [--all] [--dry-run]

Reads the Jobs rows (the same store the dashboard uses), takes `resume_file` / `cover_letter_file` (a .pdf, or a .tex
whose .pdf sits next to it), and uploads through `jobbot.store.remote.upsert_document`, which skips a file whose
sha256 is already stored. Only files under `resumes/` or `work/` are read (a Sheet cell never points the sync at
another file). Postgres only; the agent runs it as a subprocess (`--keys` after a command, `--all` every 30
minutes). `--all` also deletes the documents of jobs that are no longer active (archived, skip or expired);
applied jobs keep theirs until they are archived (30 days).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._\-/%?=~+]{0,299}")  # no leading "-"
AREAS = ("resumes", "work")
# Rows in these states are done with: their documents are not uploaded and are pruned. Applied rows keep theirs (the
# user may want to see what was sent) until jobqueue.archive moves them to the Archive tab (ARCHIVE_DAYS, 30 days),
# i.e. until they are no longer in the Jobs tab. Skip/expired rows are archived after 3 days; prune does not wait.
INACTIVE = ("skip", "expired")
COLUMNS = (("resume", "resume_file"), ("cover_letter", "cover_letter_file"))


def pdf_for(value, root: Path = ROOT) -> Path | None:
    """The existing PDF a row's file column points at (or sits next to), inside resumes/ or work/; else None."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        p = Path(raw).expanduser()
        p = (p if p.is_absolute() else root / p).resolve()
        if p.suffix.lower() != ".pdf":
            p = p.with_suffix(".pdf")
        if not any(p.is_relative_to((root / a).resolve()) for a in AREAS):
            return None
        return p if p.is_file() else None
    except (OSError, ValueError):
        return None


def load_rows() -> list[dict]:
    """Jobs-tab rows (an empty list on a Sheet with no Jobs tab)."""
    from jobbot import config
    from jobbot import jobqueue as q
    from jobbot.sinks.sheet import open_sheet

    config.load_env()
    tab = q.open_tab(open_sheet(), "Jobs")
    return list(tab.rows) if tab else []


def stored_hashes() -> dict[tuple[str, str], str]:
    """{(job_key, kind): sha256} of every stored document in one query (nothing is read, no content)."""
    from jobbot.store import pg

    return {(r["job_key"], r["kind"]): r["sha256"]
            for r in pg._run("select job_key, kind, sha256 from public.documents")}


def prune(rows: list[dict], stored: dict, *, store=None, dry_run: bool = False) -> list[str]:
    """Deletes the documents of jobs that are no longer active: not in `rows` (the Jobs tab; archived jobs live in
    the Archive tab) or with status skip/expired. Refuses (returns []) when `rows` is empty: a failed or empty read
    must never wipe the table. Returns the job keys pruned (or that would be, with dry_run)."""
    if store is None:
        from jobbot.store import remote as store
    if not rows:
        return []
    active = {str(r.get("job_key", "")).strip() for r in rows
              if str(r.get("status", "")).strip().lower() not in INACTIVE}
    gone = sorted({k for k, _ in stored} - active)
    if not dry_run:
        for k in gone:
            store.delete_documents(k)
    return gone


def sync(keys: list[str] | None = None, *, rows: list[dict] | None = None, store=None, root: Path = ROOT,
         dry_run: bool = False, stored: dict | None = None, do_prune: bool | None = None) -> dict:
    """Uploads the documents of `keys` (None = every row) of active jobs, skipping files whose sha256 is already
    stored (`stored`, one query for all; fetched when not given and the real store is used). With keys=None it also
    prunes the documents of jobs that are no longer active (`do_prune` overrides). Returns counts; a bad file is
    reported, never raised."""
    real = store is None
    if real:
        from jobbot.store import remote as store
    if real and stored is None:
        stored = stored_hashes()
    stored = stored or {}
    if do_prune is None:
        do_prune = keys is None
    want = {k for k in keys if KEY_RE.fullmatch(k)} if keys is not None else None
    out = {"uploaded": 0, "unchanged": 0, "missing": 0, "errors": 0, "pruned": 0, "files": []}
    all_rows = list(rows) if rows is not None else load_rows()
    for row in all_rows:
        key = str(row.get("job_key", "")).strip()
        if not key or not KEY_RE.fullmatch(key) or (want is not None and key not in want):
            continue
        if str(row.get("status", "")).strip().lower() in INACTIVE:
            continue
        for kind, column in COLUMNS:
            if not str(row.get(column, "")).strip():
                continue
            pdf = pdf_for(row.get(column), root)
            if pdf is None:
                out["missing"] += 1
                continue
            if dry_run:
                out["files"].append({"job_key": key, "kind": kind, "file": pdf.name})
                continue
            try:
                if stored and stored.get((key, kind)) == hashlib.sha256(pdf.read_bytes()).hexdigest():
                    out["unchanged"] += 1
                    continue
                changed = store.upsert_document(key, kind, pdf)
            except Exception as exc:  # noqa: BLE001 - one bad file or a dropped connection must not stop the rest
                out["errors"] += 1
                out["files"].append({"job_key": key, "kind": kind, "error": str(exc)[:200]})
                continue
            out["uploaded" if changed else "unchanged"] += 1
    if do_prune:
        try:
            gone = prune(all_rows, stored, store=store, dry_run=dry_run)
            out["pruned"] = len(gone)
            if dry_run:
                out["files"] += [{"job_key": k, "prune": True} for k in gone]
        except Exception as exc:  # noqa: BLE001
            out["errors"] += 1
            out["files"].append({"prune_error": str(exc)[:200]})
    return out


def main(argv: list[str] | None = None, *, rows: list[dict] | None = None, store=None, root: Path = ROOT) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    ap = argparse.ArgumentParser(prog="scripts.docs_sync", description=__doc__.split("\n")[0])
    ap.add_argument("--keys", default="", help="comma-separated job keys")
    ap.add_argument("--all", action="store_true", help="every row (sha-skipped, so cheap)")
    ap.add_argument("--dry-run", action="store_true", help="list what would be uploaded; touch nothing")
    args = ap.parse_args(argv)
    keys = [k.strip() for k in args.keys.split(",") if k.strip()]
    if bool(keys) == bool(args.all):
        print("give --keys K1,K2 or --all", file=sys.stderr)
        return 2
    bad = [k for k in keys if not KEY_RE.fullmatch(k)]
    if bad:
        print(f"bad job key: {bad[0]}", file=sys.stderr)
        return 2
    result = sync(None if args.all else keys, rows=rows, store=store, root=root, dry_run=args.dry_run)
    print(json.dumps(result))
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
