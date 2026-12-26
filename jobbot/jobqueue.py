"""
Deterministic work on the Google Sheet between pipeline stages (export, ratings import, claim,
finish, expire, archive, outreach). The CLI lives in scripts/sheet.py.

Every write goes through `Tab.set` + `Tab.flush`: one `batch_update` of exact cell ranges looked up
by header name, so a stage never rewrites cells it doesn't own.
"""

from __future__ import annotations

import functools
import json
import re
import secrets
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jobbot import config, filters, flags, visa
from jobbot.sinks import sheet as sink

ROOT = Path(__file__).resolve().parent.parent
BATCH = 200

DEFAULTS = {
    "rate_max_per_day": 60, "apply_max_per_day": 25, "per_company_per_30d": 2, "max_age_days": 21,
    "outreach_min_priority": 0.7, "pay_floor_usd": 110000, "pay_stretch_usd": 200000,
    "pay_floor_by_currency": {}, "pay_stretch_by_currency": {}, "regions": ["us"],
    "manual_top_n": 5, "manual_companies": [], "consulting_penalty": 0.15, "blocklist": [], "company_tiers": {},
    "min_fit_ready": 6, "min_fit_tailor": 8, "prescore_min": 0.15, "prescore_terms": [],
    "fresh_max_per_run": 10, "hot_min_fit": 7, "hot_max_age_hours": 48, "top_fit_min": 9, "notify_max_per_run": 5,
    "action_cap": {"default": 40, "workday": 70},
    "audit_rate": 0.1, "timezone": "",   # "" = config.LOCAL_TZ (config/search.yaml)
    "weights": {"fit": 0.50, "tier": 0.25, "pay": 0.15, "recency": 0.10},
    "visa_filter": "auto", "sponsor_boost": 0.1,
}
TIER_NAMES = {"big_tech": 1.0, "priority": 0.8, "yc": 0.7, "services": 0.3, "listed": 0.6, "list": 0.6,
              "size": 0.5, "unlisted": 0.4}
PREFERRED_ATS = ("greenhouse", "lever", "ashby")
RATE_STATUSES = {"skip", "rated", "ready"}
RATABLE_FROM = {"", "new", "rated"}
RECLAIM_HOURS = 12  # an apply session is interactive and can be long; only /apply-batch reclaims
MAX_RATE_ATTEMPTS = 3
ARCHIVE_DAYS = 30       # applied rows (the per-company cap reads Archive too)
SKIP_ARCHIVE_DAYS = 3   # skip/expired rows: dedup reads Archive's job_keys, so they never come back
DELETE_BATCH = 100
CLAIM_POOL = 30
NO_TEXT_GRACE_DAYS = 5
PRESCORE_SATURATION = 8.0
POSSIBLE_SUBMIT = "possible submit before crash; check"
JD_CAP = 2400


# ── helpers ──────────────────────────────────────────────────────────────────

def now() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def is_date_only(value) -> bool:
    return bool(DATE_ONLY_RE.match(str(value or "").strip()))


def parse_ts(value) -> datetime | None:
    """Aware datetime. A date-only value ("2026-12-11", what the scraper stores as posted_at) is local (New York)
    midnight of that date, not UTC midnight; other naive values are UTC."""
    s = str(value or "").strip()
    if not s:
        return None
    date_only = is_date_only(s)
    s = s.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.fromisoformat(s[:10])
            date_only = True
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=search_tz() if date_only else UTC)


def _zone(name: str):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return UTC  # no tz database installed: fall back rather than crash a run


def search_tz():
    """The zone the scraper stores date-only posted_at values in (config/search.yaml local_tz)."""
    return _zone(config.LOCAL_TZ)


@functools.cache
def _targets_tz_name() -> str:
    """targets.yaml `timezone` when set, else "" (candidate files may be absent, e.g. in GitHub Actions)."""
    try:
        from jobbot import candidate

        return str((candidate.load_targets() or {}).get("timezone") or "")
    except Exception:  # noqa: BLE001 - absent or invalid candidate files must not break date handling
        return ""


def local_tz(targets: dict | None = None):
    """Zone for daily boundaries: targets.yaml timezone if set (explicit `targets`, else the loaded file), otherwise
    the search.yaml local_tz that the scraper uses, so both agree unless the user overrides on purpose."""
    name = str((targets or {}).get("timezone") or "") or _targets_tz_name() or config.LOCAL_TZ
    return _zone(name)


def local_date(dt: datetime, targets: dict | None = None) -> date:
    """The calendar date of `dt` in the configured zone (daily caps reset at local midnight)."""
    return dt.astimezone(local_tz(targets)).date()


