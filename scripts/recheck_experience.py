"""Recheck rated rows for experience requirements the old JD trimming dropped.

For rows with status ready/manual/rated, pulls the years-of-experience lines from the FULL description
(`jobqueue.extract_experience_reqs`), keeps rows where such a line was NOT in what the old `trim_jd` kept, and
classifies them with the job-scorer rule: a REQUIRED minimum of 3+ years of professional experience disqualifies
(ranges use the minimum; "1+", "2+", "1-5" do not; preferred lines do not count).

Dry by default: prints/writes the table and changes nothing. `--apply` sets disqualify rows to `skip` and appends
`prefilter:experience>=N recheck:<date>` to apply_notes (never touches applied rows). `--dry-run` is accepted and
forces the read-only mode even with --apply.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

if __package__ in (None, ""):  # run as a file: put the repo root on sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from jobbot import jobqueue as q  # noqa: E402

STATUSES = ("ready", "manual", "rated")
RECHECK_TAG_DATE = "2026-12-17"
WORDS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten".split())}
ALT_RE = re.compile(r"(\bor\b.*(degree|master|phd|ph\.d|equivalent|\d)|equivalent|\b(master|phd|ph\.d)|"
                    r"(degree|bachelor).*\bor\b)", re.I)
DISQUALIFY_AT = 3


def _old_trim(text: str, cap: int = q.JD_CAP) -> str:
    """The trimming as it was before the fix (headings starting with * were never headings; document order)."""
    def is_heading(line: str) -> bool:
        s = line.strip()
        if not s or len(s) > 70 or s[0] in "-*•" or s.endswith((".", ",", ";")):
            return False
        wanted = q.WANTED_HEADING.search(s) or q.OTHER_HEADING.search(s)
        return s.endswith(":") or bool(wanted) and len(s.split()) <= 7

    keep, active, found = [], False, False
    for line in (text or "").splitlines():
        if is_heading(line):
            active = bool(q.WANTED_HEADING.search(line))
            found = found or active
        if active and line.strip():
            keep.append(line.strip())
    out = "\n".join(keep) if found else re.sub(r"\n{2,}", "\n", (text or "").strip())
    return out[:cap]


def min_years(line: str) -> int | None:
    """The smallest years figure the line states ("3-5 years" -> 3, "at least five years" -> 5)."""
    m = q.YEARS_RE.search(line)
    if not m:
        return None
    first = re.match(r"\d{1,2}|[a-z]+", m.group(0).lower())
    if not first:
        return None
    tok = first.group(0)
    return int(tok) if tok.isdigit() else WORDS.get(tok)


def classify(lines: list[str]) -> tuple[str, int | None]:
    """(verdict, minimum): disqualify (a clear required minimum >= 3), ok, or unclear (alternatives like a degree)."""
    required = [ln for ln in lines if not ln.startswith("(preferred)")]
    figures = [(min_years(ln), ln) for ln in required]
    figures = [(n, ln) for n, ln in figures if n is not None]
    if not figures:
        return "ok", None
    top, top_line = max(figures, key=lambda f: f[0])
    if top >= DISQUALIFY_AT:
        # a degree-tiered list ("Bachelor's + 3 years / Master's + 1 year") or an "or" alternative is not clear-cut
        tiered = any(re.search(r"\b(master|phd|ph\.d)", ln, re.I) for ln in required)
        return ("unclear" if tiered or ALT_RE.search(top_line) else "disqualify"), top
    return "ok", top


def analyse(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        if str(r.get("status", "")).strip().lower() not in STATUSES:
            continue
        text = str(r.get("description", "") or "")
        lines = q.extract_experience_reqs(text, cap=10_000)
        if not lines:
            continue
        old = _old_trim(text)
        missed = [ln for ln in lines if ln.removeprefix("(preferred) ")[:60] not in old]
        if not missed:
            continue
        verdict, n = classify(missed)
        out.append({"row": r, "lines": missed, "verdict": verdict, "min": n})
    return out


def render(results: list[dict]) -> str:
    counts: dict[str, int] = {}
    for x in results:
        key = f"{x['verdict']}/{str(x['row'].get('status')).lower()}"
        counts[key] = counts.get(key, 0) + 1
    lines = ["# Experience recheck", "", "Counts: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())), "",
             "| job_key | status | fit | company | title | requirement lines | verdict |",
             "|---|---|---|---|---|---|---|"]
    order = {"disqualify": 0, "unclear": 1, "ok": 2}
    for x in sorted(results, key=lambda x: (order[x["verdict"]], str(x["row"].get("company")))):
        r = x["row"]
        reqs = " / ".join(x["lines"]).replace("|", "/")
        lines.append(f"| {r.get('job_key')} | {r.get('status')} | {r.get('fit_score', '')} | {r.get('company')} | "
                     f"{r.get('title')} | {reqs} | {x['verdict']} |")
    return "\n".join(lines) + "\n"


def apply_skips(jobs, results: list[dict], dry_run: bool, exclude: set[str] | None = None) -> int:
    n = 0
    exclude = exclude or set()
    for x in results:
        r = x["row"]
        if x["verdict"] != "disqualify" or str(r.get("status", "")).strip().lower() == "applied":
            continue
        if str(r.get("job_key", "")) in exclude:
            continue
        note = f"prefilter:experience>={x['min']} recheck:{RECHECK_TAG_DATE}"
        jobs.set(r, "status", "skip")
        jobs.set(r, "apply_notes", q._join(str(r.get("apply_notes", "") or "").strip(), note))
        n += 1
    jobs.flush(dry_run)
    return n


def main(argv: list[str] | None = None, sh=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dry-run", action="store_true", help="read and report only (the default without --apply)")
    p.add_argument("--apply", action="store_true", help="skip the disqualify rows in the Sheet")
    p.add_argument("--out", help="write the table to this file")
    p.add_argument("--exclude", nargs="*", default=[], metavar="JOB_KEY", help="never skip these rows")
    args = p.parse_args(argv)
    from jobbot.config import utf8_stdio

    utf8_stdio()
    if sh is None:
        from jobbot import config
        from jobbot.sinks.sheet import open_sheet

        config.load_env()
        sh = open_sheet()
    jobs = q.need_tab(sh, "Jobs")
    results = analyse(jobs.rows)
    text = render(results)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
    print(text.split("\n\n")[1] if not args.out else f"wrote {args.out}\n" + text.split("\n\n")[1])
    if args.apply:
        n = apply_skips(jobs, results, dry_run=args.dry_run, exclude=set(args.exclude))
        print(f"{'would skip' if args.dry_run else 'skipped'} {n} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
