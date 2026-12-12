"""
Deterministic glue for the supervised /apply-batch session. No LLM calls; the applier only drives the browser.

    python -m scripts.apply_tools prepare CLAIM_JSON [--allow-example] [--resume PATH] [--dry-run]
    python -m scripts.apply_tools check-url PACKET_DIR_OR_KEY URL
    python -m scripts.apply_tools record RESULT_JSON [--dry-run] [--force]
    python -m scripts.apply_tools presubmit RESULT_JSON
    python -m scripts.apply_tools check RESULT_JSON [--packet PATH]
    python -m scripts.apply_tools review JOB_KEY --verdict go|fix|skip [--fixed "a;b"] [--critical "a;b"]
                                  [--note TEXT] [--dry-run-session] [--post-submit]
    python -m scripts.apply_tools scorecard [--min-n 10] [--min-accuracy 0.95] [--json]
    python -m scripts.apply_tools audit [--rate R] [--seed S]
    python -m scripts.apply_tools account SITE [--created] [--dry-run]     (alias: workday-account)
    python -m scripts.apply_tools account-wall PACKET_DIR_OR_KEY URL [--dry-run]
    python -m scripts.apply_tools efficiency [--days 14] [--out work/apply/efficiency.md] [--dry-run]
    python -m scripts.apply_tools accounts-needed [--json]               (alias: workday-accounts-needed)

Files: work/apply/<safe_key>/{claim.json, packet.md, result.json, presubmit.md}; records go to
applications/<safe_key>.md (work/applications_dry/ with --dry-run).
--dry-run: prepare marks the packet "dry" (no final Submit, no auto-submit) and may use a dry-run resume;
record writes under work/applications_dry. --allow-example only works together with --dry-run.
Exit codes: 0 ok, 1 unexpected error, 2 validation error, 4 check-url deny, 5 check failed,
6 account: no account recorded for that site.
work/apply/reviews.jsonl holds Rish's grading (one JSON line per review); scorecard reads it.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import random
import re
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobbot import jobqueue as q  # noqa: E402
from scripts.rating_tools import EXAMPLE_NAME, ToolError, posix_rel, safe_key  # noqa: E402

ROOT = q.ROOT
KNOWN_ATS_DOMAINS = (
    "greenhouse.io", "lever.co", "ashbyhq.com", "myworkdayjobs.com", "myworkdaysite.com", "workday.com",
    "smartrecruiters.com", "workable.com", "icims.com", "taleo.net", "successfactors.com", "successfactors.eu",
    "jobvite.com", "bamboohr.com", "recruitee.com", "teamtailor.com", "personio.de", "personio.com", "breezy.hr",
    "jazzhr.com", "applytojob.com", "rippling.com", "dover.com", "wellfound.com", "ycombinator.com",
    "workatastartup.com",
)
MAIL_HOST = "mail.google.com"  # always denied in the browser
SECOND_LEVEL = {"co", "com", "org", "gov", "ac", "net", "edu"}
STATUSES = ("applied", "needs_human", "dry_done", "awaiting_go")
SOURCES = ("profile", "answer_bank", "rish", "resume", "generated")
RESULT_KEYS = {"job_key", "status", "company", "title", "url", "ats", "resume", "cover_letter", "fields",
               "free_text", "questions_added", "confirmation", "reason", "actions", "submitted_at",
               "auto_submitted"}
PRESUBMIT_MAX_LINES = 40
MAX_ACTIONS = 40
ACTION_CAPS = {"default": MAX_ACTIONS, "workday": 70}
ACCOUNTS_LEDGER = "accounts.jsonl"
LEGACY_LEDGER = "workday_accounts.jsonl"
WALLS_FILE = "account_walls.jsonl"
LONG_ANSWER = 1500
CRITICAL_RE = re.compile(
    r"authoriz|sponsor|visa|citizen|work permit|right to work|salary|compensation|pay expect|gender|race|ethnic|"
    r"hispanic|veteran|disab|pronoun|relocat|start date|clearance", re.I)
DECLINE_RE = re.compile(r"decline|prefer not|don.?t wish|do not wish|choose not", re.I)
ANSWER_CHARS = 300


# ── URL allow-list ───────────────────────────────────────────────────────────

def _norm_host(host: str) -> str:
    """Lowercased, trailing-dot-stripped, IDNA-encoded host; "" when it cannot be encoded."""
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return ""
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return ""


def _host(url: str) -> str:
    try:
        return _norm_host(urlparse(url).hostname or "")
    except ValueError:
        return ""


def registrable(host: str) -> str:
    """Last two labels of a host; three for co.uk / com.au style suffixes."""
    labels = [x for x in host.split(".") if x]
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _under(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*")


def url_allowed(url: str, job_url: str, ats: str) -> tuple[bool, str]:
    """Strict: Chrome treats backslash as slash and ignores tabs/newlines, so anything odd is refused outright."""
    if not isinstance(url, str) or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in url):
        return False, "URL contains a backslash, whitespace or control character"
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return False, "unparseable URL"
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return False, f"scheme {scheme or 'none'!r} not allowed"
    if "@" in parsed.netloc:
        return False, "URL with userinfo is not allowed"
    if port not in (None, 80, 443):
        return False, f"port {port} is not allowed"
    raw_host = (parsed.hostname or "").rstrip(".")
    if not raw_host:
        return False, "URL has no host"
    host = _norm_host(raw_host)
    if not host:
        return False, "host is not IDNA-encodable"
    if "[" in parsed.netloc or not HOST_RE.fullmatch(host):
        return False, "host is not a plain DNS name"
    try:
        ipaddress.ip_address(host)
        return False, "IP-literal hosts are not allowed"
    except ValueError:
        pass
    if host.rsplit(".", 1)[-1].isdigit():
        return False, "numeric host is not allowed"
    if _under(host, "linkedin.com"):
        return False, "linkedin.com is never allowed"
    if _under(host, MAIL_HOST):
        return False, "mail is read by the supervisor via the Gmail connector, never in the browser"
    job_host = _host(job_url)
    if job_host and registrable(host) == registrable(job_host):
        return True, "same domain as the job posting"
    for dom in KNOWN_ATS_DOMAINS:
        if _under(host, dom):
            return True, f"known ATS domain {dom}"
    return False, f"{host} is not the job's domain or a known ATS domain"


def allowed_domains(job_url: str, ats: str) -> list[str]:
    out = [registrable(_host(job_url))] if _host(job_url) else []
    out += [d for d in KNOWN_ATS_DOMAINS if d not in out]
    return out


# ── paths and small helpers ──────────────────────────────────────────────────

def apply_dir(work: Path, key: str) -> Path:
    return work / "apply" / safe_key(key)


def one_line(value, limit: int = 0) -> str:
    s = re.sub(r"\s+", " ", str(value if value is not None else "")).strip()
    return s[:limit] if limit else s


def _read_json(path: Path, what: str):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ToolError(f"{what} {path} not readable: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ToolError(f"{what} {path} is not valid JSON ({exc})") from exc


def _resolve_file(raw: str, root: Path) -> Path:
    p = Path(raw).expanduser()
    return (p if p.is_absolute() else root / p).resolve()


def _inside(p: Path, *bases: Path) -> bool:
    return any(p.is_relative_to(b.resolve()) for b in bases)


def resolve_resume(explicit: Path | None, row_value: str, dry: bool, work: Path, root: Path) -> Path:
    """The resume must be a .pdf inside <root>/resumes or <work> (dry runs may also use <root>/tests)."""
    allowed = [root / "resumes", work] + ([root / "tests"] if dry and explicit else [])
    tried: list[str] = []
    cands: list[Path] = []
    if explicit:
        cands.append(_resolve_file(str(explicit), Path.cwd()))
    elif str(row_value or "").strip():
        cands.append(_resolve_file(str(row_value).strip(), root))
    for p in cands:
        tried.append(str(p))
        if p.suffix.lower() != ".pdf" or not p.is_file():
            continue
        if not _inside(p, *allowed):
            raise ToolError(f"resume {p} must be inside {root / 'resumes'} or {work}")
        return p
    if dry and not explicit:
        pdfs = [f for d in ("resumes_dry", "base_dry") for f in (work / d).rglob("*.pdf")]
        if pdfs:
            return max(pdfs, key=lambda f: f.stat().st_mtime).resolve()
        tried.append(f"newest PDF under {work / 'resumes_dry'} or {work / 'base_dry'}")
    raise ToolError(f"resume not found or not a .pdf (tried: {'; '.join(tried) or 'no resume_file on the row'})")


def resolve_cover(row_value: str, root: Path, work: Path | None = None) -> Path | None:
    raw = str(row_value or "").strip()
    if not raw:
        return None
    p = _resolve_file(raw, root)
    if p.suffix.lower() not in (".pdf", ".txt"):
        raise ToolError(f"cover letter must be a .pdf or .txt: {p}")
    if not _inside(p, root / "resumes", work if work is not None else root / "work"):
        raise ToolError(f"cover letter {p} must be inside {root / 'resumes'} or {work or root / 'work'}")
    if not p.is_file():
        raise ToolError(f"cover letter not found: {p}")
    return p


# ── workday tenant and account ledger ────────────────────────────────────────

def workday_tenant(url: str) -> str:
    """Tenant of a Workday job URL: the *.myworkdayjobs.com subdomain, or the myworkdaysite.com path tenant."""
    host = _host(url)
    if _under(host, "myworkdayjobs.com"):
        labels = host.split(".")
        return labels[0] if len(labels) > 2 else ""
    if _under(host, "myworkdaysite.com"):
        parts = [x for x in urlparse(url).path.split("/") if x]
        lowered = [x.lower() for x in parts]
        if "recruiting" in lowered and lowered.index("recruiting") + 1 < len(parts):
            return parts[lowered.index("recruiting") + 1].lower()
    return ""


GUEST_ATS = ("greenhouse", "lever", "ashby", "workable", "breezy", "applytojob", "bamboohr", "recruitee",
             "teamtailor", "jobvite", "smartrecruiters")
SITE_RE = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,79}")
SITE_LABELS = {"icims": "iCIMS", "taleo": "Taleo", "oracle": "Oracle", "sf": "SuccessFactors", "ukg": "UKG",
               "dayforce": "Dayforce", "adp": "ADP", "eightfold": "Eightfold"}
# big-tech single-account sites: host (or parent domain) -> account id
SINGLE_ACCOUNT_HOSTS = {"amazon.jobs": "amazon.jobs", "careers.microsoft.com": "microsoft.com",
                        "jobs.careers.microsoft.com": "microsoft.com", "jobs.apple.com": "apple.com",
                        "careers.google.com": "google.com", "metacareers.com": "metacareers.com",
                        "jobs.bytedance.com": "bytedance.com", "lifeattiktok.com": "lifeattiktok.com",
                        "higher.gs.com": "gs.com"}
LANG_RE = re.compile(r"[a-z]{2}(-[a-z]{2})?")


def _clean_id(value: str) -> str:
    return re.sub(r"[^a-z0-9_.-]", "", str(value).strip().lower())


def account_site(url: str, ats: str = "") -> str | None:
    """Stable id of the login site a job's application needs, or None for guest-apply ATSs and unknown hosts.
    Workday keeps the bare tenant (existing ledger ids); the others are `kind:name` or a registrable domain."""
    if str(ats or "").strip().lower() in GUEST_ATS:
        return None
    host = _host(url)
    if not host:
        return None
    tenant = workday_tenant(url)
    if tenant:
        return tenant
    parts = [x for x in urlparse(url).path.split("/") if x]
    query = {k.lower(): v[0] for k, v in urllib.parse.parse_qs(urlparse(url).query).items() if v}
    first = host.split(".")[0]
    site = None
    if _under(host, "icims.com") and host != "icims.com":
        site = f"icims:{_clean_id(first)}"
    elif _under(host, "taleo.net") and host != "taleo.net":
        site = f"taleo:{_clean_id(first)}"
    elif _under(host, "oraclecloud.com") and host != "oraclecloud.com":
        site = f"oracle:{_clean_id(first)}"
    elif any(_under(host, d) for d in ("successfactors.com", "successfactors.eu", "sapsf.com", "sapsf.eu")):
        site = f"sf:{_clean_id(query.get('company') or first)}"
    elif _under(host, "ultipro.com") and host.startswith("recruiting") and parts:
        site = f"ukg:{_clean_id(parts[0])}"
    elif host == "jobs.dayforcehcm.com" and parts:
        seg = parts[1] if len(parts) > 1 and LANG_RE.fullmatch(parts[0].lower()) else parts[0]
        site = f"dayforce:{_clean_id(seg)}"
    elif host == "workforcenow.adp.com" and query.get("cid"):
        site = f"adp:{_clean_id(query['cid'])}"
    elif _under(host, "eightfold.ai") and host != "eightfold.ai":
        site = f"eightfold:{_clean_id(first)}"
    elif host in ("www.google.com", "google.com") and parts[:2] == ["about", "careers"]:
        site = "google.com"
    else:
        for dom, ident in SINGLE_ACCOUNT_HOSTS.items():
            if _under(host, dom):
                site = ident
                break
    if site and SITE_RE.fullmatch(site) and not site.endswith(":"):
        return site
    return None


def site_label(site: str, ats: str = "") -> str:
    """Human label of the login system: Workday, iCIMS, ... or the domain itself for single-account sites."""
    kind = site.split(":", 1)[0] if ":" in site else ""
    if kind in SITE_LABELS:
        return SITE_LABELS[kind]
    if "." in site:
        return site
    return "Workday" if str(ats).strip().lower() in ("workday", "") else str(ats).strip().capitalize()


def _ledger(work: Path) -> Path:
    return work / "apply" / ACCOUNTS_LEDGER


def _read_ids(path: Path, key: str) -> set[str]:
    out: set[str] = set()
    if not path.is_file():
        return out
    for ln in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            continue
        val = (rec.get(key) or rec.get("tenant")) if isinstance(rec, dict) else None
        if str(val or "").strip():
            out.add(str(val).strip().lower())
    return out


def accounts(work: Path) -> set[str]:
    """Account site ids with a ledger entry (lowercase): accounts.jsonl plus the legacy workday_accounts.jsonl."""
    return _read_ids(_ledger(work), "site") | _read_ids(work / "apply" / LEGACY_LEDGER, "tenant")


def workday_accounts(work: Path) -> set[str]:
    return accounts(work)


def account_exists(work: Path, site: str) -> bool:
    return bool(site) and site.lower() in accounts(work)


workday_account_exists = account_exists


def _wall_key(url: str) -> str:
    host = _host(url)
    if any(_under(host, d) for d in KNOWN_ATS_DOMAINS):
        seg = next((x for x in urlparse(url).path.split("/") if x and not LANG_RE.fullmatch(x.lower())), "")
        return f"{host}/{seg.lower()}" if seg else host
    return registrable(host)


def account_walls(work: Path) -> dict[str, str]:
    """wall key (registrable domain, or ATS host/first path segment) -> site id, from account_walls.jsonl."""
    path = work / "apply" / WALLS_FILE
    out: dict[str, str] = {}
    if path.is_file():
        for ln in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and rec.get("key") and rec.get("site"):
                out[str(rec["key"])] = str(rec["site"]).lower()
    return out


def resolve_site(url: str, ats: str, walls: dict[str, str]) -> str | None:
    """The row's account site: predicted from the URL, else learned from an account wall on that host."""
    if not _host(url):
        return None
    return account_site(url, ats) or walls.get(_wall_key(url))


