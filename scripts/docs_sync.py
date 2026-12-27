"""Copies each job's tailored resume / cover-letter PDF into Postgres (public.documents) so the web app can open it.

    python -m scripts.docs_sync [--keys K1,K2] [--all] [--dry-run]

Reads the Jobs rows (the same store the dashboard uses), takes `resume_file` / `cover_letter_file` (a .pdf, or a .tex
whose .pdf sits next to it), and uploads through `jobbot.store.remote.upsert_document`, which skips a file whose
sha256 is already stored. Only files under `resumes/` or `work/` are read (a Sheet cell never points the sync at
another file). Postgres only; the agent runs this after commands and every 30 minutes.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KEY_RE = re.compile(r"[A-Za-z0-9:._\-/%?=~+]{1,300}")
AREAS = ("resumes", "work")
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


def sync(keys: list[str] | None = None, *, rows: list[dict] | None = None, store=None, root: Path = ROOT,
         dry_run: bool = False) -> dict:
    """Uploads the documents of `keys` (None = every row). Returns counts; a bad file is reported, never raised."""
    if store is None:
        from jobbot.store import remote as store
    want = {k for k in keys if KEY_RE.fullmatch(k)} if keys is not None else None
    out = {"uploaded": 0, "unchanged": 0, "missing": 0, "errors": 0, "files": []}
    for row in rows if rows is not None else load_rows():
        key = str(row.get("job_key", "")).strip()
        if not key or not KEY_RE.fullmatch(key) or (want is not None and key not in want):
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
                changed = store.upsert_document(key, kind, pdf)
            except Exception as exc:  # noqa: BLE001 - one bad file or a dropped connection must not stop the rest
                out["errors"] += 1
                out["files"].append({"job_key": key, "kind": kind, "error": str(exc)[:200]})
                continue
            out["uploaded" if changed else "unchanged"] += 1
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