def within_hours(row: dict, hours: float, at: datetime, targets: dict | None = None) -> bool:
    """Posted (else scraped) no more than `hours` ago. A date-only posted_at carries no time of day, so it counts
    when its local date is at most ceil(hours / 24) days before today's local date (24h: today or yesterday)."""
    posted = str(row.get("posted_at") or "").strip()
    if posted and is_date_only(posted) and parse_ts(posted) is not None:
        days = -(-int(hours) // 24) if hours >= 1 else 0
        return local_date(parse_ts(posted), targets) >= local_date(at, targets) - timedelta(days=days)
    ts = parse_ts(posted) or parse_ts(row.get("scraped_at"))
    return ts is not None and (at - ts).total_seconds() / 3600 <= hours


def get_targets() -> dict:
    from jobbot import candidate

    return {**DEFAULTS, **(candidate.load_targets() or {})}


def get_guard():
    from scripts.posting_guard import guard

    return guard


def num(value) -> float | None:
    s = str(value if value is not None else "").replace(",", "").replace("$", "").strip()
    try:
        return float(s) if s else None
    except ValueError:
        return None


def truthy(value) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes")


def join_list(value) -> str:
    if isinstance(value, (list, tuple)):
        return "; ".join(str(v) for v in value)
    return "" if value is None else str(value)


class SheetChangedError(RuntimeError):
    """Rows moved or were deleted between reading a tab and writing to it (a concurrent claim, finish or archive).
    Nothing was written; rerun the command."""


class Tab:
    """Header-addressed view of a worksheet with batched, cell-exact writes."""

    def __init__(self, ws):
        self.ws = ws
        values = ws.get_all_values()
        self.header = [str(h).strip() for h in (values[0] if values else [])]
        self.index = {h: i for i, h in enumerate(self.header) if h}
        self.rows: list[dict] = []
        for n, raw in enumerate(values[1:], start=2):
            if not any(str(c).strip() for c in raw):
                continue
            rec = {h: (raw[i] if i < len(raw) else "") for h, i in self.index.items()}
            rec["_row"] = n
            self.rows.append(rec)
        self.updates: list[dict] = []
        self._keys = {r["_row"]: str(r.get("job_key", "")) for r in self.rows} if "job_key" in self.index else {}
        self._touched: set[int] = set()

    def _verify_rows(self) -> None:
        """Re-reads the job_key column (one call) and refuses to write when a touched row now holds another key."""
        col_values = getattr(self.ws, "col_values", None)
        rows = sorted(n for n in self._touched if n in self._keys)
        if not rows or col_values is None:
            return
        current = col_values(self.index["job_key"] + 1)
        for n in rows:
            now_key = str(current[n - 1]) if n - 1 < len(current) else ""
            if now_key != self._keys[n]:
                raise SheetChangedError(
                    f"tab {self.ws.title!r} row {n} changed since it was read (was {self._keys[n]!r}, now "
                    f"{now_key!r}); nothing written. Rerun the command.")

    def set(self, row: dict | int, col: str, value) -> None:
        if col not in self.index:
            raise KeyError(f"column {col!r} not in tab {self.ws.title!r}")
        n = row["_row"] if isinstance(row, dict) else row
        if isinstance(row, dict):
            row[col] = value
        self._touched.add(n)
        self.updates.append({"range": sink._cell(n, self.index[col] + 1), "values": [[value]]})

    def flush(self, dry_run: bool = False) -> int:
        count = len(self.updates)
        if count and not dry_run:
            self._verify_rows()
            for i in range(0, count, BATCH):
                self.ws.batch_update(self.updates[i : i + BATCH], value_input_option="RAW")
        self.updates = []
        return count


def open_tab(sh, title: str) -> Tab | None:
    for ws in sh.worksheets():
        if ws.title == title:
            return Tab(ws)
    return None


class SheetNotSetUp(RuntimeError):
    """A tab the Sheet should have is missing: a fresh Sheet gets its tabs when the scraper runs once."""


NOT_SET_UP_MESSAGE = ("Sheet not set up yet: run the scraper once (GitHub Actions > Run workflow, or "
                      "`python job_bot.py --mode ats`) so it creates the tabs, then try again.")


def need_tab(sh, title: str) -> Tab:
    tab = open_tab(sh, title)
    if tab is None:
        raise SheetNotSetUp(f"{NOT_SET_UP_MESSAGE} (tab {title} is missing)")
    return tab


def append_rows(sh, title: str, records: list[dict], columns: list[str], dry_run: bool) -> int:
    """Appends records to a tab by its header names."""
    if not records or dry_run:
        return len(records)
    tab = need_tab(sh, title)
    header = list(tab.header)
    while header and not header[-1]:
        header.pop()
    if not header:
        header = list(columns)
    else:
        missing = [c for c in columns if c not in header]
        if missing:  # a Sheet that predates these columns: add them (never reorder), instead of dropping the fields
            needed = len(header) + len(missing)
            if getattr(tab.ws, "col_count", needed) < needed:
                tab.ws.add_cols(needed - tab.ws.col_count)
            tab.ws.update(values=[missing], range_name=sink._cell(1, len(header) + 1))
            header += missing
    rows = [[sink._cell_value(r.get(c), keep_float=True) for c in header] for r in records]
    for i in range(0, len(rows), BATCH):
        tab.ws.append_rows(rows[i : i + BATCH], value_input_option="RAW", table_range="A1")
    return len(rows)


# ── scoring ──────────────────────────────────────────────────────────────────

def recency_score(row: dict, at: datetime | None = None) -> float:
    """1.0 under 24 hours old, then halving every 3 days; unknown date scores 0.5."""
    ts = parse_ts(row.get("posted_at")) or parse_ts(row.get("scraped_at"))
    if ts is None:
        return 0.5
    hours = max(0.0, ((at or now()) - ts).total_seconds() / 3600)
    if hours < 24:
        return 1.0
    return 0.5 ** ((hours - 24) / 72)


def pay_score(row: dict, targets: dict) -> float:
    """Midpoint scaled between floor and stretch (USD, or a currency with both configured); else 0.5."""
    lo, hi = num(row.get("salary_min")), num(row.get("salary_max"))
    points = [v for v in (lo, hi) if v]
    if not points:
        return 0.5
    mid = sum(points) / len(points)
    cur = (str(row.get("salary_currency") or "USD").strip() or "USD").upper()
    if cur == "USD":
        floor, stretch = targets["pay_floor_usd"], targets["pay_stretch_usd"]
    else:
        floor = (targets.get("pay_floor_by_currency") or {}).get(cur)
        stretch = (targets.get("pay_stretch_by_currency") or {}).get(cur)
        if not floor or not stretch:
            return 0.5
    if stretch <= floor:
        return 0.5
    return max(0.0, min(1.0, (mid - floor) / (stretch - floor)))


def _norm_words(text) -> str:
    """Lowercase, accents stripped, every non-alphanumeric run becomes one space, padded for whole-word matching."""
    t = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    return " " + " ".join(re.sub(r"[^a-z0-9]+", " ", t).split()) + " "


@functools.cache
def _tier_words() -> tuple[set, set]:
    """(strict names, corporate suffixes), normalized; read from config/search.yaml on first use."""
    return ({_norm_words(n).strip() for n in config.STRICT_TIER_NAMES},
            {_norm_words(n).strip() for n in config.CORPORATE_SUFFIXES})


def _company_in(company: str, names) -> bool:
    """Whole-word match of any of `names` on the normalized `company` (padded, from _norm_words). Names listed in
    STRICT_TIER_NAMES must be the whole company name, optionally followed only by corporate-suffix words."""
    tokens = company.split()
    strict, suffixes = _tier_words()
    for name in names:
        n = _norm_words(name)
        word = n.strip()
        if not word:
            continue
        if word in strict:
            if tokens[:1] == [word] and all(t in suffixes for t in tokens[1:]):
                return True
        elif n in company:
            return True
    return False


def builtin_tier(company) -> float | None:
    """1.0 for big tech / product companies, 0.3 for IT-services giants, else None. Whole-word, company field only."""
    norm = _norm_words(company)
    if _company_in(norm, config.BIG_TECH):
        return 1.0
    if _company_in(norm, config.SERVICES):
        return 0.3
    return None


def tier_score(row: dict, targets: dict) -> float:
    """targets `company_tiers` override, then built-in big tech 1.0 / services 0.3, then is_priority 0.8,
    yc 0.7, list 0.6, size 0.5, else 0.4."""
    over = {str(k).strip().lower(): v for k, v in (targets.get("company_tiers") or {}).items()}
    val = over.get(str(row.get("company", "")).strip().lower())
    if val is not None:
        return float(TIER_NAMES.get(str(val).lower(), val)) if not isinstance(val, (int, float)) else float(val)
    built = builtin_tier(row.get("company"))
    if built is not None:
        return built
    if truthy(row.get("is_priority")):
        return 0.8
    match = str(row.get("match_type", "")).strip().lower()
    if match == "yc":
        return 0.7
    return {"list": 0.6, "size": 0.5}.get(match, 0.4)


# Small consulting/staffing shops are ranked lower. Override with targets.yaml `consulting_name_terms` /
# `consulting_desc_terms` (plain phrases, matched as whole words; [] turns that half off).
DEFAULT_CONSULTING_NAME_TERMS = [
    "consulting", "consultant", "consultants", "consultancy", "staffing", "infotech", "solutions inc",
    "solutions, inc", "technologies llc", "technologies, llc",
]
DEFAULT_CONSULTING_DESC_TERMS = [
    "our client", "c2c", "corp-to-corp", "corp to corp", "contract-to-hire", "contract to hire", "w2 only", "w-2 only",
    "staffing",
]


@functools.lru_cache(maxsize=16)
def _terms_re(terms: tuple[str, ...]) -> re.Pattern | None:
    if not terms:
        return None
    return re.compile(r"(?<!\w)(?:" + "|".join(re.escape(t) for t in terms) + r")(?!\w)", re.I)


def _consulting_re(targets: dict | None, key: str, default: list[str]) -> re.Pattern | None:
    value = (targets or {}).get(key)
    terms = default if value is None else [str(t).strip() for t in value if str(t).strip()]
    return _terms_re(tuple(terms))


def looks_consulting(row: dict, targets: dict | None = None) -> bool:
    """A small consulting/staffing shop: not a curated/YC/priority company, and name or description says so."""
    if truthy(row.get("is_priority")):
        return False
    if str(row.get("match_type", "")).strip().lower() not in ("", "unlisted", "size"):
        return False
    over = {str(k).strip().lower() for k in ((targets or {}).get("company_tiers") or {})}
    if str(row.get("company", "")).strip().lower() in over:
        return False
    name_re = _consulting_re(targets, "consulting_name_terms", DEFAULT_CONSULTING_NAME_TERMS)
    desc_re = _consulting_re(targets, "consulting_desc_terms", DEFAULT_CONSULTING_DESC_TERMS)
    return bool((name_re and name_re.search(str(row.get("company", ""))))
                or (desc_re and desc_re.search(str(row.get("description", "")))))


def priority(fit10: float, row: dict, targets: dict, at: datetime | None = None) -> float:
    w = {**DEFAULTS["weights"], **(targets.get("weights") or {})}
    total = (
        w["fit"] * (fit10 / 10)
        + w["pay"] * pay_score(row, targets)
        + w["recency"] * recency_score(row, at)
        + w["tier"] * tier_score(row, targets)
    )
    if looks_consulting(row, targets):
        total -= float(targets.get("consulting_penalty", DEFAULTS["consulting_penalty"]) or 0)
    total += sponsor_boost(row, targets)
    return round(max(total, 0.0), 4)


# ── visa sponsorship (international students) ────────────────────────────────
MAX_SPONSOR_BOOST = 0.3


@functools.cache
def _visa_profile() -> dict:
    """The candidate profile for the visa checks; {} when it cannot be loaded (the filter then stays off)."""
    from jobbot import candidate

    try:
        return candidate.load_profile()
    except candidate.CandidateError:
        return {}


def _row_regions(row: dict) -> list[str]:
    region = str(row.get("region", "")).strip().lower() or filters.location_region(str(row.get("location", "")))
    return [r.strip() for r in region.split(",") if r.strip()] or ["us"]


def visa_filter_on(row: dict, targets: dict) -> bool:
    """targets `visa_filter`: on / off, or auto = on when the candidate needs sponsorship in the job's region."""
    mode = targets.get("visa_filter", "auto")
    mode = {True: "on", False: "off"}.get(mode, str(mode).strip().lower())
    if mode == "off":
        return False
    if mode == "on":
        return True
    from jobbot import candidate

    profile = _visa_profile()
    # on only when every region the job is open in would need a visa: a US-or-Europe remote role is fine for someone
    # authorized in the US, whatever its "no sponsorship" line says
    regions = _row_regions(row)
    return bool(profile) and bool(regions) and all(candidate.needs_sponsorship(profile, r) for r in regions)


def row_visa(row: dict) -> tuple[str, int | None]:
    """(visa status from the flags and the posting text, H-1B approvals last year when the job is in the US)."""
    parts = [str(row.get("flags", "")), *flags.tag(str(row.get("description", "")))]
    status = flags.visa_status(",".join(parts))
    record = visa.h1b_record(row.get("company")) if "us" in _row_regions(row) else None
    return status, record


def visa_label(status: str, record: int | None) -> str:
    """Short text for the scorer and the dashboard: sponsors / H-1B: N / no visa, "" when nothing is known."""
    if status == "no":
        return "no visa"
    if status == "sponsors":
        return "sponsors"
    return f"H-1B: {record}" if record else ""


def sponsor_boost(row: dict, targets: dict) -> float:
    if not visa_filter_on(row, targets):
        return 0.0
    status, record = row_visa(row)
    if status == "no" or not (status == "sponsors" or record):
        return 0.0
    boost = float(targets.get("sponsor_boost", DEFAULTS["sponsor_boost"]) or 0)
    return max(0.0, min(boost, MAX_SPONSOR_BOOST))


def visa_pill(row: dict, targets: dict | None = None) -> str:
    """Dashboard pill text for a row; "" when the visa filter is off for it or nothing is known."""
    targets = targets or DEFAULTS
    if not visa_filter_on(row, targets):
        return ""
    return visa_label(*row_visa(row))


# Skill names/aliases that are too generic to count as keyword hits. Override with targets.yaml `prescore_ignore_terms`.
DEFAULT_PRESCORE_IGNORE = ["rest", "api", "git", "containers", "temporal", "probing", "citations", "grounding",
                           "react", "clip", "tf", "s3", "ec2", "cdc", "iam", "kms"]


def prescore_terms(targets: dict) -> list[str]:
    """targets `prescore_terms` if set; else the candidate's own skill names and aliases (resume_master + supplement;
    very short or generic ones dropped). Empty when neither exists: the keyword pre-score is then switched off
    (see `keyword_score` use in `export_new`), so no field is penalized by a built-in list."""
    terms = [str(t) for t in (targets.get("prescore_terms") or []) if str(t).strip()]
    if terms:
        return terms
    found: list[str] = []
    try:
        from jobbot import candidate

        for sk in candidate.load_master().get("skills", []):
            found += [sk.get("name", ""), *(sk.get("aliases") or [])]
    except Exception:  # noqa: BLE001 - no candidate files (tests, fresh checkout): no terms
        pass
    ignore = {str(t).strip().lower() for t in (targets.get("prescore_ignore_terms")
                                                if targets.get("prescore_ignore_terms") is not None
                                                else DEFAULT_PRESCORE_IGNORE)}
    clean = (str(x).strip() for x in found)
    return [t for t in dict.fromkeys(clean) if len(t) > 2 and t.lower() not in ignore]


def keyword_score(row: dict, terms) -> float:
    """0..1: distinct `terms` found as whole words (case-insensitive) in title + description, title hits double,
    divided by 8 and capped at 1. No model involved."""
    title, body = _norm_words(row.get("title")), _norm_words(row.get("description"))
    total = 0
    for term in dict.fromkeys(_norm_words(t) for t in terms):
        if not term.strip():
            continue
        if term in title:
            total += 2
        elif term in body:
            total += 1
    return min(1.0, total / PRESCORE_SATURATION)


def fit_floor(targets: dict) -> float:
    return float(targets.get("min_fit_ready", DEFAULTS["min_fit_ready"]) or 0)


def tailor_floor(targets: dict) -> float:
    """Lowest fit the automatic tailoring picks (`min_fit_tailor`); never below the ready line `min_fit_ready`."""
    return max(float(targets.get("min_fit_tailor", DEFAULTS["min_fit_tailor"]) or 0), fit_floor(targets))


def meets_fit_floor(row: dict, targets: dict) -> bool:
    """True when the row's fit_score is at least `min_fit_ready`; a row with no fit_score is not judged here."""
    fit = num(row.get("fit_score"))
    return fit is None or fit >= fit_floor(targets)


# ── referral companies (applied by hand) ─────────────────────────────────────

def is_manual_company(row: dict, targets: dict) -> bool:
    """True when the row's company matches a `manual_companies` entry (name or alias) as whole words.
    "Intel" does not match "Intelligence". AWS also matches an Amazon posting whose title mentions AWS."""
    company, title = _norm_words(row.get("company")), _norm_words(row.get("title"))
    for entry in targets.get("manual_companies") or []:
        names = [entry] if not isinstance(entry, dict) else [entry.get("name"), *(entry.get("aliases") or [])]
        for name in names:
            n = _norm_words(name)
            if n.strip() and n in company:
                return True
            if n == " aws " and " amazon " in company and " aws " in title:
                return True
    return False


def referral_tag(targets: dict, at: datetime) -> str:
    return f"referral:{local_date(at, targets).isoformat()}"


def _mark_referral(jobs, row: dict, targets: dict, at: datetime) -> None:
    jobs.set(row, "status", "manual")
    jobs.set(row, "apply_notes", _join(referral_tag(targets, at), *_drop(row.get("apply_notes"), "referral:")))


# ── JD trimming ──────────────────────────────────────────────────────────────

WANTED_HEADING = re.compile(
    r"(requirement|qualification|responsibilit|what you.?ll (do|bring|need|be doing)|what we.?re looking for|"
    r"you (have|bring|will)|about you|who you are|the role|in this role|skills|experience|basic|preferred|minimum)",
    re.I,
)


OTHER_HEADING = re.compile(
    r"^(about|benefits|perks|compensation|salary|why|our |life at|location|equal|diversity|how to apply|"
    r"the team|company|who we are|what we offer|we offer|overview|summary)", re.I)

# Boilerplate headings that mention "experience" ("Diverse Experiences") but hold no requirements.
EXCLUDED_HEADING = re.compile(r"(divers|inclusi|equal|accommodat|belong|even if you do not meet|culture)", re.I)
# Sections that state what the candidate must have; kept first so a cap cuts responsibilities before them.
REQUIREMENT_HEADING = re.compile(
    r"(requirement|qualification|what you.?ll (bring|need)|what we.?re looking for|you (have|bring)|about you|"
    r"who you are|skills|experience|basic|preferred|minimum|must have|need)", re.I)
_BULLET = re.compile(r"^\s*([-*•]\s+|\d+[.)]\s+)")
_UNDERLINE = re.compile(r"^\s*[-=_*~#]{3,}\s*$")


def _heading_text(line: str) -> str:
    """The line without markdown heading decoration (`**`, `__`, leading `#`, trailing `:`)."""
    s = line.strip()
    s = re.sub(r"^#+\s*", "", s)
    s = s.replace("**", "").replace("__", "").strip()
    return s.rstrip(":").strip() if s.endswith(":") and len(s) > 1 else s


def _is_heading(line: str) -> bool:
    raw = line.strip()
    if not raw or _UNDERLINE.match(raw) or _BULLET.match(raw):
        return False
    s = _heading_text(raw)
    if not s or len(s) > 70 or s.endswith((".", ",", ";")):
        return False
    return raw.rstrip("*_ ").endswith(":") or bool(
        WANTED_HEADING.search(s) or OTHER_HEADING.search(s)) and len(s.split()) <= 7


def trim_jd(text: str, cap: int = JD_CAP) -> str:
    """Keeps requirements/qualifications/responsibilities sections, requirement sections first (so the cap cuts
    responsibilities before qualifications); falls back to the opening."""
    sections: list[tuple[bool, list[str]]] = []  # (is requirement section, lines)
    cur: list[str] | None = None
    for line in (text or "").splitlines():
        if _UNDERLINE.match(line.strip()):
            continue
        if _is_heading(line):
            h = _heading_text(line)
            if WANTED_HEADING.search(h) and not EXCLUDED_HEADING.search(h):
                cur = [line.strip()]
                sections.append((bool(REQUIREMENT_HEADING.search(h)), cur))
            else:
                cur = None
            continue
        if cur is not None and line.strip():
            cur.append(line.strip())
    if not sections:
        return re.sub(r"\n{2,}", "\n", (text or "").strip())[:cap]
    ordered = [s for s in sections if s[0]] + [s for s in sections if not s[0]]
    return "\n".join("\n".join(lines) for _, lines in ordered)[:cap]


# ── experience requirements (from the FULL description, whatever trim_jd keeps) ──

_NUM_WORDS = "one|two|three|four|five|six|seven|eight|nine|ten"
YEARS_RE = re.compile(
    rf"\b(?:\d{{1,2}}|{_NUM_WORDS})\s*(?:\+|\s*(?:-|–|—|to)\s*(?:\d{{1,2}}|{_NUM_WORDS})\s*\+?)?\s*(?:years?|yrs?)\b",
    re.I)
EXPERIENCE_CONTEXT = re.compile(
    r"(experience|experienced|working|work\b|professional|expertise|background|hands-on|proficien|knowledge|"
    r"industry|development|engineering|track record)", re.I)
# Company history and other non-requirements that mention years ("we have 25 years of experience", "18 years of age").
NOT_A_REQUIREMENT = re.compile(
    r"(years? ago|years? of age|first \w+ years|stayed for|"
    r"\b(we|our|we've|we\u2019ve|we're|us)\b(?!.*\b(you|candidate|must|required|minimum)\b))", re.I)
PREFERRED_HEADING = re.compile(r"(preferred|nice to have|bonus|a plus|desired)", re.I)
EXPERIENCE_REQS_CAP = 400


def extract_experience_reqs(text: str, cap: int = EXPERIENCE_REQS_CAP) -> list[str]:
    """Short sentences from the full posting that state years of experience ("3+ years of ...", "minimum of 4
    years", "3-5 years"), each tagged `(preferred)` when it sits under a preferred/nice-to-have heading. Total
    length is capped; company-history years ("for 25 years", "years ago") are ignored."""
    out: list[str] = []
    total = 0
    preferred = False
    for line in (text or "").splitlines():
        if _UNDERLINE.match(line.strip()):
            continue
        if _is_heading(line):
            preferred = bool(PREFERRED_HEADING.search(_heading_text(line)))
            continue
        body = _BULLET.sub("", line.strip()).replace("**", "").replace("__", "")
        for sent in re.split(r"(?<=[.;!?])\s+", body):
            if not YEARS_RE.search(sent) or not EXPERIENCE_CONTEXT.search(sent) or NOT_A_REQUIREMENT.search(sent):
                continue
            sent = sent.strip()
            if len(sent) > 160:
                m = YEARS_RE.search(sent)
                start = max(0, m.start() - 60)
                if start:  # begin at a word boundary
                    start = sent.find(" ", start) + 1 or start
                sent = sent[start:start + 160].strip()
            if preferred or PREFERRED_HEADING.search(sent):
                sent = "(preferred) " + sent
            if sent in out:
                continue
            if total + len(sent) > cap:
                return out
            out.append(sent)
            total += len(sent)
    return out


# ── export-new ───────────────────────────────────────────────────────────────

def _age_days(row: dict, at: datetime) -> float | None:
    ts = parse_ts(row.get("posted_at")) or parse_ts(row.get("scraped_at"))
    return None if ts is None else (at - ts).total_seconds() / 86400


def applied_counts(sh, at: datetime, days: int = 30) -> dict[str, int]:
    """Applied rows per company over the last `days`, Jobs and Archive together."""
    counts: dict[str, int] = {}
    for title in ("Jobs", "Archive"):
        tab = open_tab(sh, title)
        for r in tab.rows if tab else []:
            if str(r.get("status", "")).strip().lower() != "applied":
                continue
            ts = parse_ts(r.get("applied_at"))
            if ts is not None and (at - ts).days > days:
                continue
            key = str(r.get("company", "")).strip().lower()
            counts[key] = counts.get(key, 0) + 1
    return counts


def title_skip_reason(row: dict) -> str | None:
    """`filter:<why>` when the title fails the scraper's title filter (the same rules, re-applied to Sheet rows)."""
    why = filters.title_reject_reason(str(row.get("title", "")))
    return f"filter:{why}" if why else None


def skip_reason(row: dict, targets: dict, at: datetime) -> str | None:
    company = str(row.get("company", "")).strip().lower()
    if any(str(b).strip().lower() in company for b in targets["blocklist"] if str(b).strip()):
        return "blocklist"
    if title_reason := title_skip_reason(row):
        return title_reason
    location = str(row.get("location", ""))
    region = (str(row.get("region", "")).strip().lower() or filters.location_region(location))
    allowed = {str(r).lower() for r in targets["regions"]}
    if not filters._is_target_location(location):
        return "location outside US/Europe"
    if not region and filters.location_unidentified(location):
        return "location not identifiably US"
    regs = {r.strip() for r in region.split(",") if r.strip()}
    if regs and not regs & allowed:
        return "location outside target regions"
    age = _age_days(row, at)
    if age is not None and age > targets["max_age_days"]:
        return f"older than {targets['max_age_days']} days"
    cur = (str(row.get("salary_currency") or "USD").strip() or "USD").upper()
    top = num(row.get("salary_max")) or num(row.get("salary_min"))
    floor = targets["pay_floor_usd"] if cur == "USD" else (targets.get("pay_floor_by_currency") or {}).get(cur)
    if top and floor and top < floor:
        return f"pay {int(top)} {cur} below floor {int(floor)}"
    return None


RATE_ATTEMPT_RE = re.compile(r"^rate-attempt:(\d+):(\d{4}-\d{2}-\d{2})$")


def rate_attempts(row: dict) -> tuple[int, date | None]:
    """(failed scoring attempts, local date of the last one) from the `rate-attempt:N:DATE` tag in apply_notes."""
    for seg in _segments(row.get("apply_notes")):
        m = RATE_ATTEMPT_RE.match(seg)
        if m:
            return int(m.group(1)), date.fromisoformat(m.group(2))
    return 0, None


def export_new(sh, max_n: int, out: Path, dry_run: bool, targets: dict | None = None, guard=None,
               fresh_hours: float | None = None) -> dict:
    targets = targets or get_targets()
    guard = guard or get_guard()
    at = now()
    jobs = need_tab(sh, "Jobs")
    cap = targets["per_company_per_30d"]
    done = applied_counts(sh, at)
    today = local_date(at, targets)
    rated_today = sum(1 for r in jobs.rows
                      if (ts := parse_ts(r.get("rated_at"))) is not None and local_date(ts, targets) == today)
    rated_today += sum(1 for r in jobs.rows  # a scorer attempt that failed today still cost a scoring call
                       if str(r.get("status", "")).strip().lower() in ("", "new")
                       and rate_attempts(r)[1] == today)
    max_n = max(0, min(max_n, int(targets.get("rate_max_per_day", max_n)) - rated_today))
    if fresh_hours:  # fresh run: its own, smaller per-run cap on top of the daily one
        max_n = min(max_n, int(targets.get("fresh_max_per_run", DEFAULTS["fresh_max_per_run"])))
    terms = prescore_terms(targets)
    prescore_min = float(targets.get("prescore_min", DEFAULTS["prescore_min"]) or 0)
    cands, skipped, held, deferred, no_text_deferred = [], {}, 0, 0, 0
    for r in jobs.rows:  # rows rated before the title filter existed: clean up the ones that fail it now
        if str(r.get("status", "")).strip().lower() == "rated" and (reason := title_skip_reason(r)):
            skipped[r["job_key"]] = reason
            jobs.set(r, "status", "skip")
            jobs.set(r, "fit_notes", f"skip: {reason}")
    for r in jobs.rows:
        if str(r.get("status", "")).strip().lower() not in ("", "new"):
            continue
        if fresh_hours:  # only rows posted (else scraped) within the window; the rest stay new for the daily run
            if not within_hours(r, fresh_hours, at, targets):
                continue
        reason = skip_reason(r, targets, at)
        if not reason and rate_attempts(r)[0] >= MAX_RATE_ATTEMPTS:
            reason = f"scorer failed {MAX_RATE_ATTEMPTS}x"
        if not reason and done.get(str(r.get("company", "")).strip().lower(), 0) >= cap:
            reason = f"company cap {cap}/30d reached"
        visa_note = ""
        if not reason and visa_filter_on(r, targets):
            status, record = row_visa(r)
            if status == "no":
                reason = "filter:visa (no sponsorship)"
            else:
                visa_note = visa_label(status, record)
        verdict = {}
        if not reason:
            verdict = guard(r.get("description", ""), "text")
            if verdict.get("exit_code") == 2:
                held += 1  # gate did not run: leave the row new, never export unscreened text
                continue
            if verdict.get("exit_code") == 1:
                # The scraper leaves descriptions empty after rate limits; give the details fetch time to fill it.
                scraped = parse_ts(r.get("scraped_at")) or parse_ts(r.get("posted_at"))
                if scraped is not None and (at - scraped).total_seconds() / 86400 <= NO_TEXT_GRACE_DAYS:
                    no_text_deferred += 1
                    continue
                reason = "no posting text"
            elif terms and keyword_score(r, terms) < prescore_min:
                reason = "low keyword match"
        if reason:
            skipped[r["job_key"]] = reason
            jobs.set(r, "status", "skip")
            jobs.set(r, "fit_notes", f"skip: {reason}")
            continue
        r["_kw"] = keyword_score(r, terms)
        r["_rank"] = (0.45 * r["_kw"] + 0.25 * tier_score(r, targets) + 0.20 * recency_score(r, at)
                      + 0.10 * pay_score(r, targets))
        r["_guard"] = verdict
        r["_visa"] = visa_note
        cands.append(r)
    cands.sort(key=lambda r: r["_rank"], reverse=True)
    chosen, per_co = [], {}
    for r in cands:
        co = str(r.get("company", "")).strip().lower()
        room = cap - done.get(co, 0)
        if len(chosen) < max_n and per_co.get(co, 0) < room:
            per_co[co] = per_co.get(co, 0) + 1
            chosen.append(r)
        else:  # not a real reason to skip: the row stays new and competes again next run
            deferred += 1
    records = []
    for r in chosen:
        g = r["_guard"]
        if "guard" in jobs.index:
            jobs.set(r, "guard", g.get("verdict_line", ""))
        records.append({
            "job_key": r["job_key"], "company": r["company"], "title": r["title"], "location": r["location"],
            "url": r["url"], "ats": r["ats"], "posted_at": r["posted_at"], "match_type": r["match_type"],
            "is_priority": truthy(r["is_priority"]), "apply_channel": r.get("apply_channel", ""),
            "salary_min": num(r["salary_min"]),
            "salary_max": num(r["salary_max"]), "salary_currency": r["salary_currency"], "flags": r["flags"],
            "guard": g.get("verdict_line", ""), "keyword_score": round(r["_kw"], 3),
            "description": trim_jd(g.get("clean_text", ""), JD_CAP),
            "experience_reqs": extract_experience_reqs(g.get("clean_text", "")),
            **({"visa": r["_visa"]} if r.get("_visa") else {}),
        })
    # The file is local scratch, so a dry run writes it too; only Sheet writes are suppressed.
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in records), encoding="utf-8")
    writes = jobs.flush(dry_run)
    return {"exported": records, "skipped": skipped, "held_guard_failed": held, "deferred": deferred,
            "deferred_no_text": no_text_deferred, "export_limit": max_n, "cell_writes": writes}