def accounts_needed(rows: list[dict], work: Path) -> list[dict]:
    """Login sites of ready rows with no ledger entry: site, company, jobs, best_priority, example_url, ats.
    Includes sites learned from account_walls.jsonl. Sorted by waiting jobs, then best priority. Pure."""
    have = accounts(work)
    walls = account_walls(work)
    groups: dict[str, list[dict]] = {}
    for r in rows:
        if str(r.get("status", "")).strip().lower() != "ready":
            continue
        site = resolve_site(str(r.get("url", "")), str(r.get("ats", "")), walls)
        if site and site not in have:
            groups.setdefault(site, []).append(r)
    out = []
    for site, rs in groups.items():
        rs = sorted(rs, key=lambda r: -(q.num(r.get("priority")) if q.num(r.get("priority")) is not None
                                        else float("-inf")))
        pri = q.num(rs[0].get("priority"))
        out.append({"site": site, "tenant": site, "company": one_line(rs[0].get("company")), "jobs": len(rs),
                    "best_priority": pri, "example_url": str(rs[0].get("url", "")),
                    "urls": [str(r.get("url", "")) for r in rs],
                    "ats": site_label(site, str(rs[0].get("ats", ""))),
                    "kind": "workday" if workday_tenant(str(rs[0].get("url", ""))) else site.split(":")[0]})
    out.sort(key=lambda t: (-t["jobs"], -(t["best_priority"] if t["best_priority"] is not None else float("-inf")),
                            t["site"]))
    return out


