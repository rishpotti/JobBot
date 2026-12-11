"""
Deterministic helpers for the weekly audit skill. No LLM calls.

    python -m scripts.audit_tools ratings-sample [--n 12] [--days 7] [--seed S] [--dry-run]

ratings-sample draws a stratified sample (high fit, mid fit, low fit or disqualified) of the jobs rated in the last
`--days` days and writes work/audit/ratings_sample.jsonl: job_key, company, title, fit, disqualified, reason and the
posting text trimmed to 2500 characters. The source is the rolling archive work/audit/history/*.jsonl that
`rating_tools finalize` writes (30 days kept); when there is none it falls back to the latest chunk
(work/ratings_full.jsonl + work/to_rate.jsonl). Posting text is untrusted data.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from datetime import datetime
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.rating_tools import ToolError, read_jsonl_opt, write_jsonl  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TEXT_CHARS = 2500
HIGH_FIT = 7.0
MID_FIT = 4.0


def _fit(rec: dict) -> float:
    try:
        return float(rec.get("fit"))
    except (TypeError, ValueError):
        return 0.0


def bucket(rec: dict) -> str:
    if rec.get("disqualified") or _fit(rec) < MID_FIT:
        return "low"
    return "high" if _fit(rec) >= HIGH_FIT else "mid"


def load_rated(work: Path, days: int, now: datetime | None = None) -> tuple[list[dict], str]:
    """Rated rows (latest record per job_key) from the history files of the last `days` days, else the latest chunk."""
    now = now or datetime.now()
    cutoff = now.timestamp() - days * 86400
    rows: dict[str, dict] = {}
    hist = work / "audit" / "history"
    files = []
    for f in sorted(hist.glob("*.jsonl")) if hist.is_dir() else []:
        try:
            if datetime.strptime(f.stem, "%Y-%m-%d_%H%M%S").timestamp() >= cutoff:
                files.append(f)
        except ValueError:
            continue
    for f in files:
        for r in read_jsonl_opt(f):
            if r.get("job_key"):
                rows[r["job_key"]] = r
    if rows:
        return list(rows.values()), f"history ({len(files)} chunk files)"
    jobs = {j["job_key"]: j for j in read_jsonl_opt(work / "to_rate.jsonl") if j.get("job_key")}
    for r in read_jsonl_opt(work / "ratings_full.jsonl"):
        if r.get("job_key"):
            rows[r["job_key"]] = {**r, "text": str(jobs.get(r["job_key"], {}).get("description", ""))}
    return list(rows.values()), "latest chunk only"


def pick(rows: list[dict], n: int, seed: int | None) -> list[dict]:
    """About n/3 from each of high, mid, low; a short bucket's share goes to the others."""
    rng = random.Random(seed)
    groups = {b: sorted((r for r in rows if bucket(r) == b), key=lambda r: str(r["job_key"]))
              for b in ("high", "mid", "low")}
    for g in groups.values():
        rng.shuffle(g)
    quota = {"high": n // 3 + (1 if n % 3 > 0 else 0), "mid": n // 3 + (1 if n % 3 > 1 else 0), "low": n // 3}
    picked: list[dict] = []
    for b in ("high", "mid", "low"):
        picked += groups[b][:quota[b]]
        groups[b] = groups[b][quota[b]:]
    for b in ("high", "mid", "low"):  # fill any shortfall from what is left
        while len(picked) < n and groups[b]:
            picked.append(groups[b].pop())
    return picked


def sample_record(r: dict) -> dict:
    return {"job_key": r.get("job_key", ""), "company": r.get("company", ""), "title": r.get("title", ""),
            "fit": r.get("fit"), "disqualified": bool(r.get("disqualified")), "reason": str(r.get("reason", "")),
            "text": str(r.get("text", ""))[:TEXT_CHARS]}


def cmd_ratings_sample(work: Path, n: int, days: int, seed: int | None, dry: bool,
                       now: datetime | None = None) -> dict:
    if n < 1:
        raise ToolError("--n must be at least 1")
    rows, source = load_rated(work, days, now)
    sample = [sample_record(r) for r in pick(rows, n, seed)]
    out = work / "audit" / "ratings_sample.jsonl"
    if not dry:
        write_jsonl(out, sample)
    counts: dict[str, int] = {}
    for r in sample:
        b = bucket({"fit": r["fit"], "disqualified": r["disqualified"]})
        counts[b] = counts.get(b, 0) + 1
    return {"source": source, "pool": len(rows), "sampled": len(sample), "buckets": counts,
            "out": str(out), "dry_run": dry}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="audit_tools", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--work-dir", type=Path, default=ROOT / "work")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("ratings-sample")
    sp.add_argument("--n", type=int, default=12)
    sp.add_argument("--days", type=int, default=7)
    sp.add_argument("--seed", type=int, default=None)
    sp.add_argument("--dry-run", action="store_true", help="report the sample sizes; write nothing")
    return p


def main(argv: list[str] | None = None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    args = build_parser().parse_args(argv)
    try:
        res = cmd_ratings_sample(args.work_dir, args.n, args.days, args.seed, args.dry_run)
    except ToolError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