# ── tailor backlog ───────────────────────────────────────────────────────────

def _default_variant() -> str:
    from jobbot import candidate

    return candidate.default_variant()


VARIANT_RE = re.compile(r"\bvariant=([a-z][a-z0-9_]*)\b")


def _split_list(value) -> list[str]:
    return [p.strip() for p in str(value or "").split(";") if p.strip()]


RESUME_SOURCES = ("resume_master.yaml", "supplement.yaml", "variants.yaml")
REPO_ROOT = Path(__file__).resolve().parents[1]


# profile.yaml fields printed on a resume (render_resume: header, name, education). Only a change to one of these makes
# resumes outdated; form answers, salary, EEO and the rest of profile.yaml do not.
PROFILE_RESUME_FIELDS = ("name", "resume_header", "education", "links", "phone", "email", "location")
PROFILE_STAMP = ".profile_resume_stamp.json"


def profile_resume_changed_at(cand_dir: Path) -> float:
    """When the resume part of profile.yaml last changed (0 when unknown). A fingerprint of PROFILE_RESUME_FIELDS is
    kept in <cand_dir>/.profile_resume_stamp.json; when it differs, the change dates from profile.yaml's mtime. The
    first call only records the fingerprint (0: nothing becomes outdated just because the stamp is new)."""
    import hashlib

    import yaml

    prof = Path(cand_dir) / "profile.yaml"
    stamp = Path(cand_dir) / PROFILE_STAMP
    try:
        data = yaml.safe_load(prof.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return 0.0
    part = {k: data.get(k) for k in PROFILE_RESUME_FIELDS} if isinstance(data, dict) else {}
    digest = hashlib.sha256(json.dumps(part, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    try:
        old = json.loads(stamp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = None
    if isinstance(old, dict) and old.get("sha256") == digest:
        return float(old.get("since") or 0.0)
    since = prof.stat().st_mtime if isinstance(old, dict) else 0.0
    try:
        tmp = stamp.with_suffix(".tmp")
        tmp.write_text(json.dumps({"sha256": digest, "since": since}), encoding="utf-8")
        tmp.replace(stamp)
    except OSError:
        pass
    return since


def resume_sources_mtime(cand_dir: Path | None = None) -> float:
    """Newest modification time of the files every resume is built from (0 when none can be read): resume_master,
    supplement, variants, and the last change to the resume part of profile.yaml (header, name, education)."""
    if cand_dir is None:
        from jobbot import candidate

        cand_dir = Path(candidate.candidate_dir())
    times = [(Path(cand_dir) / n).stat().st_mtime for n in RESUME_SOURCES if (Path(cand_dir) / n).is_file()]
    times.append(profile_resume_changed_at(Path(cand_dir)))
    return max(times, default=0.0)


def resume_is_stale(row: dict, sources_mtime: float, root: Path = REPO_ROOT) -> bool:
    """True when the row has a resume_file that is missing or older than the resume sources (it must be re-tailored
    before it is sent). A row without a resume_file is not stale: it was never tailored."""
    rf = str(row.get("resume_file", "") or "").strip()
    if not rf or sources_mtime <= 0:
        return False
    path = Path(rf) if Path(rf).is_absolute() else root / rf
    return not path.is_file() or path.stat().st_mtime < sources_mtime


STALE_RETAILOR_FROM = ("ready", "manual")


def export_tailor_backlog(sh, max_n: int, out: Path, dry_run: bool, targets: dict | None = None, guard=None,
                          hot_only: bool = False, include_stale: bool = True, job_keys: list[str] | None = None,
                          sources_mtime: float | None = None, root: Path = REPO_ROOT, force: bool = False) -> dict:
    """Rated rows that never got a resume (fit >= min_fit_tailor, not disqualified, no resume_file), best priority
    first; then (`include_stale`) ready/manual rows whose resume is older than resume_master/supplement/variants, so
    a resume-source change is re-tailored over the following runs. `job_keys`: only these rows (a stale or untailored
    one), for a re-tailor on demand: those rows skip the fit floor (`explicit`), and a rated, never-tailored one is
    a hand pick (`manual_pick`): it ends as `manual`, even below min_fit_tailor. Rows are written to `out` in the shape
    `rating_tools tailor-plan` merges with a chunk's own rows. The rating fields come from the Sheet;
    best_variant is the `variant=` note `finalize` wrote into fit_notes. The posting text
    is re-screened by the guard like export_new (a row the guard cannot screen is held back). `hot_only`: just rows
    with a hot stamp (fresh runs). `force` (with `job_keys` only): a listed ready/manual row with a resume is
    re-tailored even when that resume is current (the dashboard's Re-tailor button). The file is local scratch, so a
    dry run writes it too."""
    targets = targets or get_targets()
    guard = guard or get_guard()
    jobs = need_tab(sh, "Jobs")
    floor = tailor_floor(targets)
    if include_stale or job_keys:
        mtime = resume_sources_mtime() if sources_mtime is None else sources_mtime
    else:
        mtime = 0.0
    wanted = set(job_keys) if job_keys else None
    cands = []
    for r in jobs.rows:
        if wanted is not None and r["job_key"] not in wanted:
            continue
        st = str(r.get("status", "")).strip().lower()
        fresh = st == "rated" and not str(r.get("resume_file", "")).strip()
        stale = ((include_stale or wanted is not None) and st in STALE_RETAILOR_FROM
                 and (resume_is_stale(r, mtime, root)
                      or (force and wanted is not None and bool(str(r.get("resume_file", "")).strip()))))
        if not (fresh or stale):
            continue
        fit = num(r.get("fit_score"))
        if fit is None or (wanted is None and fit < floor) or "DQ:" in str(r.get("fit_notes", "")):
            continue
        if hot_only and not str(r.get("hot", "")).strip():
            continue
        cands.append((fit, r, fresh))
    # never-tailored rows first, then stale ones; best priority first within each
    cands.sort(key=lambda c: (c[2], _prio(c[1]), c[0]), reverse=True)
    records, held = [], 0
    for fit, r, _fresh in cands:
        if len(records) >= max(0, max_n):
            break
        verdict = guard(r.get("description", ""), "text")
        if verdict.get("exit_code") != 0:
            held += 1
            continue
        notes = str(r.get("fit_notes", ""))
        m = VARIANT_RE.search(notes)
        records.append({
            "job_key": r["job_key"], "company": r["company"], "title": r["title"], "location": r.get("location", ""),
            "url": r.get("url", ""), "ats": r.get("ats", ""), "posted_at": r.get("posted_at", ""),
            "apply_channel": r.get("apply_channel", ""), "flags": r.get("flags", ""),
            "guard": verdict.get("verdict_line", ""),
            "description": trim_jd(verdict.get("clean_text", ""), JD_CAP),
            "fit": fit, "must_haves": _split_list(r.get("must_haves")),
            "nice_to_haves": _split_list(r.get("nice_to_haves")), "missing": _split_list(r.get("missing_reqs")),
            "best_variant": m.group(1) if m else _default_variant(), "reason": notes.split(" | ")[0] if notes else "",
            "priority": _prio(r), "disqualified": False, "hot": bool(str(r.get("hot", "")).strip()),
        })
        if wanted is not None:
            records[-1]["explicit"] = True
            if fresh:
                records[-1]["manual_pick"] = True
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in records), encoding="utf-8")
    return {"exported": records, "candidates": len(cands), "held_guard_failed": held}


# ── import-ratings ───────────────────────────────────────────────────────────

LIST_FIELDS = ("must_haves", "nice_to_haves", "missing_reqs")
TEXT_FIELDS = ("fit_notes", "tailor_decision", "coverage", "resume_file", "cover_letter_file", "apply_notes",
               "contact_plan")


def validate_rating(rec) -> str | None:
    if not isinstance(rec, dict):
        return "not an object"
    if not rec.get("job_key"):
        return "missing job_key"
    if rec.get("status", "rated") not in RATE_STATUSES:
        return f"bad status {rec.get('status')!r}"
    fit = rec.get("fit_score", rec.get("fit"))
    if fit is not None and (isinstance(fit, bool) or not isinstance(fit, (int, float)) or not 0 <= fit <= 10):
        return "fit_score must be a number 0-10"
    if fit is None and rec.get("status", "rated") != "ready":
        return "missing fit_score"
    for f in LIST_FIELDS:
        if f in rec and not isinstance(rec[f], (list, str)):
            return f"{f} must be a list"
    if rec.get("tailor_decision") not in (None, "", "as_is", "swap", "reword", "gap"):
        return "bad tailor_decision"
    return None


def _becomes_hot(row: dict, fit, status: str, disqualified: bool, targets: dict) -> bool:
    """Hot: fit >= hot_min_fit (and the ready floor), not disqualified, rated/ready/manual (a rated row is hot ahead
    of tailoring so a fresh run tailors it first), posted within hot_max_age_hours. Already-hot rows keep their
    stamp."""
    if disqualified or str(row.get("hot", "")).strip() or status not in ("rated", "ready", "manual"):
        return False
    if fit < max(float(targets.get("hot_min_fit", DEFAULTS["hot_min_fit"])), fit_floor(targets)):
        return False
    max_h = float(targets.get("hot_max_age_hours", DEFAULTS["hot_max_age_hours"]))
    return within_hours(row, max_h, now(), targets)


NOTES_ONLY_KEYS = {"job_key", "status", "apply_notes", "contact_plan"}


def _is_notes_only(rec: dict) -> bool:
    """A notes record from `rating_tools notes`: only apply_notes/contact_plan, no rating fields."""
    return (set(rec) <= NOTES_ONLY_KEYS and ("apply_notes" in rec or "contact_plan" in rec)
            and rec.get("status", "ready") == "ready")


def _apply_notes_only(jobs, row: dict, rec: dict) -> None:
    """Writes notes without touching status, fit or priority; keeps referral:/manual:/claimed: tags."""
    if "contact_plan" in rec and "contact_plan" in jobs.index:
        jobs.set(row, "contact_plan", join_list(rec["contact_plan"]))
    if rec.get("apply_notes"):
        keep = ("referral:", "manual:", "claimed:")
        tags = [seg for seg in _segments(row.get("apply_notes")) if seg.startswith(keep)]
        jobs.set(row, "apply_notes", _join(*tags, join_list(rec["apply_notes"])))


def import_ratings(sh, path: Path, dry_run: bool, targets: dict | None = None) -> dict:
    targets = targets or get_targets()
    jobs = need_tab(sh, "Jobs")
    by_key = {r["job_key"]: r for r in jobs.rows}
    ok, rejected, failed_attempts = 0, [], 0
    for ln, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            rejected.append((ln, "invalid JSON"))
            continue
        if isinstance(rec, dict) and rec.get("rate_attempt"):  # the scorer returned nothing usable for this row
            row = by_key.get(rec.get("job_key"))
            if row is None:
                rejected.append((ln, "unknown job_key"))
            elif str(row.get("status", "")).strip().lower() not in ("", "new"):
                rejected.append((ln, f"row status is {row.get('status')!r}"))
            else:
                n = rate_attempts(row)[0] + 1
                tag = f"rate-attempt:{n}:{local_date(now(), targets).isoformat()}"
                jobs.set(row, "apply_notes", _join(*_drop(row.get("apply_notes"), "rate-attempt:"), tag))
                failed_attempts += 1
            continue
        if isinstance(rec, dict) and _is_notes_only(rec):
            row = by_key.get(rec.get("job_key"))
            if row is None:
                rejected.append((ln, "unknown job_key"))
            elif str(row.get("status", "")).strip().lower() not in ("ready", "manual"):
                rejected.append((ln, f"row status is {row.get('status')!r}"))
            else:
                _apply_notes_only(jobs, row, rec)
                ok += 1
            continue
        err = validate_rating(rec)
        row = by_key.get(rec.get("job_key")) if not err else None
        if not err and row is None:
            err = "unknown job_key"
        current = str(row.get("status", "")).strip().lower() if row else ""
        if not err and current == "manual" and rec.get("status") == "ready":
            pass  # a re-tailored resume for a row the user applies to by hand: keeps status manual (below)
        elif not err and current not in RATABLE_FROM | {"ready"}:
            err = f"row status is {row.get('status')!r}"
        if not err and current == "ready" and rec.get("status", "rated") != "ready":
            # a rated/skip record never downgrades a ready row (reserve_manual demotes stale ready rows itself)
            err = "row is ready; a rated/skip record cannot downgrade it"
        if err:
            rejected.append((ln, err))
            continue
        status = rec.get("status", "rated")
        fit = rec.get("fit_score", rec.get("fit"))
        if rec.get("disqualified"):
            fit = 0
        if fit is None:
            fit = num(row.get("fit_score")) or 0
        for col in LIST_FIELDS:
            if col in rec:
                jobs.set(row, col, join_list(rec[col]))
        for col in TEXT_FIELDS:
            if col in rec:
                jobs.set(row, col, join_list(rec[col]))
        if "notes" in rec and "fit_notes" not in rec:
            jobs.set(row, "fit_notes", join_list(rec["notes"]))
        jobs.set(row, "fit_score", fit)
        jobs.set(row, "pay_score", round(pay_score(row, targets), 3))
        jobs.set(row, "priority", priority(fit, row, targets))
        if "rated_at" in jobs.index:
            jobs.set(row, "rated_at", iso(now()))
        if status == "ready" and rec.get("manual_pick"):
            status = "manual"  # a hand-picked tailor (dashboard): the user applies by hand, whatever the fit
        if status == "ready" and fit < fit_floor(targets):
            status = "rated"  # below min_fit_ready: never ready, never tailored or referral-tagged as a candidate
        if current == "manual" and status == "ready":
            status = "manual"
        jobs.set(row, "status", "skip" if rec.get("disqualified") and status == "rated" else status)
        if status == "ready" and not (rec.get("disqualified")) and is_manual_company(row, targets):
            _mark_referral(jobs, row, targets, now())
            status = "manual"
        if _becomes_hot(row, fit, status, bool(rec.get("disqualified")), targets) and "hot" in jobs.index:
            jobs.set(row, "hot", iso(now()))
        ok += 1
    writes = jobs.flush(dry_run)
    return {"rated": ok, "rejected": rejected, "cell_writes": writes, "failed_attempts": failed_attempts}


# ── log-run ──────────────────────────────────────────────────────────────────

def log_run(sh, mode: str, status: str, note: str, rows: int = 0, duration_s: int = 0,
            dry_run: bool = False) -> dict:
    """Appends one Runs row for a non-scraper run (e.g. the rating loop)."""
    if status not in ("ok", "error"):
        raise ValueError("status must be ok or error")
    row = {"run_at": iso(now()), "mode": mode, "slot": "", "sources": f"status={status}",
           "filters": note if status == "ok" else "", "rows_written": rows,
           "errors": note if status == "error" else "", "duration_s": duration_s}
    if not dry_run:
        sink.append_run(sh, row)
    return row


# ── claim / finish / reclaim ─────────────────────────────────────────────────

def _prio(r: dict) -> float:
    return num(r.get("priority")) or 0.0


def _claim_key(r: dict) -> tuple[int, float]:
    """Sort key (descending): hot rows first, then priority."""
    return (1 if str(r.get("hot", "")).strip() else 0, _prio(r))


HOT_STATUSES = ("ready", "manual")


def hot_rows(sh, include_rated: bool = False) -> list[dict]:
    """Hot rows not yet applied (status ready/manual; `include_rated` adds rated rows awaiting tailoring), hottest
    and best first."""
    allowed = HOT_STATUSES + (("rated",) if include_rated else ())
    jobs = need_tab(sh, "Jobs")
    rows = [r for r in jobs.rows if str(r.get("hot", "")).strip()
            and str(r.get("status", "")).strip().lower() in allowed]
    rows.sort(key=_prio, reverse=True)
    keys = ("job_key", "company", "title", "url", "fit_score", "priority", "status", "posted_at", "hot",
            "hot_notified")
    return [{k: r.get(k, "") for k in keys} for r in rows]


def mark_notified(sh, job_keys: list[str], dry_run: bool) -> int:
    jobs = need_tab(sh, "Jobs")
    if "hot_notified" not in jobs.index:
        raise RuntimeError("Jobs tab lacks hot_notified; run the scraper once (ensure_tabs)")
    stamp = iso(now())
    for r in jobs.rows:
        if r["job_key"] in job_keys:
            jobs.set(r, "hot_notified", stamp)
    return jobs.flush(dry_run)


def pick_claim(rows: list[dict], ats: str | None, counts: dict[str, int], cap: int,
               targets: dict | None = None) -> dict | None:
    ready = [r for r in rows if str(r.get("status", "")).strip().lower() == "ready"
             and counts.get(str(r.get("company", "")).strip().lower(), 0) < cap
             and not (targets and is_manual_company(r, targets))]
    if ats:
        pool = [r for r in ready if str(r.get("ats", "")).strip().lower() == ats.lower()]
        pool.sort(key=_claim_key, reverse=True)
        return pool[0] if pool else None
    ready.sort(key=_claim_key, reverse=True)
    top = ready[:CLAIM_POOL]
    hot = [r for r in top if str(r.get("hot", "")).strip()]
    if hot:  # hot rows are claimed first, preferred-ATS or not
        top = hot
    pref = [r for r in top if str(r.get("ats", "")).strip().lower() in PREFERRED_ATS]
    return (pref or top or [None])[0]


CLAIM_FIELDS = ("job_key", "url", "ats", "apply_channel", "resume_file", "cover_letter_file", "fit_notes",
                "company", "title", "region", "must_haves", "nice_to_haves")


NOTE_SEP = " | "
CLAIM_TS_RE = re.compile(r"^claimed:(\d{4}-\d\d-\d\dT[\d:]+Z)")


def _segments(notes) -> list[str]:
    return [p.strip() for p in str(notes or "").split(NOTE_SEP) if p.strip()]


def _drop(notes, *prefixes: str) -> list[str]:
    """Segments of `notes` that do not start with any of `prefixes` (founder notes and other tags stay)."""
    return [p for p in _segments(notes) if not p.startswith(prefixes)]


def _join(*parts) -> str:
    return NOTE_SEP.join(p for p in parts if p)


def _claim_time(notes) -> datetime | None:
    for seg in _segments(notes):
        m = CLAIM_TS_RE.match(seg)
        if m:
            return parse_ts(m.group(1))
    return None


def is_indeed_url(url) -> bool:
    host = (urlparse(str(url or "").strip()).hostname or "").lower()
    return host == "indeed.com" or host.endswith(".indeed.com")


CLAIM_BY_KEY_FROM = ("ready", "manual")  # a manual row is claimed only when the user names it (Apply to selected)


def back_status(row: dict) -> str:
    """Where a released, requeued or reclaimed row goes: `manual` when it carries a manual: tag (the user's
    Manual only or the daily reservation), so no apply session picks it on its own; else `ready`."""
    return "manual" if any(s.startswith("manual:") for s in _segments(row.get("apply_notes"))) else "ready"


def claim(sh, ats: str | None, dry_run: bool, targets: dict | None = None, job_key: str | None = None,
          exclude: list[str] | None = None, skip_without_account: bool = False,
          work: Path | None = None, skip_workday_without_account: bool = False) -> dict | None:
    """Claims the best ready row (or the row `job_key`, which may also be a manual row the user picked; a referral
    company's row never). A dry run with job_key returns any non-applied row.
    `exclude`: job_keys never returned (a dry run changes nothing, so it would hand back the same top row).
    `skip_without_account` (alias `skip_workday_without_account`): rows whose login site (Workday tenant, iCIMS,
    ...) has no entry in the accounts ledger (work/apply/accounts.jsonl) are not returned.
    Rows whose url is an Indeed listing are never claimed: they wait for link resolution."""
    targets = targets or get_targets()
    at = now()
    jobs = need_tab(sh, "Jobs")  # fresh read just before choosing
    today = local_date(at, targets)
    forced = bool(job_key) and dry_run  # rehearsal: bypass status and caps, write nothing
    in_flight = 0
    for r in jobs.rows:
        st = str(r.get("status", "")).lower()
        if st == "applying":
            in_flight += 1
        elif st == "applied":
            ts = parse_ts(r.get("applied_at"))
            if ts is not None and local_date(ts, targets) == today:
                in_flight += 1
    if in_flight >= targets["apply_max_per_day"] and not forced:
        return None
    if job_key:
        row = next((r for r in jobs.rows if r["job_key"] == job_key), None)
        status = str(row.get("status", "")).strip().lower() if row else ""
        if row is None or status == "applied" or (not dry_run and status not in CLAIM_BY_KEY_FROM):
            return None
        if not dry_run and is_indeed_url(row.get("url")):
            return None  # waits for its real application link
        if not dry_run and is_manual_company(row, targets):
            return None  # referral company: applied by hand
        counts = applied_counts(sh, at)
        if not dry_run and counts.get(str(row.get("company", "")).strip().lower(), 0) >= targets["per_company_per_30d"]:
            return None
    else:
        skip = set(exclude or [])
        skip |= {r["job_key"] for r in jobs.rows if is_indeed_url(r.get("url"))}
        if skip_without_account or skip_workday_without_account:
            from scripts import apply_tools as wd_tools  # lazy: apply_tools imports this module

            skip |= wd_tools.rows_without_account(jobs.rows, work or ROOT / "work")
        row = pick_claim([r for r in jobs.rows if r["job_key"] not in skip], ats, applied_counts(sh, at),
                         targets["per_company_per_30d"], targets)
    if row is None:
        return None
    stamp = f"claimed:{iso(at)}:{secrets.token_hex(4)}"
    if not dry_run:
        jobs.set(row, "status", "applying")
        jobs.set(row, "apply_notes", _join(stamp, *_drop(row.get("apply_notes"), "claimed:")))
        jobs.flush()
        check = next((r for r in need_tab(sh, "Jobs").rows if r["job_key"] == row["job_key"]), None)
        if not check or check.get("status") != "applying" or stamp not in _segments(check.get("apply_notes")):
            return None  # someone else changed it; caller can retry
    return {k: row.get(k, "") for k in CLAIM_FIELDS}


def claim_refusal(sh, job_key: str, dry_run: bool, targets: dict | None = None) -> str:
    """Why `claim(job_key=...)` returned nothing, in words the user can act on (same checks, same order)."""
    targets = targets or get_targets()
    at = now()
    jobs = need_tab(sh, "Jobs")
    row = next((r for r in jobs.rows if r["job_key"] == job_key), None)
    if row is None:
        return "not in the Sheet"
    status = str(row.get("status", "")).strip().lower()
    today = local_date(at, targets)
    in_flight = sum(1 for r in jobs.rows if str(r.get("status", "")).lower() == "applying" or (
        str(r.get("status", "")).lower() == "applied" and (ts := parse_ts(r.get("applied_at"))) is not None
        and local_date(ts, targets) == today))
    if in_flight >= targets["apply_max_per_day"] and not dry_run:
        return f"today's application limit is reached ({in_flight} of apply_max_per_day {targets['apply_max_per_day']})"
    if status == "applied":
        return "already applied"
    if status == "applying":
        return "another apply session has it right now"
    if not dry_run and status not in CLAIM_BY_KEY_FROM:
        return f"status is {status!r}; only ready or manual rows can be applied to"
    if not dry_run and is_indeed_url(row.get("url")):
        return ("the link is still the Indeed listing (no company application page found yet): apply by hand, "
                "or put the company's posting link on the row")
    if not dry_run and is_manual_company(row, targets):
        return "referral company: ask for the referral and apply by hand"
    company = str(row.get("company", "")).strip().lower()
    n = applied_counts(sh, at).get(company, 0)
    if not dry_run and n >= targets["per_company_per_30d"]:
        return (f"{n} applications to {row.get('company', '')} in the last 30 days "
                f"(per_company_per_30d is {targets['per_company_per_30d']})")
    return "the row changed while it was being claimed (another session or the dashboard); try again"


def release(sh, job_key: str, note: str, dry_run: bool) -> dict:
    """Puts an `applying` row back to `ready`, or `manual` for a picked manual row (the user skipped it or the session
    was cut short)."""
    jobs = need_tab(sh, "Jobs")
    row = next((r for r in jobs.rows if r["job_key"] == job_key), None)
    if row is None:
        raise LookupError(f"job_key {job_key} not found")
    if str(row.get("status", "")).strip().lower() != "applying":
        raise ValueError(f"row is {row.get('status')!r}; only an applying row can be released")
    stamp = f"released:{iso(now())}" + (f" {note.strip()}" if note.strip() else "")
    back = back_status(row)
    jobs.set(row, "status", back)
    # keep the claim stamp as history (the row is no longer applying, so reclaim ignores it)
    jobs.set(row, "apply_notes", _join(*_segments(row.get("apply_notes")), stamp))
    return {"job_key": job_key, "status": back, "cell_writes": jobs.flush(dry_run)}


FINISH_FROM = ("applying", "manual", "needs_human", "ready")


def finish(sh, job_key: str, status: str, reason: str, confirmation: str, record_file: str,
           notes: str, dry_run: bool, force: bool = False) -> dict:
    if status not in ("applied", "needs_human"):
        raise ValueError("status must be applied or needs_human")
    jobs = need_tab(sh, "Jobs")
    row = next((r for r in jobs.rows if r["job_key"] == job_key), None)
    if row is None:
        raise LookupError(f"job_key {job_key} not found")
    current = str(row.get("status", "")).strip().lower()
    if current == "applied" and not force:
        raise ValueError(f"row {job_key} is already applied; pass --force to change it")
    if current not in FINISH_FROM and not (force and current == "applied"):
        raise ValueError(f"row is {row.get('status')!r}; only {', '.join(FINISH_FROM)} rows can be finished")
    jobs.set(row, "status", status)
    if status == "applied":
        jobs.set(row, "applied_at", iso(now()))
    if reason:
        jobs.set(row, "needs_human_reason", reason)
    elif status == "applied" and str(row.get("needs_human_reason", "")).strip():
        jobs.set(row, "needs_human_reason", "")  # a stale reason from an earlier needs_human round
    if confirmation:
        jobs.set(row, "confirmation", confirmation)
    if record_file:
        jobs.set(row, "record_file", record_file)
    kept = _drop(row.get("apply_notes"), "claimed:")  # the claim is over; other notes and tags stay
    if notes or kept != _segments(row.get("apply_notes")):
        jobs.set(row, "apply_notes", _join(*kept, notes.strip() if notes else ""))
    return {"job_key": job_key, "status": status, "cell_writes": jobs.flush(dry_run)}


MANUAL_APPLY_FROM = ("ready", "manual", "rated", "new", "needs_human")
UNDO_COLUMNS = ("status", "fit_notes", "apply_notes", "applied_at", "needs_human_reason")
NOT_INTERESTED_NOTE = "user: not interested"


def _find_row(jobs, job_key: str) -> dict:
    row = next((r for r in jobs.rows if r["job_key"] == job_key), None)
    if row is None:
        raise LookupError(f"job_key {job_key} not found")
    return row


def _prior(row: dict) -> dict:
    return {c: str(row.get(c, "") or "") for c in UNDO_COLUMNS}


def mark_manual_applied(sh, job_key: str, dry_run: bool) -> dict:
    """Records an application the user did by hand: status applied, applied_at now, note `manual-apply:<date>`."""
    jobs = need_tab(sh, "Jobs")
    row = _find_row(jobs, job_key)
    current = str(row.get("status", "")).strip().lower()
    if current not in MANUAL_APPLY_FROM:
        raise ValueError(f"row is {row.get('status')!r}; only {', '.join(MANUAL_APPLY_FROM)} rows can be marked")
    prior = _prior(row)
    at = now()
    jobs.set(row, "status", "applied")
    jobs.set(row, "applied_at", iso(at))
    kept = _drop(row.get("apply_notes"), "claimed:", "manual-apply:")
    jobs.set(row, "apply_notes", _join(*kept, f"manual-apply:{local_date(at).isoformat()}"))
    return {"job_key": job_key, "status": "applied", "prior": prior, "cell_writes": jobs.flush(dry_run)}


def mark_not_interested(sh, job_key: str, dry_run: bool) -> dict:
    """Not interested: status skip, fit_notes prefixed `user: not interested`. Not allowed on applied rows."""
    jobs = need_tab(sh, "Jobs")
    row = _find_row(jobs, job_key)
    current = str(row.get("status", "")).strip().lower()
    if current in ("applied", "applying"):
        raise ValueError(f"row is {row.get('status')!r}; cannot mark it not interested")
    prior = _prior(row)
    old = str(row.get("fit_notes", "") or "").strip()
    jobs.set(row, "status", "skip")
    if not old.startswith(NOT_INTERESTED_NOTE):
        jobs.set(row, "fit_notes", f"{NOT_INTERESTED_NOTE} | {old}" if old else NOT_INTERESTED_NOTE)
    return {"job_key": job_key, "status": "skip", "prior": prior, "cell_writes": jobs.flush(dry_run)}


MANUAL_ONLY_FROM = ("ready", "rated", "new", "needs_human")
MANUAL_ONLY_TAG = "manual:user"


def mark_manual_only(sh, job_key: str, dry_run: bool) -> dict:
    """The user will apply by hand: status manual (never claimed by an apply session), note `manual:user`."""
    jobs = need_tab(sh, "Jobs")
    row = _find_row(jobs, job_key)
    current = str(row.get("status", "")).strip().lower()
    if current not in MANUAL_ONLY_FROM:
        raise ValueError(f"row is {row.get('status')!r}; only {', '.join(MANUAL_ONLY_FROM)} rows can be set manual")
    prior = _prior(row)
    jobs.set(row, "status", "manual")
    jobs.set(row, "apply_notes", _join(MANUAL_ONLY_TAG, *_drop(row.get("apply_notes"), "manual:", "claimed:")))
    return {"job_key": job_key, "status": "manual", "prior": prior, "cell_writes": jobs.flush(dry_run)}


BACK_TO_READY_FROM = ("manual", "needs_human")
BACK_TO_READY_TAG = "ready:user"


def mark_back_to_ready(sh, job_key: str, dry_run: bool) -> dict:
    """The user wants an apply session to take this row (e.g. after answering its question in the Sheet): status ready,
    manual: tags and needs_human_reason cleared, note `ready:user` (the daily manual reservation then skips it).
    Never a referral company's row: those are applied to by hand after asking for the referral."""
    jobs = need_tab(sh, "Jobs")
    row = _find_row(jobs, job_key)
    current = str(row.get("status", "")).strip().lower()
    if current not in BACK_TO_READY_FROM:
        allowed = ", ".join(BACK_TO_READY_FROM)
        raise ValueError(f"row is {row.get('status')!r}; only {allowed} rows can go back to ready")
    if any(seg.startswith("referral:") for seg in _segments(row.get("apply_notes"))):
        raise ValueError("a referral company's job: ask for the referral and apply by hand")
    prior = _prior(row)
    jobs.set(row, "status", "ready")
    if "needs_human_reason" in jobs.index:
        jobs.set(row, "needs_human_reason", "")
    kept = _drop(row.get("apply_notes"), "manual:", "claimed:", BACK_TO_READY_TAG)
    jobs.set(row, "apply_notes", _join(BACK_TO_READY_TAG, *kept))
    return {"job_key": job_key, "status": "ready", "prior": prior, "cell_writes": jobs.flush(dry_run)}


def restore_row(sh, job_key: str, prior: dict, dry_run: bool) -> dict:
    """Writes back the status/notes/applied_at values captured before a dashboard action."""
    jobs = need_tab(sh, "Jobs")
    row = _find_row(jobs, job_key)
    before = _prior(row)
    for col in UNDO_COLUMNS:
        if col in prior and col in jobs.index:
            jobs.set(row, col, str(prior[col]))
    return {"job_key": job_key, "status": str(prior.get("status", "")), "prior": before,
            "cell_writes": jobs.flush(dry_run)}


def apply_result_status(job_key: str, work_dir: Path | None = None) -> str:
    """Status in work/apply/<safe_key>/result.json, or '' when absent or unreadable."""
    from scripts.rating_tools import safe_key  # resolved at call time

    base = Path(work_dir) if work_dir is not None else ROOT / "work" / "apply"
    try:
        data = json.loads((base / safe_key(job_key) / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get("status", "")).strip().lower() if isinstance(data, dict) else ""


def apply_artifacts_exist(job_key: str, work_dir: Path | None = None) -> bool:
    """True when work/apply/<safe_key>/ holds any file (packet, result...): the applier may have submitted."""
    from scripts.rating_tools import safe_key  # resolved at call time

    base = Path(work_dir) if work_dir is not None else ROOT / "work" / "apply"
    folder = base / safe_key(job_key)
    try:
        return folder.is_dir() and any(p.is_file() for p in folder.rglob("*"))
    except OSError:
        return True  # cannot tell: assume it may have been submitted


def reclaim(sh, dry_run: bool, work_dir: Path | None = None) -> list[str]:
    """Hands back `applying` rows whose claim is older than RECLAIM_HOURS. Called only by /apply-batch (never by a
    scheduled run, which could free a row the user is applying to right now). A row with no claim stamp, or with any
    work/apply/<safe_key>/ file (the applier may have submitted before the crash), goes to needs_human, never ready."""
    at = now()
    jobs = need_tab(sh, "Jobs")
    freed = []
    for r in jobs.rows:
        if str(r.get("status", "")).lower() != "applying":
            continue
        ts = _claim_time(r.get("apply_notes"))
        kept = _drop(r.get("apply_notes"), "claimed:")
        if ts is None:
            jobs.set(r, "status", "needs_human")
            jobs.set(r, "needs_human_reason", "applying row has no claim stamp; check by hand")
            jobs.set(r, "apply_notes", _join(*kept, f"reclaim-held:{iso(at)}"))
            freed.append(r["job_key"])
        elif at - ts > timedelta(hours=RECLAIM_HOURS):
            if apply_artifacts_exist(r["job_key"], work_dir):
                jobs.set(r, "status", "needs_human")
                jobs.set(r, "needs_human_reason", POSSIBLE_SUBMIT)
                jobs.set(r, "apply_notes", _join(*kept, f"reclaim-held:{iso(at)}"))
            else:
                jobs.set(r, "status", back_status(r))
                jobs.set(r, "apply_notes", _join(*kept, f"reclaimed:{iso(at)}"))
            freed.append(r["job_key"])
    jobs.flush(dry_run)
    return freed


REPRIORITIZE_STATUSES = ("rated", "ready", "manual", "needs_human")


def reprioritize(sh, dry_run: bool, targets: dict | None = None, at: datetime | None = None) -> dict:
    """Recomputes `priority` for rated rows still in play: the recency part decays daily, so a stored priority goes
    stale. Writes only the rows whose value changed. Run once a day by the rating run."""
    targets = targets or get_targets()
    at = at or now()
    jobs = need_tab(sh, "Jobs")
    if "priority" not in jobs.index:
        return {"checked": 0, "changed": 0}
    checked = changed = 0
    for r in jobs.rows:
        if str(r.get("status", "")).strip().lower() not in REPRIORITIZE_STATUSES:
            continue
        fit = num(r.get("fit_score"))
        if fit is None:
            continue
        checked += 1
        new = priority(fit, r, targets, at)
        old = num(r.get("priority"))
        if old is None or abs(old - new) > 1e-4:
            jobs.set(r, "priority", new)
            changed += 1
    jobs.flush(dry_run)
    return {"checked": checked, "changed": changed}


def reserve_manual(sh, dry_run: bool, targets: dict | None = None) -> dict:
    """Marks today's top `manual_top_n` ready rows (by priority) manual; a same-day rerun adds nothing."""
    targets = targets or get_targets()
    at = now()
    n = int(targets["manual_top_n"])
    tag = f"manual:{local_date(at, targets).isoformat()}"
    jobs = need_tab(sh, "Jobs")
    mine = [r for r in jobs.rows if tag in _segments(r.get("apply_notes"))]
    room = max(0, n - len(mine))
    ready_rows = [r for r in jobs.rows if str(r.get("status", "")).lower() == "ready"]
    low_fit = [r for r in ready_rows if not meets_fit_floor(r, targets)]
    for r in low_fit:  # a ready row below min_fit_ready (rated before the floor existed) goes back to rated
        jobs.set(r, "status", "rated")
    all_ready = [r for r in ready_rows if r not in low_fit]
    referral = [r for r in all_ready if is_manual_company(r, targets)]  # do not count toward the top-n picks
    for r in referral:
        _mark_referral(jobs, r, targets, at)
    # a row the user sent back to ready (dashboard "Back to ready") is meant for an apply session: never reserved
    ready = sorted((r for r in all_ready
                    if r not in referral and BACK_TO_READY_TAG not in _segments(r.get("apply_notes"))),
                   key=_claim_key, reverse=True)
    picked = ready[:room]
    for r in picked:
        jobs.set(r, "status", "manual")
        # keep e.g. a drafted founder note; an older day's manual tag is replaced by today's
        jobs.set(r, "apply_notes", _join(tag, *_drop(r.get("apply_notes"), "manual:")))
    jobs.flush(dry_run)
    return {"reserved": [{k: r.get(k, "") for k in ("job_key", "company", "title", "url", "priority")}
                         for r in picked], "already_today": len(mine), "demoted_low_fit": len(low_fit),
            "referral": [{k: r.get(k, "") for k in ("job_key", "company", "title", "url", "priority")}
                         for r in referral]}


# ── questions ────────────────────────────────────────────────────────────────

def add_question(sh, job_key: str, question: str, field_type: str, options: str, dry_run: bool) -> bool:
    q = need_tab(sh, "Questions")
    if any(r["job_key"] == job_key and r["question"].strip() == question.strip() for r in q.rows):
        return False
    jobs = open_tab(sh, "Jobs")
    row = next((r for r in (jobs.rows if jobs else []) if r["job_key"] == job_key), None)
    if jobs is not None and row is None:  # e.g. the folder name (safe_key) instead of the job key
        raise LookupError(f"job_key {job_key} not found in Jobs; use the packet's Job key exactly")
    company = row["company"] if row else ""
    rec = {"asked_at": iso(now()), "job_key": job_key, "company": company, "question": question,
           "field_type": field_type, "options": options, "answer": "", "copied_to_bank": "FALSE"}
    append_rows(sh, "Questions", [rec], sink.QUESTIONS_COLUMNS, dry_run)
    return True


MAX_ANSWER_CHARS = 2000


def answer_question(sh, job_key: str, question: str, answer: str, dry_run: bool) -> dict:
    """Writes the user's answer to an open Questions row (the dashboard's inline answer box). `bank_sync` then copies
    it to the answer bank and `requeue_answered` moves the job back to ready, as when the answer is typed in the Sheet.
    LookupError when no such question; ValueError when the answer is empty, too long, or already given."""
    answer = str(answer or "").strip()
    if not answer:
        raise ValueError("the answer is empty")
    if len(answer) > MAX_ANSWER_CHARS:
        raise ValueError(f"the answer is longer than {MAX_ANSWER_CHARS} characters")
    qt = need_tab(sh, "Questions")
    want = " ".join(str(question or "").split())
    row = next((r for r in qt.rows if str(r.get("job_key", "")).strip() == job_key
                and " ".join(str(r.get("question", "")).split()) == want), None)
    if row is None:
        raise LookupError(f"no question {want[:60]!r} for {job_key}")
    if str(row.get("answer", "")).strip():
        raise ValueError("this question already has an answer (change it in the Sheet)")
    qt.set(row, "answer", answer)
    qt.flush(dry_run)
    return {"job_key": job_key, "question": row["question"], "row": row["_row"]}


def bank_sync(sh, bank: Path, dry_run: bool) -> list[str]:
    q = need_tab(sh, "Questions")
    text = bank.read_text(encoding="utf-8") if bank.exists() else ""
    add, copied = [], []
    for r in q.rows:
        if not str(r.get("answer", "")).strip() or truthy(r.get("copied_to_bank")):
            continue
        if r["question"].strip() not in text:
            opts = f"\nOptions: {r['options']}" if r.get("options") else ""
            add.append(f"## {r['question'].strip()}\n\nType: {r.get('field_type', '')}{opts}\n\n"
                       f"Answer: {r['answer'].strip()}\n")
        q.set(r, "copied_to_bank", "TRUE")
        copied.append(r["question"])
    if add and not dry_run:
        bank.parent.mkdir(parents=True, exist_ok=True)
        sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
        bank.write_text(text + sep + "\n".join(add), encoding="utf-8")
    q.flush(dry_run)
    return copied


def _apply_result(job_key: str, work_dir: Path | None = None) -> dict:
    """work/apply/<safe_key>/result.json as a dict, or {} when absent or unreadable."""
    from scripts.rating_tools import safe_key  # resolved at call time

    base = Path(work_dir) if work_dir is not None else ROOT / "work" / "apply"
    try:
        data = json.loads((base / safe_key(job_key) / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def requeue_answered(sh, dry_run: bool, work_dir: Path | None = None) -> list[str]:
    """Puts needs_human rows back to ready once every question they raised has an answer. Only rows the applier
    stopped for unanswered questions qualify: its result.json says needs_human with questions_added. A row stopped
    for anything else (CAPTCHA, login wall, tool failure) has no questions_added and stays needs_human."""
    qtab = open_tab(sh, "Questions")
    if qtab is None:
        return []
    asked: dict[str, list[dict]] = {}
    for r in qtab.rows:
        asked.setdefault(str(r.get("job_key", "")).strip(), []).append(r)
    jobs = need_tab(sh, "Jobs")
    back = []
    for r in jobs.rows:
        key = str(r.get("job_key", "")).strip()
        if str(r.get("status", "")).strip().lower() != "needs_human" or not asked.get(key):
            continue
        if not all(str(x.get("answer", "")).strip() for x in asked[key]):
            continue
        res = _apply_result(key, work_dir)
        if str(res.get("status", "")).strip().lower() != "needs_human" or not res.get("questions_added"):
            continue
        _to_ready(jobs, r, "questions answered")
        back.append(key)
    jobs.flush(dry_run)
    return back


def _to_ready(jobs, row: dict, note: str) -> None:
    jobs.set(row, "status", back_status(row))  # a picked manual row goes back to manual
    if "needs_human_reason" in jobs.index:
        jobs.set(row, "needs_human_reason", "")
    jobs.set(row, "apply_notes", _join(*_segments(row.get("apply_notes")), f"requeued:{iso(now())} {note}".strip()))


def requeue(sh, job_key: str, note: str, dry_run: bool) -> dict:
    """Puts one needs_human row back to ready by hand (the user fixed whatever stopped it)."""
    jobs = need_tab(sh, "Jobs")
    row = next((r for r in jobs.rows if r["job_key"] == job_key), None)
    if row is None:
        raise LookupError(f"job_key {job_key} not found")
    if str(row.get("status", "")).strip().lower() != "needs_human":
        raise ValueError(f"row is {row.get('status')!r}; only a needs_human row can be requeued")
    back = back_status(row)
    _to_ready(jobs, row, note.strip() or "by hand")
    return {"job_key": job_key, "status": back, "cell_writes": jobs.flush(dry_run)}


# ── expire ───────────────────────────────────────────────────────────────────

CLOSED_TEXT = re.compile(
    r"no longer accepting (applications|candidates)|"
    r"(position|job|role|posting|opening) (has been|is|was) (filled|closed|removed)|"
    r"(position|job|role|posting|opening) is no longer (available|open|accepting)|"
    r"this (position|job|role|posting|opening) (has expired|is expired)", re.I)
HTTP_CAP = 200000
FULL_CAP = 20_000_000


def http_get(url: str) -> tuple[int, str, str]:
    import requests

    r = requests.get(url, timeout=20, allow_redirects=True, headers={"User-Agent": "Mozilla/5.0 jobbot-expire"})
    return r.status_code, r.url, r.text[:HTTP_CAP]


def http_get_full(url: str) -> tuple[int, str, str]:
    """Like http_get but keeps the whole body (JSON board listings can exceed 200 KB)."""
    import requests

    r = requests.get(url, timeout=30, allow_redirects=True, headers={"User-Agent": "Mozilla/5.0 jobbot-expire"})
    return r.status_code, r.url, r.text[:FULL_CAP]


def visible_text(body: str) -> str:
    """Text a reader sees: HTML with script/style/noscript/template removed; non-HTML is returned as is."""
    body = body or ""
    if "<" not in body:
        return body
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(body, "html.parser")
    for tag in soup(["script", "style", "noscript", "template", "head"]):
        tag.decompose()
    return soup.get_text(" ", strip=True)


def _ashby_job_ids(body: str) -> set[str] | None:
    """Ids on an Ashby job-board listing, or None when the body is not a complete, usable listing."""
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return None
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list) or not jobs:
        return None
    ids = {str(j.get("id", "")).lower() for j in jobs if isinstance(j, dict)}
    for j in jobs:
        if isinstance(j, dict):
            for key in ("jobUrl", "applyUrl"):
                m = re.search(r"/([0-9a-fA-F-]{36})(?:/|$|\?)", str(j.get(key) or ""))
                if m:
                    ids.add(m.group(1).lower())
    ids.discard("")
    return ids or None


def _ats_api_url(url: str, ats: str) -> str | None:
    p = urlparse(url)
    parts = [x for x in p.path.split("/") if x]
    if ats == "greenhouse":
        m = re.search(r"gh_jid=(\d+)", p.query)
        if "jobs" in parts and len(parts) >= 3:
            return f"https://boards-api.greenhouse.io/v1/boards/{parts[0]}/jobs/{parts[parts.index('jobs') + 1]}"
        if m and parts:
            return None
    if ats == "lever" and len(parts) >= 2:
        return f"https://api.lever.co/v0/postings/{parts[0]}/{parts[1]}"
    return None


_WD_URL = re.compile(r"https://([a-z0-9]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-zA-Z]{2}-[a-zA-Z]{2}/)?([^/?#]+)(/job/[^?#]+)")


def _workday_api_url(url: str) -> str | None:
    """Workday's job JSON endpoint for a posting page URL (the page itself is built by script, so it can't tell)."""
    m = _WD_URL.match(url)
    if not m:
        return None
    tenant, wd, site, path = m.groups()
    return f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{path}"


def is_expired(row: dict, fetch=http_get, fetch_full=None) -> bool:
    """True only on positive evidence. Errors, truncated or unparseable bodies mean 'unknown', i.e. not expired."""
    url = str(row.get("url", "")).strip()
    ats = str(row.get("ats", "")).strip().lower()
    if not url:
        return False
    full = fetch_full or (http_get_full if fetch is http_get else fetch)
    api = _ats_api_url(url, ats)
    try:
        wd_api = _workday_api_url(url) if ats == "workday" else None
        if wd_api:  # a closed posting answers 403 errorCode S22, an unknown one 404; 429 and others mean unknown
            status, _, body = fetch(wd_api)
            return status == 404 or (status == 403 and '"S22"' in (body or ""))
        if api:
            status, _, _ = fetch(api)
            return status in (404, 410)
        if ats == "ashby":
            parts = [x for x in urlparse(url).path.split("/") if x]
            if len(parts) >= 2:
                status, _, body = full(f"https://api.ashbyhq.com/posting-api/job-board/{parts[0]}")
                if status != 200 or len(body) >= FULL_CAP:
                    return False
                ids = _ashby_job_ids(body)
                return ids is not None and parts[1].lower() not in ids
        status, final, body = fetch(url)
    except Exception:  # network trouble is never proof of expiry
        return False
    if status in (404, 410):
        return True
    if status == 200 and CLOSED_TEXT.search(visible_text(body)):
        return True
    a, b = urlparse(url), urlparse(final or url)
    return a.netloc == b.netloc and len(b.path.strip("/")) < len(a.path.strip("/")) and a.path.startswith(b.path)


def check_alive(sh, job_key: str, dry_run: bool, fetch=http_get) -> dict:
    """Pre-dispatch check for one row (usually just claimed). On positive evidence that the posting is closed the
    row becomes `expired` (claim note dropped, `closed:<date>` added); errors and unknowns count as alive."""
    jobs = need_tab(sh, "Jobs")
    row = _find_row(jobs, job_key)
    if is_expired(row, fetch):
        jobs.set(row, "status", "expired")
        jobs.set(row, "apply_notes", _join(*_drop(row.get("apply_notes"), "claimed:"),
                                           f"closed:{local_date(now()).isoformat()}"))
        return {"job_key": job_key, "alive": False, "status": "expired", "cell_writes": jobs.flush(dry_run)}
    return {"job_key": job_key, "alive": True, "status": str(row.get("status", ""))}


def expire(sh, dry_run: bool, fetch=http_get, limit: int = 0, workers: int = 8) -> list[str]:
    jobs = need_tab(sh, "Jobs")
    rows = [r for r in jobs.rows if str(r.get("status", "")).lower() in ("rated", "ready")]
    if limit:
        rows = rows[:limit]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        flags = list(pool.map(lambda r: is_expired(r, fetch), rows))
    dead = [r for r, f in zip(rows, flags, strict=True) if f]
    for r in dead:
        jobs.set(r, "status", "expired")
    jobs.flush(dry_run)
    return [r["job_key"] for r in dead]


# ── archive ──────────────────────────────────────────────────────────────────

def archive(sh, dry_run: bool) -> int:
    at = now()
    jobs = need_tab(sh, "Jobs")
    old = []
    for r in jobs.rows:
        st = str(r.get("status", "")).lower()
        if st not in ("skip", "expired", "applied"):
            continue
        ts = (parse_ts(r.get("applied_at")) if st == "applied" else None) or parse_ts(r.get("scraped_at"))
        days = ARCHIVE_DAYS if st == "applied" else SKIP_ARCHIVE_DAYS
        if ts is not None and (at - ts).days > days:
            old.append(r)
    if not old or dry_run:
        return len(old)
    jobs._touched = {r["_row"] for r in old}
    jobs._verify_rows()  # a claim or finish may have moved rows since the read: copy and delete nothing if so
    append_rows(sh, "Archive", old, sink.JOBS_COLUMNS, False)  # copy first, delete only after
    nums = sorted((r["_row"] for r in old), reverse=True)
    start = end = nums[0]
    spans = []
    for n in nums[1:]:
        if n == start - 1:
            start = n
        else:
            spans.append((start, end))
            start = end = n
    spans.append((start, end))
    _delete_spans(jobs.ws, spans)
    return len(old)


def _delete_spans(ws, spans: list[tuple[int, int]]) -> None:
    """Deletes row spans (1-based, inclusive, sorted bottom-up so earlier row numbers stay valid). A real gspread
    worksheet gets one batchUpdate per DELETE_BATCH spans (the requests apply in order); fakes use delete_rows."""
    book = getattr(ws, "spreadsheet", None)
    sheet_id = getattr(ws, "id", None)
    if book is None or sheet_id is None or not hasattr(book, "batch_update"):
        for s, e in spans:
            ws.delete_rows(s, e)
        return
    reqs = [{"deleteDimension": {"range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": s - 1,
                                           "endIndex": e}}} for s, e in spans]
    for i in range(0, len(reqs), DELETE_BATCH):
        book.batch_update({"requests": reqs[i : i + DELETE_BATCH]})


# ── outreach ─────────────────────────────────────────────────────────────────

def outreach_export(sh, out: Path, dry_run: bool, targets: dict | None = None) -> list[dict]:
    """Jobs that need contacts. The file is local scratch, so a dry run writes it too (like export_new)."""
    targets = targets or get_targets()
    jobs = need_tab(sh, "Jobs")
    tab = open_tab(sh, "Outreach")
    have = {r["job_key"] for r in (tab.rows if tab else [])}
    per_company: dict[str, int] = {}
    for r in tab.rows if tab else []:
        co = str(r.get("company", "")).strip().lower()
        per_company[co] = per_company.get(co, 0) + 1
    todo = [
        {**{k: r.get(k, "") for k in ("job_key", "company", "title", "url", "priority", "is_priority", "yc_batch")},
         "outreach_count": per_company.get(str(r.get("company", "")).strip().lower(), 0)}
        for r in sorted(jobs.rows, key=_prio, reverse=True)
        if str(r.get("status", "")).lower() in ("ready", "manual", "applying", "applied")
        and _prio(r) >= targets["outreach_min_priority"] and r["job_key"] not in have
    ]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in todo), encoding="utf-8")
    return todo


def outreach_import(sh, path: Path, dry_run: bool) -> dict:
    tab = need_tab(sh, "Outreach")
    seen = {(r["job_key"], r["profile_url"] or r["name"]) for r in tab.rows}
    add, rejected = [], []
    for ln, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            rejected.append((ln, "invalid JSON"))
            continue
        if not isinstance(rec, dict) or not rec.get("job_key") or not (rec.get("name") or rec.get("profile_url")):
            rejected.append((ln, "needs job_key and name or profile_url"))
            continue
        if rec.get("channel", "linkedin") not in ("linkedin", "email"):
            rejected.append((ln, "bad channel"))
            continue
        key = (rec["job_key"], rec.get("profile_url") or rec.get("name"))
        if key in seen:
            continue
        seen.add(key)
        rec = {**rec, "status": rec.get("status") or "drafted", "channel": rec.get("channel", "linkedin")}
        sent = parse_ts(rec.get("sent_on"))
        if sent and not rec.get("follow_up_on"):
            rec["follow_up_on"] = follow_up_date(local_date(sent)).isoformat()
        add.append(rec)
    n = append_rows(sh, "Outreach", add, sink.OUTREACH_COLUMNS, dry_run)
    return {"added": n, "rejected": rejected}


def followups(sh, today: date | None = None) -> list[dict]:
    today = today or local_date(now())
    tab = need_tab(sh, "Outreach")
    out = []
    for r in tab.rows:
        due = parse_ts(r.get("follow_up_on"))
        if str(r.get("status", "")).lower() == "sent" and due and local_date(due) <= today:
            out.append({k: r.get(k, "") for k in
                        ("job_key", "company", "name", "channel", "email", "sent_on", "follow_up_on",
                         "draft_followup")})
    return out


OUTREACH_STATUSES = ("drafted", "sent", "replied", "no_reply", "closed", "followup_drafted")
FOLLOW_UP_DAYS = 7


def follow_up_date(sent: date) -> date:
    """Seven days after `sent`; a weekend date moves to the next Monday."""
    d = sent + timedelta(days=FOLLOW_UP_DAYS)
    return d + timedelta(days=(7 - d.weekday()) % 7) if d.weekday() >= 5 else d


def outreach_mark(sh, job_key: str, name: str, gmail_draft_id: str | None = None, status: str | None = None,
                  sent_on: str | None = None, dry_run: bool = False, today: date | None = None,
                  followup_draft_id: str | None = None) -> dict:
    """Updates one Outreach row (found by job_key + name). `sent` sets sent_on and follow_up_on."""
    if status is not None and status not in OUTREACH_STATUSES:
        raise ValueError(f"status must be one of {', '.join(OUTREACH_STATUSES)}")
    tab = need_tab(sh, "Outreach")
    row = next((r for r in tab.rows if r.get("job_key") == job_key
                and str(r.get("name", "")).strip().lower() == name.strip().lower()), None)
    if row is None:
        raise LookupError(f"no Outreach row for {job_key} / {name}")
    changes: dict[str, str] = {}
    if gmail_draft_id is not None:
        changes["gmail_draft_id"] = gmail_draft_id
    if followup_draft_id is not None:
        changes["followup_draft_id"] = followup_draft_id
    sent_dt = None
    if sent_on:
        ts = parse_ts(sent_on)
        if ts is None:
            raise ValueError(f"bad --sent-on date {sent_on!r}")
        sent_dt = local_date(ts)
    if status == "sent" and sent_dt is None:
        sent_dt = today or local_date(now())
    if sent_dt is not None:
        changes["sent_on"] = sent_dt.isoformat()
    if status:
        changes["status"] = status
    if status == "sent":
        changes["follow_up_on"] = follow_up_date(sent_dt).isoformat()
    elif status in ("replied", "closed"):
        changes["follow_up_on"] = ""
    missing = [c for c in changes if c not in tab.index]
    if missing:
        raise RuntimeError(f"Outreach tab lacks column(s) {', '.join(missing)}; run the scraper once (ensure_tabs)")
    for col, val in changes.items():
        tab.set(row, col, val)
    return {"job_key": job_key, "name": row.get("name", ""), "changes": changes, "cell_writes": tab.flush(dry_run)}