def workday_accounts_needed(rows: list[dict], work: Path) -> list[dict]:
    return [n for n in accounts_needed(rows, work) if n["kind"] == "workday"]


def rows_without_account(rows: list[dict], work: Path) -> set[str]:
    """job_keys of rows whose login site has no ledger entry."""
    have, walls = accounts(work), account_walls(work)
    out = set()
    for r in rows:
        site = resolve_site(str(r.get("url", "")), str(r.get("ats", "")), walls)
        if site and site not in have:
            out.add(r["job_key"])
    return out


def cmd_account(work: Path, site: str, created: bool, dry: bool) -> tuple[bool, str]:
    """Without --created: (exists, text). With it: records the site id (never an email or password)."""
    site = site.strip().lower()
    if not SITE_RE.fullmatch(site):
        raise ToolError(f"bad account site {site!r}")
    if not created:
        ok = account_exists(work, site)
        return ok, "exists" if ok else "none"
    if account_exists(work, site):
        return True, "exists (already recorded)"
    if dry:
        return True, f"[dry-run] would record account site {site}"
    path = _ledger(work)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"site": site, "created_at": q.iso(q.now())}) + "\n")
    return True, f"recorded account site {site}"


cmd_workday_account = cmd_account


def cmd_account_wall(work: Path, target: str, url: str, dry: bool = False) -> str:
    """The applier hit a sign-in wall on a site with no ledger entry: record the site (from the URL), return its id."""
    d = Path(target)
    if not d.is_dir():
        named = work / "apply" / target
        d = named if (named / "claim.json").is_file() else apply_dir(work, target)
    claim_file = d / "claim.json"
    if not claim_file.is_file():
        raise ToolError(f"{claim_file} not found; run prepare first")
    claim = _read_json(claim_file, "claim file")
    ok, why = url_allowed(url, str(claim.get("url", "")), str(claim.get("ats", "")))
    if not ok:
        raise ToolError(f"URL denied: {why}")
    site = account_site(url, str(claim.get("ats", ""))) or _wall_key(url).replace("/", ":")
    if not SITE_RE.fullmatch(site):
        raise ToolError(f"cannot derive a site id from {url}")
    key = _wall_key(url)
    if not dry and account_walls(work).get(key) != site:
        path = work / "apply" / WALLS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"site": site, "key": key, "job_key": str(claim.get("job_key", "")),
                                 "at": q.iso(q.now())}) + "\n")
    return site


def action_cap(targets: dict, ats: str) -> int:
    caps = {**ACTION_CAPS, **{str(k).lower(): v for k, v in (targets.get("action_cap") or {}).items()}}
    cap = caps.get(str(ats).strip().lower(), caps["default"])
    return int(cap) if isinstance(cap, (int, float)) and not isinstance(cap, bool) and cap > 0 else MAX_ACTIONS


# ── prepare ──────────────────────────────────────────────────────────────────

def _regions(claim: dict) -> list[str]:
    regs = [r.strip().lower() for r in str(claim.get("region") or "").split(",") if r.strip()]
    regs = [r for r in regs if r in ("us", "europe")]
    return regs or ["us", "europe"]


def _kv(d: dict) -> str:
    return ", ".join(f"{k}: {v}" for k, v in d.items() if v not in (None, ""))


def form_facts(profile: dict, regions: list[str]) -> list[str]:
    parts = str(profile.get("name", "")).split()
    first, last = (parts[0] if parts else ""), (parts[-1] if len(parts) > 1 else "")
    facts = [f"First name: {first}", f"Last name: {last}", f"Full name: {profile.get('name', '')}",
             f"Email: {profile.get('email', '')}", f"Phone: {profile.get('phone', '')}",
             f"Location: {profile.get('location', '')}"]
    facts += [f"{k.capitalize()}: {v}" for k, v in (profile.get("links") or {}).items() if v]
    for e in profile.get("education", []):
        facts.append("Education: " + _kv({"school": e.get("school"), "degree": e.get("degree"),
                                          "field": e.get("field"), "start": e.get("start"), "end": e.get("end"),
                                          "gpa": e.get("gpa")}))
    facts.append(f"Start date: {profile.get('start_date', '')}")
    reloc = profile.get("relocation") or {}
    facts.append(f"Relocation: {'willing' if reloc.get('willing') else 'not stated'}. {reloc.get('note', '')}".strip())
    facts.append(f"Remote preference: {profile.get('remote_preference', '')}")
    wa = profile.get("work_authorization") or {}
    for reg in regions:
        facts.append(f"Work authorization ({reg}): " + _kv(wa.get(reg) or {}))
    eeo = profile.get("eeo") or {}
    for key in ("gender", "race", "veteran", "disability"):
        val = str(eeo.get(key, "decline")).strip()
        facts.append(f"EEO {key}: " + ("Decline to self-identify" if val.lower() in ("", "decline") else val))
    facts.append(f"Salary answer: {(profile.get('salary_answer') or {}).get('text', '')}")
    return [one_line(f) for f in facts]


def build_packet(claim: dict, profile: dict, bank: str, resume: Path, cover: Path | None, dry: bool,
                 auto_submit: bool, cap: int = MAX_ACTIONS, tenant_line: str = "") -> str:
    regions = _regions(claim)
    L = ["# Apply packet", "", "## Job",
         f"- Job key (copy exactly into result.json and APPLY_RESULT): {one_line(claim.get('job_key'))}",
         f"- Company: {one_line(claim.get('company'))}", f"- Title: {one_line(claim.get('title'))}",
         f"- URL: {one_line(claim.get('url'))}", f"- ATS: {one_line(claim.get('ats'))}",
         f"- Apply channel: {one_line(claim.get('apply_channel'))}",
         f"- Region: {one_line(claim.get('region')) or 'unknown'}",
         f"- Fit notes: {one_line(claim.get('fit_notes'), 400)}"]
    if tenant_line:
        L.append(tenant_line)
    L += ["",
         "## Files",
         f"- Resume (absolute, upload this): {resume}",
         f"- Cover letter: {cover if cover else 'none'}", "",
         "## Mode", f"- Mode: {'dry (never click Submit)' if dry else 'live'}",
         f"- auto_submit: {'true' if auto_submit else 'false'}", f"- Action cap: {cap}", "",
         "## Allowed domains (check-url enforces this)"]
    L += [f"- {d}" for d in allowed_domains(str(claim.get("url", "")), str(claim.get("ats", "")))]
    L += ["", "## Form facts"] + [f"- {f}" for f in form_facts(profile, regions)]
    L += ["", "## Approved answers (answer_bank.md)", "", bank.strip(), ""]
    return "\n".join(L)


