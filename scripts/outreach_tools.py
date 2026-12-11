"""
Deterministic glue for the /find-contacts loop. No LLM calls; the model only searches and drafts.

    python -m scripts.outreach_tools todo [--max-companies 5] [--allow-example] [--dry-run]
    python -m scripts.outreach_tools validate DRAFTS_JSONL [--sheet] [--month-used N] [--out PATH]
    python -m scripts.outreach_tools pending-drafts [--out work/outreach/gmail_todo.json] [--dry-run]

todo: work/outreach_todo.jsonl (from `sheet outreach-export`) -> work/outreach/todo.json (top companies, one row
each, skipping companies with 2+ Outreach rows) and work/outreach/brief.md (name, schools, proof points, guide).
--allow-example works only together with --dry-run. These files are scratch under work/, so a dry run writes them.
validate: checks drafts against brief.md; prints problems per line; writes work/outreach/drafts.valid.jsonl
(valid rows only, channel = email if email else linkedin, drafted_on = today). Exit 2 when any row has a problem.
pending-drafts: Sheet read; lists Gmail drafts still to create (initial and due follow-ups). Never sends mail.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobbot import jobqueue as q  # noqa: E402
from scripts.rating_tools import EXAMPLE_NAME, ToolError, posix_rel, read_jsonl, write_jsonl  # noqa: E402

ROOT = q.ROOT
MAX_COMPANIES = 5
MAX_PER_COMPANY = 2
EXISTING_CAP = 2
EMAIL_WORDS = 90
FOLLOWUP_WORDS = 60
LINKEDIN_CHARS = 300
NOTE_CHARS = 200
NOTE_MONTHLY = 3
PROOF_POINTS = 2
NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")
LINK_RE = re.compile(r"https?://|www\.", re.I)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
APPLIED_RE = re.compile(r"\bI(?:'ve| have)? (?:just |recently )?applied\b|\bmy application\b", re.I)
TEXT_FIELDS = ("email_subject", "draft_note", "linkedin_message", "connection_note", "draft_followup")


def out_dir(work: Path) -> Path:
    return work / "outreach"


# ── todo / brief ─────────────────────────────────────────────────────────────

def build_outreach_brief(profile: dict, master: dict, guide: str, todo: list[dict]) -> str:
    L = ["# Outreach brief", "", f"Name: {profile.get('name', '')}", "", "## Schools"]
    L += [f"- {e.get('school', '')}" for e in profile.get("education", []) if e.get("school")]
    L += ["", "## Proof points (use at most one per message; no other facts or numbers)"]
    points = [b["text"] for kind in ("roles", "projects") for item in master.get(kind, [])
              for b in item.get("bullets", [])[:1]][:PROOF_POINTS]
    L += [f"- {str(t).strip()}" for t in points] or ["- none"]
    L += ["", "## Targets (job_key | company | role, best first)"]
    L += [f"- {t.get('job_key', '')} | {t.get('company', '')} | {t.get('title', '')}" for t in todo]
    L += ["", "## Limits",
          f"- Email body at most {EMAIL_WORDS} words and one link; LinkedIn message at most {LINKEDIN_CHARS} "
          f"characters; connection note at most {NOTE_CHARS} characters, only for the month's top {NOTE_MONTHLY}; "
          f"follow-up at most {FOLLOWUP_WORDS} words.",
          f"- At most {MAX_PER_COMPANY} contacts per company and {MAX_COMPANIES} companies per run.",
          "- Do not say you applied unless the row's status is applied.", "", "## Guide", "", guide.strip(), ""]
    return "\n".join(L)


def cmd_todo(work: Path, max_companies: int, allow_example: bool, dry: bool, loaders=None) -> dict:
    from jobbot import candidate

    if allow_example and not dry:
        raise ToolError("--allow-example is only valid together with --dry-run")
    rows = read_jsonl(work / "outreach_todo.jsonl")
    load_profile, load_master, load_guide = loaders or (
        candidate.load_profile, candidate.load_master, lambda: candidate.load_text("outreach_guide.md"))
    profile = load_profile()
    if str(profile.get("name", "")).strip() == EXAMPLE_NAME and not allow_example:
        raise ToolError("candidate files are the committed example (Alex Example). Create candidate/ with your "
                        "own files, or pass --allow-example with --dry-run.")
    rows.sort(key=lambda r: q.num(r.get("priority")) or 0.0, reverse=True)
    seen: set[str] = set()
    chosen: list[dict] = []
    for r in rows:
        co = str(r.get("company", "")).strip().lower()
        if not co or co in seen or int(q.num(r.get("outreach_count")) or 0) >= EXISTING_CAP:
            continue
        seen.add(co)
        chosen.append(r)
        if len(chosen) >= max_companies:
            break
    d = out_dir(work)
    d.mkdir(parents=True, exist_ok=True)
    (d / "todo.json").write_text(json.dumps(chosen, ensure_ascii=False, indent=2), encoding="utf-8")
    (d / "brief.md").write_text(build_outreach_brief(profile, load_master(), load_guide(), chosen),
                                encoding="utf-8")
    return {"companies": len(chosen), "todo": posix_rel(d / "todo.json", work.parent),
            "brief": posix_rel(d / "brief.md", work.parent)}


# ── validate ─────────────────────────────────────────────────────────────────

def brief_schools(text: str) -> list[str]:
    out, on = [], False
    for ln in text.splitlines():
        if ln.startswith("## "):
            on = ln[3:].strip().lower() == "schools"
        elif on and ln.startswith("- "):
            out.append(ln[2:].strip())
    return [s for s in out if s]


def brief_numbers(text: str) -> set[str]:
    """Numbers a draft may use: those in the schools, proof points and targets sections only."""
    keep, on = [], False
    for ln in text.splitlines():
        if ln.startswith("## "):
            on = ln[3:].strip().lower().split(" ")[0] in ("schools", "proof", "targets")
        elif on:
            keep.append(ln)
    return numbers("\n".join(keep))


def numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in NUM_RE.findall(text or "")}


def words(text: str) -> int:
    return len(str(text or "").split())


def _is_linkedin_profile(url: str) -> bool:
    try:
        u = urlparse(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return (host == "linkedin.com" or host.endswith(".linkedin.com")) and u.path.startswith("/in/")


def check_row(rec: dict, schools: list[str], brief_nums: set[str], status: str | None) -> list[str]:
    if not isinstance(rec, dict):
        return ["not an object"]
    probs: list[str] = []
    for k in ("job_key", "company", "name", "role", "profile_url", "tie", "email", "email_source",
              *TEXT_FIELDS):
        if rec.get(k) is not None and not isinstance(rec[k], str):
            probs.append(f"{k} must be a string")
    if probs:
        return probs
    g = {k: str(rec.get(k) or "").strip() for k in ("job_key", "company", "name", "profile_url", "tie", "email",
                                                    *TEXT_FIELDS)}
    if not g["job_key"] or not g["company"]:
        probs.append("job_key and company are required")
    if not g["name"] or not (g["profile_url"] or g["email"]):
        probs.append("needs a name and a profile_url or email")
    if g["profile_url"] and not _is_linkedin_profile(g["profile_url"]):
        probs.append("profile_url must be a linkedin.com/in/... URL")
    if g["email"] and not EMAIL_RE.match(g["email"]):
        probs.append("email is not a valid address")
    if g["tie"] and not any(s.lower() in g["tie"].lower() for s in schools):
        probs.append("tie must mention one of the brief's schools")
    if g["email"] and not (g["email_subject"] and g["draft_note"]):
        probs.append("an email contact needs email_subject and draft_note")
    if not g["email"] and not g["linkedin_message"]:
        probs.append("a LinkedIn-only contact needs linkedin_message")
    if words(g["draft_note"]) > EMAIL_WORDS:
        probs.append(f"draft_note is {words(g['draft_note'])} words (max {EMAIL_WORDS})")
    if len(LINK_RE.findall(g["draft_note"])) > 1:
        probs.append("draft_note has more than one link")
    if len(g["linkedin_message"]) > LINKEDIN_CHARS:
        probs.append(f"linkedin_message is {len(g['linkedin_message'])} chars (max {LINKEDIN_CHARS})")
    if len(g["connection_note"]) > NOTE_CHARS:
        probs.append(f"connection_note is {len(g['connection_note'])} chars (max {NOTE_CHARS})")
    if words(g["draft_followup"]) > FOLLOWUP_WORDS:
        probs.append(f"draft_followup is {words(g['draft_followup'])} words (max {FOLLOWUP_WORDS})")
    allowed = brief_nums | numbers(str(rec.get("role") or ""))
    for f in TEXT_FIELDS:
        bad = sorted(numbers(g[f]) - allowed)
        if bad:
            probs.append(f"{f} has number(s) not in the brief: {', '.join(bad)}")
    if status is not None and status != "applied":
        for f in TEXT_FIELDS:
            if APPLIED_RE.search(g[f]):
                probs.append(f"{f} says the candidate applied but the job status is {status or 'unknown'}")
                break
    return probs


TWO_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu"}
ATS_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com", "myworkdayjobs.com", "myworkdaysite.com",
             "smartrecruiters.com", "workable.com", "icims.com", "jobvite.com", "ycombinator.com",
             "workatastartup.com", "linkedin.com", "indeed.com", "breezy.hr", "bamboohr.com", "taleo.net")


def registrable(host: str) -> str:
    """Registrable domain of a host or email domain: acme.com, acme.co.uk (a small heuristic, no PSL)."""
    h = str(host or "").strip().lower().rstrip(".").split("@")[-1].split(":")[0]
    labels = [x for x in h.split(".") if x]
    if len(labels) >= 3 and labels[-2] in TWO_LEVEL and len(labels[-1]) == 2:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def company_domains(job_key: str, todo: dict[str, dict], rec: dict) -> set[str]:
    """Registrable domains this contact's email may use: todo.json `domain`, the draft's own `domain`, and the
    job URL host unless that is an ATS/job-board host (which says nothing about the company's mail domain)."""
    row = todo.get(job_key) or {}
    out = {registrable(d) for d in (row.get("domain"), rec.get("domain")) if str(d or "").strip()}
    host = (urlparse(str(row.get("url") or "")).hostname or "").lower()
    if host and not any(host == a or host.endswith("." + a) for a in ATS_HOSTS):
        out.add(registrable(host))
    out.discard("")
    return out


def load_todo(work: Path) -> dict[str, dict]:
    try:
        data = json.loads((out_dir(work) / "todo.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(r.get("job_key")): r for r in data if isinstance(r, dict)} if isinstance(data, list) else {}


def existing_company_counts(sh) -> dict[str, int]:
    tab = q.open_tab(sh, "Outreach")
    counts: dict[str, int] = {}
    for r in tab.rows if tab else []:
        co = str(r.get("company", "")).strip().lower()
        counts[co] = counts.get(co, 0) + 1
    return counts


def month_used_from_sheet(sh, today: date) -> int:
    tab = q.open_tab(sh, "Outreach")
    month = today.strftime("%Y-%m")
    return sum(1 for r in (tab.rows if tab else [])
               if str(r.get("connection_note", "")).strip() and str(r.get("drafted_on", "")).startswith(month))


def job_statuses(sh) -> dict[str, str]:
    tab = q.open_tab(sh, "Jobs")
    return {r["job_key"]: str(r.get("status", "")).strip().lower() for r in (tab.rows if tab else [])}


def cmd_validate(src: Path, work: Path, month_used: int = 0, sh=None, out: Path | None = None,
                 today: date | None = None) -> dict:
    today = today or q.local_date(q.now())
    brief_file = out_dir(work) / "brief.md"
    if not brief_file.is_file():
        raise ToolError(f"{brief_file} not found; run `outreach_tools todo` first")
    brief = brief_file.read_text(encoding="utf-8")
    schools, brief_nums = brief_schools(brief), brief_numbers(brief)
    if sh is not None:
        month_used = month_used_from_sheet(sh, today)
    statuses = job_statuses(sh) if sh is not None else {}
    existing = existing_company_counts(sh) if sh is not None else {}
    todo = load_todo(work)
    recs = read_jsonl(src)
    problems: dict[int, list[str]] = {}
    for i, rec in enumerate(recs, 1):
        status = statuses.get(str(rec.get("job_key"))) if sh is not None else None
        probs = check_row(rec, schools, brief_nums, status)
        email = str(rec.get("email") or "").strip() if isinstance(rec, dict) else ""
        if not probs and email:
            allowed = company_domains(str(rec.get("job_key")), todo, rec)
            if allowed and registrable(email) not in allowed:
                probs.append("email domain not company")
        if probs:
            problems[i] = probs
    per_co: dict[str, int] = {}
    for i, rec in enumerate(recs, 1):
        co = str(rec.get("company", "")).strip().lower()
        per_co[co] = per_co.get(co, 0) + 1
        if per_co[co] + existing.get(co, 0) > MAX_PER_COMPANY:
            problems.setdefault(i, []).append(
                f"more than {MAX_PER_COMPANY} contacts for {rec.get('company')} "
                f"({existing.get(co, 0)} already in the Outreach tab)")
    if len(per_co) > MAX_COMPANIES:
        problems.setdefault(len(recs), []).append(f"more than {MAX_COMPANIES} companies in the file")
    slots = max(0, NOTE_MONTHLY - month_used)
    noted = sorted((i for i, r in enumerate(recs, 1) if str(r.get("connection_note") or "").strip()),
                   key=lambda i: -(q.num(recs[i - 1].get("priority")) or 0.0))
    for i in noted[slots:]:
        problems.setdefault(i, []).append(f"connection_note over the monthly cap ({NOTE_MONTHLY}; {month_used} used)")
    valid = [{**r, "channel": "email" if str(r.get("email") or "").strip() else "linkedin",
              "drafted_on": today.isoformat()} for i, r in enumerate(recs, 1) if i not in problems]
    dest = out or out_dir(work) / "drafts.valid.jsonl"
    write_jsonl(dest, valid)
    return {"total": len(recs), "valid": len(valid), "problems": problems, "out": posix_rel(dest, work.parent)}


# ── pending-drafts ───────────────────────────────────────────────────────────

def pending_drafts(sh, today: date | None = None) -> list[dict]:
    tab = q.need_tab(sh, "Outreach")
    due = {(d["job_key"], str(d["name"]).strip().lower()) for d in q.followups(sh, today)}
    out: list[dict] = []
    for r in tab.rows:
        email = str(r.get("email", "")).strip()
        if str(r.get("channel", "")).strip().lower() != "email" or not email:
            continue
        status = str(r.get("status", "")).strip().lower()
        if status == "drafted" and not str(r.get("gmail_draft_id", "")).strip():
            out.append({"job_key": r["job_key"], "name": r.get("name", ""), "email": email,
                        "subject": r.get("email_subject", ""), "body": r.get("draft_note", ""), "kind": "initial"})
        elif ((r["job_key"], str(r.get("name", "")).strip().lower()) in due
              and str(r.get("draft_followup", "")).strip()
              and not str(r.get("followup_draft_id", "")).strip()):
            subject = str(r.get("email_subject", "")).strip()
            out.append({"job_key": r["job_key"], "name": r.get("name", ""), "email": email,
                        "subject": f"Re: {subject}" if subject else "Following up",
                        "body": r.get("draft_followup", ""), "kind": "followup"})
    return out


# ── CLI ──────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="outreach_tools", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--work-dir", type=Path, default=ROOT / "work")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("todo")
    sp.add_argument("--max-companies", type=int, default=MAX_COMPANIES)
    sp.add_argument("--allow-example", action="store_true", help="allow the example candidate (dry runs only)")
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("validate")
    sp.add_argument("drafts", type=Path)
    sp.add_argument("--sheet", action="store_true", help="read the Sheet for the monthly note count and job status")
    sp.add_argument("--month-used", type=int, default=0, help="connection notes already used this month")
    sp.add_argument("--out", type=Path, default=None)
    sp = sub.add_parser("pending-drafts")
    sp.add_argument("--out", type=Path, default=None, help="default: work/outreach/gmail_todo.json")
    sp.add_argument("--dry-run", action="store_true", help="print only; write nothing")
    return p


def main(argv: list[str] | None = None, sh=None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    args = build_parser().parse_args(argv)
    work = args.work_dir
    try:
        if args.cmd == "todo":
            print(json.dumps(cmd_todo(work, args.max_companies, args.allow_example, args.dry_run), indent=2))
            return 0
        if args.cmd == "validate":
            if args.sheet and sh is None:
                sh = _open_sheet()
            rep = cmd_validate(args.drafts, work, args.month_used, sh if args.sheet else None, args.out)
            for i, probs in sorted(rep["problems"].items()):
                for pr in probs:
                    print(f"line {i}: {pr}", file=sys.stderr)
            print(f"{rep['valid']} of {rep['total']} drafts valid -> {rep['out']}")
            return 2 if rep["problems"] else 0
        sh = sh or _open_sheet()
        items = pending_drafts(sh)
        dest = args.out or out_dir(work) / "gmail_todo.json"
        if not args.dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"{'[dry-run] ' if args.dry_run else ''}{len(items)} Gmail drafts pending"
              + ("" if args.dry_run else f" -> {posix_rel(dest, work.parent)}"))
        return 0
    except ToolError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - candidate, Sheet and IO errors become one line for the skill
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _open_sheet():
    from jobbot import config
    from jobbot.sinks.sheet import open_sheet

    config.load_env()
    return open_sheet()


if __name__ == "__main__":
    sys.exit(main())
