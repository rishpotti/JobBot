"""Job identity: canonical URLs, ATS-native keys, job_key, and cross-source merging."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .filters import LOCATION_SPLIT_RE
from .salary import has_salary

TRACKING_PARAMS = frozenset({
    "s", "src", "gh_src", "ref", "refid", "trackingid", "trk", "lever-source", "source",
})
ATS_KEY_PREFIXES = ("greenhouse", "lever", "ashby", "smartrecruiters", "workday", "workable", "yc")
SOURCE_RANK = {"greenhouse": 0, "lever": 0, "ashby": 0, "indeed": 1, "linkedin": 2, "google": 3}

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


def _is_tracking(name: str) -> bool:
    n = name.lower()
    return n.startswith("utm_") or n in TRACKING_PARAMS


def canonical_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    p = urlsplit(url)
    query = sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not _is_tracking(k))
    path = p.path.rstrip("/")
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), path, urlencode(query), "")).rstrip("/")


def _host_path_query(url: str):
    p = urlsplit((url or "").strip())
    host = p.netloc.lower().split("@")[-1].split(":")[0]
    return host, p.path, {k.lower(): v for k, v in parse_qsl(p.query)}


def detect_ats(url: str) -> str:
    host, _, q = _host_path_query(url)
    if not host:
        return ""
    if "greenhouse.io" in host or "gh_jid" in q:
        return "greenhouse"
    for needle, name in (
        ("lever.co", "lever"), ("ashbyhq.com", "ashby"),
        ("myworkdayjobs.com", "workday"), ("myworkdaysite.com", "workday"),
        ("smartrecruiters.com", "smartrecruiters"), ("icims.com", "icims"),
        ("taleo.net", "taleo"), ("jobvite.com", "jobvite"), ("successfactors", "successfactors"),
        ("workable.com", "workable"), ("breezy.hr", "breezy"), ("bamboohr.com", "bamboohr"),
    ):
        if needle in host:
            return name
    return ""


def _workday_key(host: str, path: str) -> str:
    """
    workday:<tenant>:<REQ>. Tenant is the host's first label (<tenant>.wd5.myworkdayjobs.com) or,
    on myworkdaysite.com, the path segment after /recruiting/. The REQ is the part of the last
    path segment after its first "_" (ids like R_345697 contain one; titles are hyphenated).
    A trailing "-<1-2 digits>" is the duplicate-posting marker and is dropped only after a
    digit run of 4+ (so "R-15991" and "REQ-2026-17966" survive).
    """
    if "/job/" not in path:
        return ""
    if host.endswith("myworkdaysite.com"):
        m = re.search(r"/recruiting/([^/]+)/", path)
        tenant = m.group(1).lower() if m else ""
    else:
        tenant = host.split(".")[0]
    last = path.rstrip("/").rsplit("/", 1)[-1]
    if not tenant or "_" not in last:
        return ""
    req = last.split("_", 1)[1]
    m = re.match(r"^(.*\d{4})-\d{1,2}$", req)
    if m:
        req = m.group(1)
    return f"workday:{tenant}:{req.upper()}" if req else ""


def ats_key_from_url(url: str) -> str:
    host, path, q = _host_path_query(url)
    if not host:
        return ""
    if q.get("gh_jid", "").isdigit():
        return f"greenhouse:{q['gh_jid']}"
    if host.endswith("greenhouse.io"):
        m = re.search(r"/jobs/(\d+)", path)
        if m:
            return f"greenhouse:{m.group(1)}"
        tok = q.get("token", "")
        if tok.isdigit():
            return f"greenhouse:{tok}"
        return ""
    if host == "jobs.lever.co" or host.endswith(".lever.co"):
        m = re.match(rf"/[^/]+/({_UUID})(?:/|$)", path)
        return f"lever:{m.group(1).lower()}" if m else ""
    if host.endswith("ashbyhq.com"):
        m = re.match(rf"/[^/]+/({_UUID})(?:/|$)", path)
        return f"ashby:{m.group(1).lower()}" if m else ""
    if host.endswith("smartrecruiters.com"):
        m = re.match(r"/[^/]+/(\d+)(?:-|/|$)", path)
        return f"smartrecruiters:{m.group(1)}" if m else ""
    if host.endswith(("myworkdayjobs.com", "myworkdaysite.com")):
        return _workday_key(host, path)
    if host == "apply.workable.com":
        m = re.match(r"/([^/]+)/j/([0-9A-Za-z]+)(?:/|$)", path)
        return f"workable:{m.group(1).lower()}:{m.group(2).upper()}" if m else ""
    if host.endswith("linkedin.com"):
        m = re.search(r"/jobs/view/(?:[^/?#]*-)?(\d+)(?:/|$)", path)
        return f"linkedin:{m.group(1)}" if m else ""
    if "indeed." in host and q.get("jk"):
        return f"indeed:{q['jk']}"
    return ""


def job_key(job: dict) -> str:
    native = (job.get("native_key") or "").strip()
    if native.split(":", 1)[0] in ATS_KEY_PREFIXES:
        return native
    return (
        ats_key_from_url(job.get("url_direct") or "")
        or ats_key_from_url(job.get("url") or "")
        or native
        or ("url:" + canonical_url(job.get("url") or ""))
    )


def _strip_accents(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def first_city(location: str) -> str:
    segments = [s for s in LOCATION_SPLIT_RE.split(location or "") if s.strip()]
    if not segments:
        return ""
    city = _strip_accents(segments[0].split(",")[0]).lower()
    return re.sub(r"\s+", " ", city).strip()


def merge_key(job: dict, matcher) -> tuple:
    title = re.sub(r"\s+", " ", (job.get("title") or "").lower()).strip()
    return (matcher.canonical(job.get("company") or ""), title, first_city(job.get("location") or ""))


_DASHES = str.maketrans({"\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2015": "-",
                         "\u2212": "-", "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'})
_STATES = (
    "alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|georgia|hawaii|idaho|illinois|"
    "indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|missouri|"
    "montana|nebraska|nevada|new hampshire|new jersey|new mexico|new york|north carolina|north dakota|ohio|oklahoma|"
    "oregon|pennsylvania|rhode island|south carolina|south dakota|tennessee|texas|utah|vermont|virginia|washington|"
    "west virginia|wisconsin|wyoming|district of columbia|ontario|quebec|british columbia|alberta"
)
_COUNTRIES = (
    "us|usa|u\\.s\\.|u\\.s\\.a\\.|united states|united states of america|canada|uk|u\\.k\\.|united kingdom|england|"
    "ireland|germany|france|netherlands|spain|italy|poland|portugal|sweden|norway|denmark|finland|switzerland|"
    "austria|belgium|india|singapore|australia|mexico|brazil|israel|japan|emea|apac|latam|north america|europe"
)
_WORK_MODE = r"remote|hybrid|on-?site|in-?office|work from home|wfh|anywhere|nationwide|virtual|flexible"
_REQ_ID = r"(?:req(?:uisition)?|job|r|jr|id|ref)[\s#:.-]*[a-z]{0,3}-?\d[\w-]*|#\s*\d[\w-]*|\d{5,}"
# a trailing title segment that is only a place, a work mode or a requisition id (matched on the lowercased text)
_NOISE_RE = re.compile(
    rf"^(?:(?:{_WORK_MODE})[\s,/-]*)?(?:(?:{_COUNTRIES}|{_STATES})[\s,/-]*)*$|^(?:{_REQ_ID})$|^(?:{_WORK_MODE})[\s,/-]+"
    rf"(?:{_COUNTRIES}|{_STATES})$"
)
# "Austin, TX" / "Austin, Texas, USA": a city then a state code (two capitals in the original) or a known state/country
_CITY_STATE_RE = re.compile(
    rf"^[A-Za-z][A-Za-z.' ]+(?:,\s*(?:[A-Z]{{2}}|(?i:{_STATES}|{_COUNTRIES}))){{1,2}}$"
)
_PAREN_TAIL = re.compile(r"\s*[(\[]([^()\[\]]*)[)\]]\s*$")


def _is_place_or_req(segment: str) -> bool:
    seg = re.sub(r"\s+", " ", segment).strip(" ,;-")
    if not seg:
        return False
    low = seg.lower()
    return bool(_NOISE_RE.match(low) or _CITY_STATE_RE.match(seg))


def normalize_title(title: str) -> str:
    """
    Conservative job-title key: case, accents, whitespace, dash/quote variants and trailing location, work-mode or
    requisition-id suffixes ("- Austin, TX", "(Remote)", "(US)", "- R12345") are dropped. Levels ("II", "Senior"),
    teams and every other word stay, so "Data Engineer" and "Data Engineer II" never share a key.
    """
    t = unicodedata.normalize("NFKC", title or "").translate(_DASHES)
    t = _strip_accents(t)
    t = re.sub(r"\s+", " ", t).strip()
    for _ in range(4):  # a title can carry several suffixes: "SWE (Remote) - Austin, TX"
        m = _PAREN_TAIL.search(t)
        if m and _is_place_or_req(m.group(1)) and t[: m.start()].strip():
            t = t[: m.start()].strip()
            continue
        m = re.match(r"^(.*\S)\s+[-|:]\s+([^|:]+)$", t) or re.match(r"^(.*\S)\s*\|\s*([^|]+)$", t)
        if m and _is_place_or_req(m.group(2)):
            t = m.group(1).strip()
            continue
        m = re.match(r"^(.*\S),\s*([^,]+)$", t)  # "Software Engineer, Remote"
        if m and re.fullmatch(rf"(?i:{_WORK_MODE}|{_COUNTRIES})", m.group(2).strip()):
            t = m.group(1).strip()
            continue
        break
    t = re.sub(r"\s+-\s+", " - ", t)
    return re.sub(r"\s+", " ", t).strip(" -,;").lower()


def title_key(job: dict, matcher) -> tuple:
    """(canonical company, normalized title): the identity of a role regardless of location or source."""
    return (matcher.canonical(job.get("company") or ""), normalize_title(job.get("title") or ""))


MAX_LOCATIONS = 6


def _loc_id(seg: str) -> str:
    return re.sub(r"\s+", " ", _strip_accents(seg).lower()).strip(" .")


def merge_locations(*locations: str, cap: int = MAX_LOCATIONS) -> str:
    """Joins location strings with "; ", dropping repeats (case/accent-insensitive) and capping the count."""
    out: list[str] = []
    seen: set[str] = set()
    for loc in locations:
        for seg in LOCATION_SPLIT_RE.split(str(loc or "")):
            seg = seg.strip()
            ident = _loc_id(seg)
            if seg and ident not in seen:
                seen.add(ident)
                out.append(seg)
    return "; ".join(out[:cap])


def _empty(v) -> bool:
    return v is None or v == "" or v == [] or v == ()


_FILL_FIELDS = (
    "description", "posted_at", "url_direct", "ats", "company_num_employees",
    "company_revenue", "job_type",
)
_SALARY_FIELDS = ("salary_min", "salary_max", "salary_currency", "salary_interval", "salary_source")


def _merge_group(rows: list[dict]) -> dict:
    best = min(range(len(rows)), key=lambda i: (SOURCE_RANK.get(rows[i].get("source"), 4), i))
    keep = rows[best]
    others = [r for i, r in enumerate(rows) if i != best]
    for field in _FILL_FIELDS:
        if _empty(keep.get(field)):
            for o in others:
                if not _empty(o.get(field)):
                    keep[field] = o[field]
                    break
    keep["location"] = merge_locations(keep.get("location"), *(o.get("location") for o in others))
    if not has_salary(keep):
        for o in others:
            if has_salary(o):
                for f in _SALARY_FIELDS:
                    keep[f] = o.get(f)
                break
    return keep


def _group(rows: list[dict], keyfn) -> list[dict]:
    groups: dict = {}
    order = []
    for r in rows:
        k = keyfn(r)
        if k is None:                      # unmergeable: keep alone
            order.append([r])
            continue
        if k not in groups:
            groups[k] = []
            order.append(groups[k])
        groups[k].append(r)
    return [g[0] if len(g) == 1 else _merge_group(g) for g in order]


def native_ats(key: str) -> str:
    """The ATS family of a job_key that carries an ATS-native id (greenhouse:123), else ''."""
    prefix = (key or "").split(":", 1)[0]
    return prefix if prefix in ATS_KEY_PREFIXES and ":" in (key or "") else ""


def same_req_possible(key_a: str, key_b: str) -> bool:
    """
    Two postings with the same (company, title, city) may be one job posted twice, unless both carry
    ATS-native ids from the same ATS: then distinct ids are distinct requisitions and both must stay.
    """
    fa, fb = native_ats(key_a), native_ats(key_b)
    return not fa or not fb or fa != fb


def condense(jobs: list[dict], matcher) -> list[dict]:
    """Same job_key merges first; then the same company + normalized title merges whatever the location or source
    (their locations are listed together on the kept row)."""
    for j in jobs:
        j["job_key"] = job_key(j)
    rows = _group(jobs, lambda j: j["job_key"])

    def keyfn(r):
        key = title_key(r, matcher)
        return key if key[0] and key[1] else None
    return _group(rows, keyfn)