def cmd_prepare(claim_path: Path, work: Path, root: Path, dry: bool, allow_example: bool,
                resume: Path | None = None, loaders=None) -> dict:
    from jobbot import candidate

    if allow_example and not dry:
        raise ToolError("--allow-example is only valid together with --dry-run")
    claim = _read_json(claim_path, "claim file")
    if not isinstance(claim, dict) or not str(claim.get("job_key", "")).strip():
        raise ToolError(f"{claim_path}: claim must be an object with a job_key")
    if _under(_host(str(claim.get("url", ""))), "indeed.com"):
        raise ToolError("indeed link: the posting URL is an Indeed listing; it must be resolved to the company's "
                        "own application link first (backfill_text --resolve-links)")
    load_profile, load_bank, load_targets = loaders or (
        candidate.load_profile, lambda: candidate.load_text("answer_bank.md"), candidate.load_targets)
    profile, bank, targets = load_profile(), load_bank(), load_targets()
    if str(profile.get("name", "")).strip() == EXAMPLE_NAME and not allow_example:
        raise ToolError("candidate files are the committed example (Alex Example). Create candidate/ with your "
                        "own files, or pass --allow-example with --dry-run.")
    resume_path = resolve_resume(resume, claim.get("resume_file", ""), dry, work, root)
    cover = resolve_cover(claim.get("cover_letter_file", ""), root, work)
    ats = str(claim.get("ats", "")).strip().lower()
    auto_ats = {str(a).strip().lower() for a in targets.get("auto_submit_ats", [])}
    auto = (not dry) and ats != "workday" and ats in auto_ats  # workday is always supervised
    if auto and os.environ.get("JOBBOT_APPLY_SUPERVISED") == "1":  # apply_session.ps1 without -Unattended
        auto = False
        print("auto-submit off: supervised apply session (every submit waits for go)", file=sys.stderr)
    if auto:
        card = scorecard(work, 10, 0.95, list(auto_ats))["ats"]
        if not any(k.lower() == ats and v.get("eligible") for k, v in card.items()):
            auto = False
            print(f"auto-submit not eligible yet for {ats}", file=sys.stderr)
    cap = action_cap(targets, ats)
    claim_url = str(claim.get("url", ""))
    site = resolve_site(claim_url, ats, account_walls(work))
    if site:
        have = "exists" if account_exists(work, site) else "none"
        tenant_line = f"- Account site: {site} (account: {have})"
    elif ats == "workday":
        tenant_line = "- Account site: unknown (account: none)"
    else:
        tenant_line = "- Account site: n/a (account: not needed)"
    out = apply_dir(work, claim["job_key"])
    out.mkdir(parents=True, exist_ok=True)
    for stale in ("actions.count", GO_MARKER, "result.json", "presubmit.md"):  # a new attempt starts from zero
        (out / stale).unlink(missing_ok=True)
    (out / "claim.json").write_text(json.dumps(claim, ensure_ascii=False, indent=2), encoding="utf-8")
    packet = out / "packet.md"
    packet.write_text(build_packet(claim, profile, bank, resume_path, cover, dry, auto, cap, tenant_line),
                      encoding="utf-8")
    current = {"job_key": claim["job_key"], "dir": posix_rel(out, root), "resume": str(Path(resume_path).resolve()),
               "cover": str(Path(cover).resolve()) if cover else "", "job_url": str(claim.get("url", "")),
               "ats": ats, "action_cap": cap, "mode": "dry" if dry else "live", "auto_submit": auto}
    (work / "apply" / "current.json").write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"job_key": claim["job_key"], "packet": posix_rel(packet, root), "resume": str(resume_path),
            "auto_submit": auto, "action_cap": cap, "dir": posix_rel(out, root)}


# ── check-url ────────────────────────────────────────────────────────────────

def cmd_check_url(target: str, url: str, work: Path) -> tuple[bool, str]:
    d = Path(target)
    if not d.is_dir():
        # the job dir name (what the packet path shows) or the raw job_key
        named = work / "apply" / target
        d = named if (named / "claim.json").is_file() else apply_dir(work, target)
    claim_file = d / "claim.json"
    if not claim_file.is_file():
        raise ToolError(f"{claim_file} not found; run prepare first")
    claim = _read_json(claim_file, "claim file")
    return url_allowed(url, str(claim.get("url", "")), str(claim.get("ats", "")))


# ── result validation / record / presubmit ───────────────────────────────────

def validate_result(data) -> dict:
    """Returns the normalized result; raises ToolError naming the first problem."""
    if not isinstance(data, dict):
        raise ToolError("result must be a JSON object")
    extra = sorted(set(data) - RESULT_KEYS)
    if extra:
        raise ToolError(f"unknown keys: {', '.join(extra)}")
    out: dict = {}
    for k in ("job_key", "status", "company", "title", "url", "ats", "resume", "cover_letter", "confirmation",
              "reason", "submitted_at"):
        v = data.get(k, "")
        if not isinstance(v, str):
            raise ToolError(f"{k} must be a string")
        out[k] = v.strip()
    if not out["job_key"]:
        raise ToolError("job_key is required")
    if out["status"] not in STATUSES:
        raise ToolError(f"status must be one of {', '.join(STATUSES)}")
    if out["status"] == "applied" and not out["confirmation"]:
        raise ToolError("status applied requires a non-empty confirmation")
    if out["status"] == "needs_human" and not out["reason"]:
        raise ToolError("status needs_human requires a reason")
    if out["submitted_at"] and q.parse_ts(out["submitted_at"]) is None:
        raise ToolError("submitted_at must be an ISO timestamp or empty")
    actions = data.get("actions", 0)
    if isinstance(actions, bool) or not isinstance(actions, int) or actions < 0:
        raise ToolError("actions must be a non-negative integer")
    out["actions"] = actions
    auto = data.get("auto_submitted", False)
    if not isinstance(auto, bool):
        raise ToolError("auto_submitted must be true or false")
    out["auto_submitted"] = auto
    out["fields"] = _list_of(data.get("fields"), "fields", ("label", "value", "source"))
    for f in out["fields"]:
        if f["source"] not in SOURCES:
            raise ToolError(f"fields source must be one of {', '.join(SOURCES)} (got {f['source']!r})")
    out["free_text"] = _list_of(data.get("free_text"), "free_text", ("question", "answer"))
    qa = data.get("questions_added", [])
    if not isinstance(qa, list) or not all(isinstance(x, str) for x in qa):
        raise ToolError("questions_added must be a list of strings")
    out["questions_added"] = [x.strip() for x in qa if x.strip()]
    return out


def _list_of(value, name: str, keys: tuple[str, ...]) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ToolError(f"{name} must be a list")
    rows = []
    for i, item in enumerate(value):
        if not isinstance(item, dict) or set(item) != set(keys):
            raise ToolError(f"{name}[{i}] must have exactly the keys {', '.join(keys)}")
        if not all(isinstance(item[k], str) for k in keys):
            raise ToolError(f"{name}[{i}] values must be strings")
        rows.append({k: item[k].strip() for k in keys})
    return rows


def render_record(res: dict, at: datetime | None = None) -> str:
    stamp = q.iso(at or q.now())
    L = [f"# {res['company'] or res['job_key']} - {res['title']}", "",
         f"- Recorded: {stamp}", f"- Status: {res['status']}", f"- Job key: {res['job_key']}",
         f"- URL: {res['url']}", f"- ATS: {res['ats']}", f"- Resume: {res['resume']}",
         f"- Cover letter: {res['cover_letter'] or 'none'}", f"- Submitted at: {res['submitted_at'] or 'n/a'}",
         f"- Auto-submitted: {'true' if res.get('auto_submitted') else 'false'}",
         f"- Browser actions: {res['actions']}", f"- Confirmation: {one_line(res['confirmation'])}",
         f"- Reason: {one_line(res['reason'])}", "", "## Fields"]
    L += [f"- {one_line(f['label'])}: {one_line(f['value'])} ({f['source']})" for f in res["fields"]] or ["- none"]
    L += ["", "## Free-text answers"]
    for t in res["free_text"]:
        L += [f"### {one_line(t['question'])}", t["answer"], ""]
    if not res["free_text"]:
        L.append("- none")
    L += ["", "## Questions added to the Questions tab"]
    L += [f"- {one_line(x)}" for x in res["questions_added"]] or ["- none"]
    return "\n".join(L) + "\n"


def cmd_record(result_path: Path, work: Path, apps_dir: Path, dry: bool, force: bool, root: Path = ROOT) -> Path:
    res = validate_result(_read_json(result_path, "result file"))
    dest_dir = work / "applications_dry" if dry else apps_dir
    dest = dest_dir / f"{safe_key(res['job_key'])}.md"
    if dest.is_file() and not force and re.search(r"^- Status: applied$", dest.read_text(encoding="utf-8"), re.M):
        raise ToolError(f"{dest} already records an applied job; use --force to overwrite")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest.write_text(render_record(res), encoding="utf-8")
    return dest


def render_presubmit(res: dict, checks: dict | None = None) -> str:
    """Order: CHECKS, critical fields, generated/flagged fields, free text. Free text is truncated first."""
    head: list[str] = []
    if checks is not None:
        head.append("CHECKS: " + ("pass" if checks["pass"] else "fail"))
        head += [f"  problem: {x}" for x in checks["problems"]]
        head += [f"  warning: {x}" for x in checks["warnings"]]
    head += [f"Role: {res['title']} at {res['company']}", f"ATS: {res['ats']}  Status: {res['status']}",
             f"Resume: {res['resume']}", f"Cover letter: {res['cover_letter'] or 'none'}"]
    crit = [f for f in res["fields"] if CRITICAL_RE.search(f["label"])]
    if crit:
        head.append("Critical fields:")
        head += [f"  * {one_line(f['label'], 80)}: {one_line(f['value'], ANSWER_CHARS)} ({f['source']})"
                 for f in crit]
    gen = [f for f in res["fields"] if f["source"] == "generated"]
    if gen:
        head.append("FLAGGED (source generated, check these):")
        head += [f"  ! {one_line(f['label'], 80)}: {one_line(f['value'], ANSWER_CHARS)}" for f in gen]
    if res["questions_added"]:
        head.append(f"Questions added for Rish: {len(res['questions_added'])}")
    tail: list[str] = []
    if res["free_text"]:
        tail.append("Free-text answers:")
        for t in res["free_text"]:
            tail.append(f"  Q: {one_line(t['question'], 120)}")
            tail.append(f"  A: {one_line(t['answer'], ANSWER_CHARS)}")
    if len(head) + len(tail) <= PRESUBMIT_MAX_LINES:
        return "\n".join(head + tail) + "\n"
    room = max(0, PRESUBMIT_MAX_LINES - len(head) - 1)
    dropped = len(tail) - room
    return "\n".join(head + tail[:room] + [f"... {dropped} more lines in the result file"]) + "\n"


def cmd_presubmit(result_path: Path, work: Path, packet: Path | None = None) -> tuple[Path, str]:
    res = validate_result(_read_json(result_path, "result file"))
    checks = run_checks(res, packet or Path(result_path).parent / "packet.md")
    out = apply_dir(work, res["job_key"])
    out.mkdir(parents=True, exist_ok=True)
    (out / "checks.json").write_text(json.dumps(checks, ensure_ascii=False, indent=2), encoding="utf-8")
    text = render_presubmit(res, checks)
    (out / "presubmit.md").write_text(text, encoding="utf-8")
    return out / "presubmit.md", text


# ── check ────────────────────────────────────────────────────────────────────

def _norm_path(p: str) -> str:
    return str(p).strip().replace("\\", "/").lower()


def _norm_value(v: str) -> str:
    s = re.sub(r"\s+", " ", str(v).strip().lower())
    return re.sub(r"\b(true)\b", "yes", re.sub(r"\b(false)\b", "no", s)).replace("yes.", "yes").replace("no.", "no")


def _section(text: str, title: str) -> list[str]:
    lines, on = [], False
    for ln in text.splitlines():
        if ln.startswith("## "):
            on = ln[3:].strip().lower().startswith(title)
            continue
        if on:
            lines.append(ln)
    return lines


def parse_packet(text: str) -> dict:
    """Pulls the resume/cover paths and every comparable value out of packet.md."""
    resume = re.search(r"^- Resume[^:]*:\s*(.+)$", text, re.M)
    cover = re.search(r"^- Cover letter:\s*(.+)$", text, re.M)
    values: list[str] = []
    for ln in _section(text, "form facts"):
        if ln.startswith("- ") and ": " in ln:
            values.append(_norm_value(ln[2:].split(": ", 1)[1]))
    for ln in _section(text, "approved answers"):
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            values.append(_norm_value(re.sub(r"^(answer|type|options):\s*", "", ln, flags=re.I)))
    auth: dict[str, dict[str, str]] = {}
    for m in re.finditer(r"^- Work authorization \((\w+)\):\s*(.*)$", text, re.M):
        auth[m.group(1).lower()] = {k.strip().lower(): _norm_value(v) for k, v in
                                    (kv.split(":", 1) for kv in m.group(2).split(",") if ":" in kv)}
    reloc = re.search(r"^- Relocation:\s*(\w+)", text, re.M)
    cov = cover.group(1).strip() if cover else ""
    cap = re.search(r"^- Action cap:\s*(\d+)", text, re.M)
    return {"action_cap": int(cap.group(1)) if cap else MAX_ACTIONS,
            "resume": resume.group(1).strip() if resume else "", "cover": "" if cov.lower() == "none" else cov,
            "values": [v for v in values if v], "auth": auth,
            "relocate": (reloc.group(1).lower() == "willing") if reloc else None}


SPONSOR_RE = re.compile(r"sponsor|visa", re.I)
AUTH_RE = re.compile(r"authoriz|right to work|eligib|legally|work permit", re.I)
RELOC_RE = re.compile(r"relocat", re.I)
WITHOUT_SPONSOR_RE = re.compile(r"without\s+(?:the\s+)?(?:need\s+(?:for|of)\s+)?(?:requiring\s+)?(?:any\s+)?"
                                r"(?:visa\s+)?(?:employer\s+)?sponsor", re.I)


def _yes_no(value: str) -> str | None:
    m = re.match(r"^(yes|no)\b", _norm_value(value))
    return m.group(1) if m else None


def expected_yes_no(label: str, pk: dict) -> set[str] | None:
    """Allowed yes/no answers for a sponsorship, authorization or relocation question; None when not one of those."""
    auth = pk.get("auth") or {}
    if AUTH_RE.search(label) and WITHOUT_SPONSOR_RE.search(label):
        # "authorized to work ... without sponsorship": yes only when authorized and no sponsorship is ever needed
        return {"yes" if a.get("authorized") == "yes"
                and not any(v == "yes" for k, v in a.items() if k.startswith("needs_sponsorship")) else "no"
                for a in auth.values()} or None
    if SPONSOR_RE.search(label):
        return {"yes" if any(v == "yes" for k, v in a.items() if k.startswith("needs_sponsorship")) else "no"
                for a in auth.values()} or None
    if AUTH_RE.search(label):
        return {"yes" if a.get("authorized") == "yes" else "no" for a in auth.values()} or None
    if RELOC_RE.search(label) and pk.get("relocate") is not None:
        return {"yes" if pk["relocate"] else "no"}
    return None


def _consistent(value: str, packet_values: list[str]) -> bool:
    v = _norm_value(value)
    if not v:
        return False
    if DECLINE_RE.search(v):
        return any(DECLINE_RE.search(x) for x in packet_values)
    for x in packet_values:
        if v == x or re.search(rf"(?<!\w){re.escape(v)}(?!\w)", x) or re.search(rf"(?<!\w){re.escape(x)}(?!\w)", v):
            return True
    return False


def run_checks(res: dict, packet_path: Path) -> dict:
    problems: list[str] = []
    warnings: list[str] = []
    packet_path = Path(packet_path)
    if not packet_path.is_file():
        return {"pass": False, "problems": [f"packet not found: {packet_path}"], "warnings": []}
    pk = parse_packet(packet_path.read_text(encoding="utf-8"))
    if _norm_path(res["resume"]) != _norm_path(pk["resume"]):
        problems.append(f"resume mismatch: result {res['resume']!r} vs packet {pk['resume']!r}")
    if res["cover_letter"] and _norm_path(res["cover_letter"]) != _norm_path(pk["cover"]):
        problems.append(f"cover letter mismatch: result {res['cover_letter']!r} vs packet {pk['cover'] or 'none'!r}")
    for f in res["fields"]:
        if CRITICAL_RE.search(f["label"]):
            if f["source"] not in ("profile", "answer_bank", "rish"):
                problems.append(f"critical source: {f['label']} ({f['source']})")
            elif f["source"] != "rish":
                yn = _yes_no(f["value"])
                allowed = expected_yes_no(f["label"], pk)
                if yn and allowed is not None:
                    if yn not in allowed:
                        problems.append(f"critical mismatch: {f['label']} (answered {yn}, files say "
                                        f"{'/'.join(sorted(allowed))})")
                elif yn:
                    warnings.append(f"unverified yes/no: {f['label']}")
                elif not _consistent(f["value"], pk["values"]):
                    problems.append(f"critical mismatch: {f['label']}")
        if f["source"] == "generated":
            warnings.append(f"generated field: {f['label']}")
    for t in res["free_text"]:
        if len(t["answer"]) > LONG_ANSWER:
            warnings.append(f"long free-text answer ({len(t['answer'])} chars): {one_line(t['question'], 60)}")
    if res["status"] == "applied" and not res["confirmation"]:
        problems.append("applied without confirmation")
    if res["actions"] > pk["action_cap"]:
        problems.append(f"actions {res['actions']} over the cap of {pk['action_cap']}")
    if res["questions_added"] and res["status"] != "needs_human":
        problems.append("questions_added requires status needs_human")
    return {"pass": not problems, "problems": problems, "warnings": warnings}


def cmd_check(result_path: Path, work: Path, packet: Path | None = None) -> dict:
    res = validate_result(_read_json(result_path, "result file"))
    checks = run_checks(res, packet or Path(result_path).parent / "packet.md")
    out = apply_dir(work, res["job_key"])
    out.mkdir(parents=True, exist_ok=True)
    (out / "checks.json").write_text(json.dumps(checks, ensure_ascii=False, indent=2), encoding="utf-8")
    return checks


# ── review / scorecard ───────────────────────────────────────────────────────

def _split(value: str) -> list[str]:
    return [x.strip() for x in str(value or "").split(";") if x.strip()]


def _read_opt(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def cmd_review(work: Path, job_key: str, verdict: str, fixed: str, critical: str, note: str,
               dry_session: bool, post_submit: bool = False) -> dict:
    d = apply_dir(work, job_key)
    result, claim = _read_opt(d / "result.json"), _read_opt(d / "claim.json")
    if not d.is_dir() or not (result or claim):
        raise ToolError(f"no apply directory with a result or claim for {job_key} under {d.parent}")
    checks = _read_opt(d / "checks.json")
    fields = result.get("fields") if isinstance(result.get("fields"), list) else []
    rec = {"ts": q.iso(q.now()), "job_key": job_key, "ats": result.get("ats") or claim.get("ats", ""),
           "mode": "dry" if dry_session else "live", "verdict": verdict, "fields_total": len(fields),
           "fields_fixed": _split(fixed), "critical_errors": _split(critical),
           "checks_pass": checks.get("pass"),
           "generated_count": sum(1 for f in fields if isinstance(f, dict) and f.get("source") == "generated"),
           "actions": result.get("actions", 0), "note": note.strip()}
    if post_submit:
        rec["post_submit"] = True
        rec["auto_submitted"] = bool(result.get("auto_submitted"))
    log = work / "apply" / "reviews.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


GO_MARKER = "go.ok"


def cmd_approve(work: Path, job_key: str, kind: str) -> str:
    """Rish's go (or fix) for a job waiting at awaiting_go: unlocks the applier's clicks once (applier_guard blocks
    clicks and typing after awaiting_go until this marker is newer than result.json)."""
    d = apply_dir(work, job_key)
    if not (d / "result.json").is_file():
        raise ToolError(f"no result.json for {job_key}: nothing is waiting for approval")
    (d / GO_MARKER).write_text(json.dumps({"ts": q.iso(q.now()), "kind": kind}), encoding="utf-8")
    return f"{kind} recorded for {job_key}: the applier may click again"


def _packet_mode(d: Path) -> str:
    try:
        return "dry" if "Mode: dry" in (d / "packet.md").read_text(encoding="utf-8") else "live"
    except OSError:
        return "live"


def load_reviews(work: Path) -> list[dict]:
    log = work / "apply" / "reviews.jsonl"
    latest: dict[str, dict] = {}
    if log.is_file():
        for ln in log.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and rec.get("job_key"):
                latest[rec["job_key"]] = rec  # last one wins
    return list(latest.values())


def load_results(work: Path) -> list[dict]:
    out = []
    for f in sorted((work / "apply").glob("*/result.json")):
        r = _read_opt(f)
        if r:
            out.append({**r, "mode": _packet_mode(f.parent)})
    return out


def _stats(reviews: list[dict], results: list[dict]) -> dict:
    live = [r for r in reviews if r.get("mode") == "live"]
    total = sum(int(r.get("fields_total") or 0) for r in reviews)
    fixed = sum(len(r.get("fields_fixed") or []) for r in reviews)
    verdicts: dict[str, int] = {}
    for r in reviews:
        verdicts[r.get("verdict", "")] = verdicts.get(r.get("verdict", ""), 0) + 1
    reasons: dict[str, int] = {}
    nh = [r for r in results if r.get("status") == "needs_human"]
    for r in nh:
        why = one_line(r.get("reason", ""), 80) or "(none)"
        reasons[why] = reasons.get(why, 0) + 1
    acts = [r["actions"] for r in results if isinstance(r.get("actions"), int)]
    post = [r for r in reviews if r.get("post_submit")]
    return {
        "auto_submitted": sum(1 for r in results if r.get("auto_submitted") is True and r.get("status") == "applied"
                              and r.get("mode") != "dry"),
        "audited": len(post),
        "audit_wrong": sum(len(r.get("fields_fixed") or []) + len(r.get("critical_errors") or []) for r in post),
        "audit_critical": sum(len(r.get("critical_errors") or []) for r in post),
        "n_live": len(live), "n_dry": len(reviews) - len(live), "accuracy": (1 - fixed / total) if total else None,
        "critical_errors": sum(len(r.get("critical_errors") or []) for r in reviews),
        "check_fails": sum(1 for r in reviews if r.get("checks_pass") is False),
        "verdicts": verdicts, "needs_human": len(nh),
        "top_reasons": sorted(reasons.items(), key=lambda x: -x[1])[:3],
        "mean_actions": round(sum(acts) / len(acts), 1) if acts else None,
    }


def scorecard(work: Path, min_n: int, min_accuracy: float, auto_ats: list | None = None) -> dict:
    reviews, results = load_reviews(work), load_results(work)
    auto = {str(a).strip().lower() for a in (auto_ats or [])}
    out = {"overall": _stats(reviews, results), "ats": {}, "min_n": min_n, "min_accuracy": min_accuracy}
    for ats in sorted({r.get("ats", "") for r in reviews} | {r.get("ats", "") for r in results}):
        rv = [r for r in reviews if r.get("ats", "") == ats]
        st = _stats(rv, [r for r in results if r.get("ats", "") == ats])
        liv = [r for r in rv if r.get("mode") == "live"]
        lst = _stats(liv, [])
        st["eligible"] = bool(
            len(liv) >= min_n and lst["accuracy"] is not None and lst["accuracy"] >= min_accuracy
            and lst["critical_errors"] == 0 and all(r.get("checks_pass") is True for r in liv))
        st["at_risk"] = ats.lower() in auto and st["audit_critical"] > 0
        out["ats"][ats or "(unknown)"] = st
    return out


def render_scorecard(card: dict) -> str:
    def acc(v):
        return "n/a" if v is None else f"{v * 100:.1f}%"

    head = (f"{'ATS':14} {'live':>4} {'dry':>4} {'accuracy':>8} {'crit':>4} {'chkfail':>7} {'needs_h':>7} "
            f"{'actions':>7} {'auto':>4} {'audit':>5} {'wrong':>5}  auto-submit")
    rows = []
    for name, st in [("ALL", card["overall"]), *card["ats"].items()]:
        elig = "" if name == "ALL" else ("yes" if st["eligible"] else "no")
        rows.append(f"{name[:14]:14} {st['n_live']:>4} {st['n_dry']:>4} {acc(st['accuracy']):>8} "
                    f"{st['critical_errors']:>4} {st['check_fails']:>7} {st['needs_human']:>7} "
                    f"{'n/a' if st['mean_actions'] is None else st['mean_actions']!s:>7} {st['auto_submitted']:>4} "
                    f"{st['audited']:>5} {st['audit_wrong']:>5}  {elig}")
    ov = card["overall"]
    rows.append("")
    for name, st in card["ats"].items():
        if st.get("at_risk"):
            rows.append(f"AUTO-SUBMIT AT RISK: {name} has a critical error in a post-submit audit")
    rows.append("Verdicts: " + (", ".join(f"{k}={v}" for k, v in sorted(ov["verdicts"].items())) or "none"))
    rows.append("Top needs_human reasons: " + ("; ".join(f"{k} ({v})" for k, v in ov["top_reasons"]) or "none"))
    rows.append(f"Eligibility: live n >= {card['min_n']}, accuracy >= {card['min_accuracy']}, no critical "
                "errors, no check fails")
    return "\n".join([head, *rows]) + "\n"


# ── audit of auto-submitted applications ─────────────────────────────────────

def cmd_audit(work: Path, apps_dir: Path, rate: float, seed: int | None, root: Path = ROOT) -> tuple[Path, str, int]:
    if not 0 <= rate <= 1:
        raise ToolError("--rate must be between 0 and 1")
    done = {r["job_key"] for r in load_reviews(work) if r.get("post_submit")}
    pool = sorted((r for r in load_results(work) if r.get("status") == "applied" and r.get("auto_submitted") is True
                   and r.get("mode") != "dry" and r.get("job_key") not in done), key=lambda r: str(r["job_key"]))
    n = min(len(pool), max(1, math.ceil(rate * len(pool)))) if pool else 0
    picked = random.Random(seed).sample(pool, n) if n else []
    L = ["# Post-submit audit", "", f"Sampled {n} of {len(pool)} auto-submitted applications awaiting audit.",
         "Grade each: `python -m scripts.apply_tools review KEY --verdict go|fix [--fixed \"a;b\"] "
         "[--critical \"a;b\"] --post-submit`", ""]
    for r in picked:
        rec = apps_dir / f"{safe_key(r['job_key'])}.md"
        L += [f"## {one_line(r.get('company'))} - {one_line(r.get('title'))}", f"- Job key: {r['job_key']}",
              f"- ATS: {r.get('ats', '')}", f"- Record: {posix_rel(rec, root)}", "- Critical fields:"]
        crit = [f for f in r.get("fields") or [] if isinstance(f, dict) and CRITICAL_RE.search(str(f.get("label")))]
        L += [f"  - {one_line(f.get('label'))}: {one_line(f.get('value'))} ({f.get('source')})" for f in crit] \
            or ["  - none"]
        L.append("- Free-text answers:")
        free = [t for t in r.get("free_text") or [] if isinstance(t, dict)]
        for t in free:
            L += [f"  - Q: {one_line(t.get('question'))}", f"    A: {one_line(t.get('answer'))}"]
        if not free:
            L.append("  - none")
        L.append("")
    text = "\n".join(L) + "\n"
    out = work / "apply" / "audit.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return out, text, n


# ── efficiency report (from guard.log + result.json) ─────────────────────────

ACTING = {"navigate", "click", "type", "form_input", "upload"}
READS = {"read_page", "get_page_text"}
BROWSER = ACTING | READS | {"find", "screenshot", "tabs"}


def _guard_action(rec: dict) -> str:
    """The logged `action`; older log lines (no action field) are classified from the tool name."""
    act = rec.get("action")
    if isinstance(act, str) and act:
        return act
    from scripts.applier_guard import CHROME, CHROME_ACTIONS

    tool = str(rec.get("tool", ""))
    if tool.startswith(CHROME):
        return CHROME_ACTIONS.get(tool[len(CHROME):], "other")
    return {"Bash": "bash", "PowerShell": "bash", "Read": "read", "Write": "write", "Edit": "write"}.get(tool, "other")


def job_efficiency(jdir: Path) -> dict | None:
    """Metrics for one job dir from guard.log (+ result.json); None when there is no usable log."""
    log = jdir / "guard.log"
    if not log.is_file():
        return None
    recs: list[tuple[datetime, dict]] = []
    for ln in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            continue
        ts = q.parse_ts(rec.get("ts")) if isinstance(rec, dict) else None
        if ts is not None:
            recs.append((ts, rec))
    if not recs:
        return None
    result, claim = _read_opt(jdir / "result.json"), _read_opt(jdir / "claim.json")
    calls = browser = denied = shots = reads = rereads = 0
    cap_hit = False
    read_since_act = False
    gaps: list[tuple[float, str]] = []
    prev_ts = None
    for i, (ts, rec) in enumerate(recs):
        act = _guard_action(rec)
        allowed = rec.get("decision") == "allow"
        calls += 1
        if not allowed:
            denied += 1
            if "action cap" in str(rec.get("reason", "")):
                cap_hit = True
        if i > 0:
            gaps.append(((ts - prev_ts).total_seconds(), act))
        prev_ts = ts
        if act in BROWSER and allowed:
            browser += act in ACTING
        if act == "screenshot":
            shots += 1
        if act in READS:
            reads += act == "read_page"
            if read_since_act:
                rereads += 1
            read_since_act = True
        elif act in ACTING:
            read_since_act = False
    gaps.sort(key=lambda g: -g[0])
    return {"job": jdir.name, "ats": str(result.get("ats") or claim.get("ats") or "(unknown)").lower() or "(unknown)",
            "calls": calls, "browser_actions": browser, "wall_s": int((recs[-1][0] - recs[0][0]).total_seconds()),
            "denied": denied, "screenshots": shots, "read_pages": reads, "rereads": rereads,
            "longest_gaps": [(int(s), a) for s, a in gaps[:3]], "last_ts": recs[-1][0],
            "status": str(result.get("status") or "(no result)"), "reason": one_line(result.get("reason", ""), 80),
            "result_actions": result.get("actions"), "cap_hit": cap_hit}


def _med(values: list) -> str:
    import statistics

    vals = [v for v in values if isinstance(v, (int, float))]
    return f"{statistics.median(vals):g}" if vals else "n/a"


def cmd_efficiency(work: Path, days: int, out: Path | None, now: datetime | None = None) -> tuple[str, dict]:
    """Deterministic markdown report over work/apply/*/guard.log in the window. Writes `out` when given."""
    now = now or q.now()
    cutoff = now.timestamp() - days * 86400
    jobs = []
    for d in sorted((work / "apply").glob("*/")):
        m = job_efficiency(d) if d.is_dir() else None
        if m and m["last_ts"].timestamp() >= cutoff:
            jobs.append(m)
    by_ats: dict[str, list[dict]] = {}
    for m in jobs:
        by_ats.setdefault(m["ats"], []).append(m)
    L = [f"# Applier efficiency (last {days} days)", "",
         f"Jobs with a guard log: {len(jobs)}. Wall time is first to last guard.log line "
         "(a duration proxy: the hook sees calls, not durations).", "", "## Per job", ""]
    if jobs:
        L += ["| job | ats | calls | browser | wall s | denied | shots | read_page | re-reads "
              "| longest gaps (s, next call) | ended |", "|---|---|---|---|---|---|---|---|---|---|---|"]
        for m in sorted(jobs, key=lambda m: m["last_ts"]):
            gaps = ", ".join(f"{s} ({a})" for s, a in m["longest_gaps"]) or "-"
            end = (m["status"] + (f": {m['reason']}" if m["reason"] else "")
                   + (" [action cap hit]" if m["cap_hit"] else ""))
            L.append(f"| {m['job']} | {m['ats']} | {m['calls']} | {m['browser_actions']} | {m['wall_s']} | "
                     f"{m['denied']} | {m['screenshots']} | {m['read_pages']} | {m['rereads']} | {gaps} | "
                     f"{end.replace('|', '/')} |")
    else:
        L.append("No guard logs in the window.")
    L += ["", "## Per ATS (medians)", ""]
    if by_ats:
        L += ["| ats | jobs | calls | browser | wall s | denied | shots | read_page | re-reads | cap hits "
              "| top stop reasons |", "|---|---|---|---|---|---|---|---|---|---|---|"]
        for ats, ms in sorted(by_ats.items()):
            reasons: dict[str, int] = {}
            for m in ms:
                if m["status"] != "applied" and m["reason"]:
                    reasons[m["reason"]] = reasons.get(m["reason"], 0) + 1
            top = "; ".join(f"{k} ({v})" for k, v in sorted(reasons.items(), key=lambda x: (-x[1], x[0]))[:3]) or "-"
            L.append(f"| {ats} | {len(ms)} | " + " | ".join(_med([m[k] for m in ms]) for k in (
                "calls", "browser_actions", "wall_s", "denied", "screenshots", "read_pages", "rereads"))
                + f" | {sum(m['cap_hit'] for m in ms)} | {top.replace('|', '/')} |")
    text = "\n".join(L) + "\n"
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    summary = {"jobs": len(jobs), "ats": len(by_ats), "denied": sum(m["denied"] for m in jobs),
               "rereads": sum(m["rereads"] for m in jobs), "cap_hits": sum(m["cap_hit"] for m in jobs),
               "median_wall_s": _med([m["wall_s"] for m in jobs])}
    return text, summary


# ── CLI ──────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="apply_tools", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--work-dir", type=Path, default=ROOT / "work")
    p.add_argument("--apps-dir", type=Path, default=ROOT / "applications")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("prepare")
    sp.add_argument("claim", type=Path)
    sp.add_argument("--allow-example", action="store_true", help="allow the example candidate (dry runs only)")
    sp.add_argument("--resume", type=Path, help="resume PDF to use instead of the row's resume_file")
    sp.add_argument("--dry-run", action="store_true", help="dry mode: never submit; dry resume fallback")
    sp = sub.add_parser("check-url")
    sp.add_argument("target", help="packet dir or job_key")
    sp.add_argument("url")
    sp = sub.add_parser("record")
    sp.add_argument("result", type=Path)
    sp.add_argument("--dry-run", action="store_true", help="write under work/applications_dry")
    sp.add_argument("--force", action="store_true", help="overwrite an existing applied record")
    sp = sub.add_parser("presubmit")
    sp.add_argument("result", type=Path)
    sp.add_argument("--packet", type=Path, help="default: packet.md next to the result file")
    sp = sub.add_parser("check")
    sp.add_argument("result", type=Path)
    sp.add_argument("--packet", type=Path, help="default: packet.md next to the result file")
    sp = sub.add_parser("review")
    sp.add_argument("job_key")
    sp.add_argument("--verdict", required=True, choices=["go", "fix", "skip"])
    sp.add_argument("--fixed", default="", help='field labels Rish corrected, "a;b"')
    sp.add_argument("--critical", default="", help='critical labels that were wrong, "a;b"')
    sp.add_argument("--note", default="")
    sp.add_argument("--dry-run-session", action="store_true", help="the review belongs to a dry rehearsal")
    sp.add_argument("--post-submit", action="store_true", help="audit of an auto-submitted application")
    sp = sub.add_parser("approve", help="record Rish's go (or fix) so the applier may click past awaiting_go")
    sp.add_argument("job_key")
    sp.add_argument("--fix", action="store_true", help="a fix instruction, not the final go")
    sp = sub.add_parser("scorecard")
    sp.add_argument("--min-n", type=int, default=10)
    sp.add_argument("--min-accuracy", type=float, default=0.95)
    sp.add_argument("--json", action="store_true")
    sp = sub.add_parser("audit")
    sp.add_argument("--rate", type=float, default=None, help="default: targets audit_rate")
    sp.add_argument("--seed", type=int, default=None)
    sp = sub.add_parser("account", aliases=["workday-account"])
    sp.add_argument("site", help="account site id: a Workday tenant, icims:<sub>, amazon.jobs, ...")
    sp.add_argument("--created", action="store_true", help="record that an account was created for the site")
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("efficiency")
    sp.add_argument("--days", type=int, default=14)
    sp.add_argument("--out", type=Path, default=None, help="default: <work>/apply/efficiency.md")
    sp.add_argument("--dry-run", action="store_true", help="print the report; write nothing")
    sp = sub.add_parser("account-wall", help="record the account site of a sign-in wall the applier hit")
    sp.add_argument("target", help="packet dir or job_key")
    sp.add_argument("url")
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("accounts-needed", aliases=["workday-accounts-needed"])
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--dry-run", action="store_true", help="accepted for symmetry; this command is read-only")
    return p


def _open_sheet():
    from jobbot import config
    from jobbot.sinks.sheet import open_sheet

    config.load_env()
    return open_sheet()


def _targets() -> dict:
    from jobbot import candidate

    try:
        return candidate.load_targets()
    except candidate.CandidateError:
        return {}


def run(args) -> int:
    work, cmd = args.work_dir, args.cmd
    if cmd == "prepare":
        rep = cmd_prepare(args.claim, work, work.parent, args.dry_run, args.allow_example, args.resume)
        print(json.dumps(rep, ensure_ascii=False))
    elif cmd == "check-url":
        ok, why = cmd_check_url(args.target, args.url, work)
        print("allow" if ok else f"deny: {why}")
        return 0 if ok else 4
    elif cmd == "record":
        print(posix_rel(cmd_record(args.result, work, args.apps_dir, args.dry_run, args.force), work.parent))
    elif cmd == "check":
        checks = cmd_check(args.result, work, args.packet)
        print("CHECKS: " + ("pass" if checks["pass"] else "fail"))
        for x in checks["problems"]:
            print(f"  problem: {x}")
        for x in checks["warnings"]:
            print(f"  warning: {x}")
        return 0 if checks["pass"] else 5
    elif cmd == "review":
        print(json.dumps(cmd_review(work, args.job_key, args.verdict, args.fixed, args.critical, args.note,
                                    args.dry_run_session, args.post_submit), ensure_ascii=False))
    elif cmd == "approve":
        print(cmd_approve(work, args.job_key, "fix" if args.fix else "go"))
    elif cmd == "scorecard":
        card = scorecard(work, args.min_n, args.min_accuracy, _targets().get("auto_submit_ats", []))
        print(json.dumps(card, ensure_ascii=False, indent=2) if args.json else render_scorecard(card), end="")
    elif cmd == "audit":
        rate = args.rate if args.rate is not None else float(_targets().get("audit_rate", 0.1))
        out, text, n = cmd_audit(work, args.apps_dir, rate, args.seed, work.parent)
        print(text if n else "Nothing to audit: no auto-submitted applications without a post-submit review.", end="")
        print(f"(written to {posix_rel(out, work.parent)})")
    elif cmd in ("account", "workday-account"):
        ok, text = cmd_account(work, args.site, args.created, args.dry_run)
        print(text)
        return 0 if ok else 6
    elif cmd == "account-wall":
        print(cmd_account_wall(work, args.target, args.url, args.dry_run))
    elif cmd == "efficiency":
        if args.days < 1:
            raise ToolError("--days must be at least 1")
        out = args.out or work / "apply" / "efficiency.md"
        if not out.is_absolute():
            out = work.parent / out
        text, s = cmd_efficiency(work, args.days, None if args.dry_run else out)
        print(f"{'[dry-run] ' if args.dry_run else ''}efficiency, last {args.days} days: {s['jobs']} jobs across "
              f"{s['ats']} ATS; median wall {s['median_wall_s']}s; denied calls {s['denied']}; re-reads "
              f"{s['rereads']}; action-cap hits {s['cap_hits']}")
        if args.dry_run:
            print(text, end="")
        else:
            print(f"(written to {posix_rel(out, work.parent)})")
    elif cmd in ("accounts-needed", "workday-accounts-needed"):
        needed = accounts_needed(q.need_tab(_open_sheet(), "Jobs").rows, work)
        if args.json:
            print(json.dumps(needed, ensure_ascii=False, indent=2))
        else:
            for t in needed:
                pri = "-" if t["best_priority"] is None else t["best_priority"]
                print(f"{t['site']:24} {t['jobs']:>3} jobs  pri {pri}  {t['ats']}  {t['company']}  {t['example_url']}")
            if not needed:
                print("No account needed for any ready job.")
    else:
        _, text = cmd_presubmit(args.result, work, args.packet)
        print(text, end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except ToolError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - candidate and IO errors become one line for the skill
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
