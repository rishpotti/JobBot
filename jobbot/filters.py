"""
Title, seniority, location, employment-type and experience filters.

The term lists and regexes below are moved unchanged from the old job_bot.py
(keep them as they are: see the dev spec). filter_jobs() now keeps unlisted
companies as match_type="unlisted" instead of dropping them.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter

from . import config
from .companies import CompanyMatcher, get_matcher
from .runlog import RunLog
from .text import word_regex as _word_regex

# ── Title filtering ──────────────────────────────────────────────────────────
# All matching is whole-word, so "intern" does not hit "Internal" and "iv"
# does not hit "Generative". Applied to every source.

# A title must contain one of these to be kept (AI/ML/data/quant, plus
# general software engineering). Prefix match (leading word boundary only)
# so "data engineer" also catches "Data Engineering".
DOMAIN_PREFIX_KEYWORDS = [
    "data science", "data scientist",
    "machine learning", "ml engineer", "mlops", "ml ops",
    "applied scientist", "applied machine learning", "applied ml",
    "artificial intelligence", "ai engineer", "ai infrastructure",
    "research scientist", "research engineer", "algorithm engineer",
    "quantitative",
    "decision science", "risk model", "financial engineer",
    "generative ai", "large language model",
    "natural language processing", "computer vision", "deep learning",
    "data engineer", "model engineer",
    "biomedical", "computational biology", "imaging ai",
    "perception", "robot learning", "robotics",
    # General software engineering
    "software engineer", "software development engineer", "software developer",
    "backend engineer", "back-end engineer", "full stack", "full-stack",
    "frontend engineer", "front-end engineer",
]
# Short tokens that must match as whole words ("ai" must not hit "aircraft").
DOMAIN_WORD_KEYWORDS = [
    "ai", "ml", "mle", "genai", "gen ai", "agentic", "llm", "llms", "nlp",
    "quant", "sde", "swe",
]

# Titles that disqualify a role from any source: PhD/academic, non-full-time
# (internships, student programs, contract/part-time), and non-entry-level seniority.
EXCLUDE_TITLE_TERMS = [
    "phd", "ph.d", "doctorate", "doctoral",
    "postdoc", "postdoctoral", "post doc", "professor", "faculty", "tenure",
    "intern", "interns", "internship", "co-op", "coop", "summer", "student",
    "apprentice", "apprenticeship", "fellowship", "resident", "residency",
    "part-time", "part time", "contract", "contractor", "temporary", "temp", "seasonal",
    "nurse",
    "senior", "sr", "staff", "principal", "lead", "leader", "leadership",
    "manager", "management", "director", "head of", "chief",
    "president", "vp", "distinguished",
    "iii", "iv",                 # level II is allowed (often new-grad for MS hires)
    "expert", "fellow", "architect",
    # Not the candidate's field (law, design, hardware, security research, bio/chem, labeling, management shorthand)
    "counsel", "attorney", "legal", "paralegal", "designer", "design engineer",
    "hardware", "chip", "asic", "fpga", "silicon", "semiconductor", "wireless", "rf", "firmware", "embedded",
    "analog", "security researcher", "cybersecurity", "offensive security", "infrastructure security",
    "security engineer", "forensics", "privacy", "chemist", "chemistry", "biologist",
    "data trainer", "trainer", "annotator", "reviewer", "founder", "former founder",
    "mgr", "amts", "smts", "lmts", "pmts", "senio",   # "senio" is a common typo of "senior"
    "networking", "network engineer", "ios", "android", "mobile engineer",
    "sales", "solutions architect", "recruiter", "technical writer",
    "incubation", "home energy",
]

DOMAIN_PREFIX_RE = _word_regex(DOMAIN_PREFIX_KEYWORDS, suffix_boundary=False)
DOMAIN_WORD_RE   = _word_regex(DOMAIN_WORD_KEYWORDS)
# The title must also name an engineering/science role: "engineer" also catches "engineering", etc.
ROLE_NOUN_PREFIX_KEYWORDS = ["engineer", "developer", "scientist", "forward deployed"]
ROLE_NOUN_WORD_KEYWORDS = ["sde", "swe", "mle", "programmer"]
ROLE_NOUN_PREFIX_RE = _word_regex(ROLE_NOUN_PREFIX_KEYWORDS, suffix_boundary=False)
ROLE_NOUN_WORD_RE   = _word_regex(ROLE_NOUN_WORD_KEYWORDS)
EXCLUDE_RE       = _word_regex(EXCLUDE_TITLE_TERMS)
# Standalone level numbers 3–9 ("ML Engineer 4", "AI Engineer 5", "Level 5").
# Ignores "3D", "5G", years like "2027", and levels 1–2 (entry levels).
LEVEL_RE = re.compile(r"(?<![\w.$#/-])[3-9](?![\w.%+/-])")

# ── Entry-level experience filtering ──────────────────────────────────────────
MAX_YEARS_EXPERIENCE   = 2     # Reject roles requiring more than this many years
KEEP_IF_NO_REQUIREMENT = True  # Keep roles that state no experience requirement

YEARS_PATTERNS = [re.compile(p) for p in (
    r'(\d+)\+?\s*-\s*\d+\s*years?',          # "3-5 years" → 3
    r'(\d+)\+\s*years?',                      # "5+ years"  → 5
    r'minimum\s+of\s+(\d+)\s*years?',         # "minimum of 4 years"
    r'at\s+least\s+(\d+)\s*years?',           # "at least 2 years"
    r'(\d+)\s*years?\s+of\s+(?:relevant\s+)?(?:professional\s+)?experience',
    r'(\d+)\s*\+?\s*yrs?',                    # "5+ yrs"
)]
# "must be at least 18 years of age" is not an experience requirement
AGE_RE = re.compile(r'\d+\s*years?\s*(?:of\s+age|old)')

# ── US location filtering ─────────────────────────────────────────────────────
# ATS postings are global. A location string may list several places
# ("Zürich, CH | San Francisco, CA"), so each segment is classified and the
# job is kept if ANY segment is US or unrecognized:
#   1. names a non-US country               → non-US
#   2. has a US indicator (state, "USA"…)   → US
#   3. names a known non-US city            → non-US
#   4. otherwise (e.g. "Remote", "Seattle") → keep
# Country names that are also common US place names (Georgia, Jersey,
# Lebanon, Panama, Peru, Jordan, Malta) are deliberately left out.
NON_US_COUNTRIES = [
    "afghanistan", "albania", "algeria", "andorra", "angola", "argentina", "armenia",
    "australia", "austria", "azerbaijan", "bahamas", "bahrain", "bangladesh", "barbados",
    "belarus", "belgium", "belize", "benin", "bhutan", "bolivia", "bosnia", "botswana",
    "brazil", "brunei", "bulgaria", "burkina faso", "burundi", "cambodia", "cameroon",
    "canada", "cape verde", "central african republic", "chile", "china", "colombia",
    "comoros", "congo", "costa rica", "croatia", "cuba", "cyprus", "czech", "czechia",
    "denmark", "djibouti", "dominican republic", "ecuador", "egypt", "el salvador",
    "eritrea", "estonia", "eswatini", "ethiopia", "fiji", "finland", "france", "gabon",
    "gambia", "germany", "ghana", "greece", "guatemala", "guinea", "guyana", "haiti",
    "honduras", "hong kong", "hungary", "iceland", "india", "indonesia", "iran", "iraq",
    "ireland", "israel", "italy", "ivory coast", "jamaica", "japan", "kazakhstan", "kenya",
    "kosovo", "kuwait", "kyrgyzstan", "laos", "latvia", "lesotho", "liberia", "libya",
    "liechtenstein", "lithuania", "luxembourg", "macau", "madagascar", "malawi", "malaysia",
    "maldives", "mali", "mauritania", "mauritius", "mexico", "moldova", "monaco", "mongolia",
    "montenegro", "morocco", "mozambique", "myanmar", "namibia", "nepal", "netherlands",
    "new zealand", "nicaragua", "niger", "nigeria", "north korea", "north macedonia",
    "norway", "oman", "pakistan", "palestine", "papua new guinea", "paraguay",
    "philippines", "poland", "portugal", "qatar", "romania", "russia", "rwanda",
    "saudi arabia", "senegal", "serbia", "seychelles", "sierra leone", "singapore",
    "slovakia", "slovenia", "somalia", "south africa", "south korea", "korea",
    "south sudan", "spain", "sri lanka", "sudan", "suriname", "sweden", "switzerland",
    "syria", "taiwan", "tajikistan", "tanzania", "thailand", "togo", "trinidad", "tunisia",
    "turkey", "turkiye", "turkmenistan", "uganda", "ukraine", "united arab emirates", "uae",
    "united kingdom", "uk", "england", "scotland", "wales", "uruguay", "uzbekistan",
    "venezuela", "vietnam", "yemen", "zambia", "zimbabwe",
]
NON_US_CITIES = [
    "toronto", "vancouver", "montreal", "ottawa",
    "bangalore", "bengaluru", "hyderabad", "mumbai", "delhi", "pune", "sydney",
    "melbourne", "tokyo", "beijing", "shanghai", "sao paulo", "mexico city", "tel aviv",
    "taipei", "hsinchu", "seoul",
    "kuwait city", "dubai", "abu dhabi", "riyadh", "cairo", "lagos", "nairobi",
]
# Europe is a target region alongside the US. Checked before NON_US_COUNTRIES,
# so a European country is kept even though it's also in that list. Russia,
# Belarus and Turkey are left out on purpose.
EUROPE_COUNTRIES = [
    "europe", "european union", "eea", "emea",
    "albania", "andorra", "austria", "belgium", "bosnia", "bulgaria", "croatia", "cyprus",
    "czech", "czechia", "denmark", "estonia", "finland", "france", "germany", "greece",
    "hungary", "iceland", "ireland", "italy", "kosovo", "latvia", "liechtenstein",
    "lithuania", "luxembourg", "malta", "moldova", "monaco", "montenegro", "netherlands",
    "north macedonia", "norway", "poland", "portugal", "romania", "serbia", "slovakia",
    "slovenia", "spain", "sweden", "switzerland", "ukraine",
    "united kingdom", "uk", "great britain", "england", "scotland", "wales", "northern ireland",
]
# Checked after US indicators, so "Dublin, OH" or "Paris, TX" stay US.
EUROPE_CITIES = [
    "london", "manchester", "edinburgh", "glasgow", "bristol", "belfast", "dublin", "cork",
    "galway", "berlin", "munich", "hamburg", "frankfurt", "cologne", "stuttgart", "paris",
    "lyon", "toulouse", "amsterdam", "rotterdam", "eindhoven", "the hague", "brussels",
    "antwerp", "stockholm", "gothenburg", "malmo", "copenhagen", "aarhus", "oslo",
    "helsinki", "zurich", "geneva", "lausanne", "basel", "vienna", "madrid", "barcelona",
    "valencia", "lisbon", "lisboa", "porto", "milan", "rome", "turin", "warsaw", "krakow",
    "wroclaw", "gdansk", "prague", "brno", "budapest", "bucharest", "cluj", "sofia",
    "athens", "belgrade", "zagreb", "tallinn", "riga", "vilnius", "kyiv", "lviv",
]
US_NAMES = [
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut",
    "delaware", "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa",
    "kansas", "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan",
    "minnesota", "mississippi", "missouri", "montana", "nebraska", "nevada",
    "new hampshire", "new jersey", "new mexico", "new york", "north carolina",
    "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island",
    "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "west virginia", "wisconsin", "wyoming", "district of columbia",
    "united states", "usa", "u.s.a", "u.s.",
]
# Case-sensitive: ", CA" / " NY" / "Remote, US" (but not "ca" inside words).
US_STATE_ABBR_RE = re.compile(
    r"(?:,|\s)\s*(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|"
    r"MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC|US)"
    r"(?![A-Za-z])"
)
# Common US place aliases and big cities that carry no state ("NYC", "Bay Area", "Seattle").
US_PLACE_ALIASES = [
    "nyc", "new york city", "san francisco", "bay area", "silicon valley", "los angeles", "seattle", "boston",
    "austin", "chicago", "denver", "atlanta", "san jose", "san diego", "mountain view", "palo alto", "menlo park",
    "sunnyvale", "cupertino", "redmond", "bellevue", "pittsburgh", "brooklyn", "santa clara", "south san francisco",
    "redwood city", "boulder", "raleigh", "dallas", "houston", "miami", "philadelphia", "minneapolis",
]
# Case-sensitive short forms: "SF", "LA", "DC", "NYC" (but not the Spanish "la").
US_SHORT_ALIAS_RE = re.compile(r"(?<![A-Za-z])(?:SF|LA|DC|NYC|SV)(?![A-Za-z])")
US_PLACE_RE = _word_regex(US_PLACE_ALIASES)
REMOTE_ONLY_RE = re.compile(
    r"^(?:fully |100% |us |u\.s\. )?(?:remote|anywhere)(?:\s*[-,(]?\s*(?:us|usa|u\.s\.|united states)\)?)?$", re.I)
NON_US_COUNTRY_RE = _word_regex(NON_US_COUNTRIES)
NON_US_CITY_RE    = _word_regex(NON_US_CITIES)
EUROPE_COUNTRY_RE = _word_regex(EUROPE_COUNTRIES)
EUROPE_CITY_RE    = _word_regex(EUROPE_CITIES)
US_NAME_RE        = _word_regex(US_NAMES)
LOCATION_SPLIT_RE = re.compile(r"\s*(?:\||;|•|/| or )\s*")

# Unlisted employers of these kinds are dropped: they are large but mostly
# post academic, clinical and government roles.
INSTITUTION_RE = _word_regex([
    "university", "college", "school", "hospital", "hospitals", "health system",
    "medical center", "medical college", "medicine", "health science center",
    "cancer center", "department of", "county", "city of", "state of", "government",
    "national institutes", "federal", "administration", "veterans affairs", "centers for",
])

NON_FULL_TIME_TYPES = ("intern", "parttime", "contract", "temporary", "temp",
                       "seasonal", "volunteer", "perdiem")

_MONEY_UNITS = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}


def _title_in_domain(title: str) -> bool:
    return bool(DOMAIN_PREFIX_RE.search(title) or DOMAIN_WORD_RE.search(title))


def _title_has_role_noun(title: str) -> bool:
    return bool(ROLE_NOUN_PREFIX_RE.search(title) or ROLE_NOUN_WORD_RE.search(title))


def _title_excluded(title: str) -> bool:
    return bool(EXCLUDE_RE.search(title) or LEVEL_RE.search(title))


def title_reject_reason(title: str) -> str | None:
    """Why a title fails the domain / role-noun / exclusion rules (None = passes). Used by the scraper and by the
    rating prep step, which re-applies it to rows already in the Sheet."""
    if not _title_in_domain(title):
        return "off_domain_title"
    if not _title_has_role_noun(title):
        return "no_role_noun"
    if _title_excluded(title):
        return "excluded_title"
    return None


def _strip_accents(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def _segment_region(segment: str) -> str:
    """
    "us", "europe", "unknown" (kept, e.g. "Remote" or a bare US city) or
    "other" (dropped). Order:
      1. names a European country/region      → europe
      2. names another non-US country         → other
      3. has a US indicator (state, "USA"…)   → us
      4. names a European city                → europe
      5. names another known non-US city      → other
      6. otherwise                            → unknown
    """
    seg = _strip_accents(segment)
    if EUROPE_COUNTRY_RE.search(seg):
        return "europe"
    if NON_US_COUNTRY_RE.search(re.sub(r"(?i)new mexico", "", seg)):
        return "other"
    if US_STATE_ABBR_RE.search(seg) or US_NAME_RE.search(seg):
        return "us"
    if EUROPE_CITY_RE.search(seg):
        return "europe"
    if NON_US_CITY_RE.search(seg):
        return "other"
    if US_PLACE_RE.search(seg) or US_SHORT_ALIAS_RE.search(seg):
        return "us"
    return "unknown"


def _location_segments(location: str) -> list[str]:
    return [seg for seg in LOCATION_SPLIT_RE.split(location or "") if seg.strip()]


def _is_target_location(location: str) -> bool:
    """True if any listed location is in the US, unrecognized, or (when config.TARGET_REGIONS has it) Europe."""
    segments = _location_segments(location)
    if not segments:
        return True
    europe_ok = "europe" in config.TARGET_REGIONS
    return any(r != "other" and (europe_ok or r != "europe")
               for r in (_segment_region(seg) for seg in segments))


def location_region(location: str) -> str:
    """For the Sheet's region column: "us", "europe", "us, europe", or "" if unknown."""
    found = {_segment_region(seg) for seg in _location_segments(location)}
    return ", ".join(r for r in ("us", "europe") if r in found)


def location_unidentified(location: str) -> bool:
    """True when a non-empty location is not identifiably US: no US segment and not just "Remote"-style text.
    Empty, "Remote", "Remote - US", "Anywhere in the US" and US places are False; "Worldwide", "2 Locations" and
    foreign cities or country codes are True."""
    segments = _location_segments(location)
    if not segments or location_region(location):
        return False
    return not all(REMOTE_ONLY_RE.match(seg.strip()) or re.match(r"(?i)^anywhere in the (us|usa|united states)$",
                                                                 seg.strip()) for seg in segments)


def _parse_min_years_required(text: str) -> int | None:
    """
    Returns the smallest stated years-of-experience requirement in the text
    (the most lenient reading, e.g. "3-5 years" → 3), or None if none stated.
    """
    if not text:
        return None
    t = AGE_RE.sub("", text.lower())
    found = [
        int(m.group(1))
        for pat in YEARS_PATTERNS
        for m in pat.finditer(t)
        if 0 <= int(m.group(1)) <= 20
    ]
    return min(found) if found else None


def _is_entry_level(title: str, description: str) -> bool:
    required = _parse_min_years_required(f"{title} {description}")
    if required is None:
        return KEEP_IF_NO_REQUIREMENT
    return required <= MAX_YEARS_EXPERIENCE


def _is_full_time(job_type) -> bool:
    """
    Checks the source-reported employment type (jobspy "fulltime"/"internship",
    Lever "Full-time"/"Intern", Ashby "FullTime"/"Contract"). Blank → keep.
    """
    if isinstance(job_type, (list, tuple)):   # jobspy ≥1.4 returns a list of JobType enums
        job_type = " ".join(str(getattr(x, "value", x)) for x in job_type)
    t = re.sub(r"[^a-z]", "", str(job_type or "").lower())
    if not t or "fulltime" in t:
        return True
    return not any(x in t for x in NON_FULL_TIME_TYPES)


def _is_large_company(job: dict) -> bool:
    """
    Indeed's employer size labels: compares the lower bound of the range
    ("1,001 to 5,000" → 1001, "$1B to $5B (USD)" → 1e9) against
    MIN_EMPLOYEES / MIN_REVENUE_USD.
    """
    m = re.search(r"\d[\d,]*", str(job.get("company_num_employees") or ""))
    if m and int(m.group().replace(",", "")) >= config.MIN_EMPLOYEES:
        return True
    m = re.search(r"(\d+(?:\.\d+)?)\s*([KMBT])", str(job.get("company_revenue") or ""), re.IGNORECASE)
    return bool(m) and float(m.group(1)) * _MONEY_UNITS[m.group(2).upper()] >= config.MIN_REVENUE_USD


def match_type(job: dict, matcher: CompanyMatcher) -> str | None:
    """
    "yc" (exact name in yc_companies.csv, or listed with category yc), "list" (in companies.csv),
    "size" (unlisted, Indeed says large), "unlisted", or None for an unlisted institution (dropped).
    """
    company = job["company"]
    if matcher.yc_batch(company):
        return "yc"
    if matcher.matches(company):
        return "yc" if matcher.category(company) == "yc" else "list"
    if INSTITUTION_RE.search(company):
        return None
    return "size" if _is_large_company(job) else "unlisted"


def passes_experience(job: dict) -> bool:
    return _is_entry_level(job["title"], str(job.get("description") or ""))


def filter_jobs(jobs: list[dict], log: RunLog, matcher: CompanyMatcher | None = None) -> list[dict]:
    """
    Company (sets match_type; drops unlisted institutions) → domain title →
    employment type → title seniority/exclusions → years of experience.
    Counts each stage in the run log.
    """
    matcher = matcher or get_matcher()
    stage = Counter()
    unlisted = Counter()
    kept = []
    for j in jobs:
        mt = match_type(j, matcher)
        if mt is None:
            stage["institution"] += 1
            continue
        j["match_type"] = mt
        if not _title_in_domain(j["title"]) or not _title_has_role_noun(j["title"]):
            stage["off_topic_title"] += 1
        elif not _is_full_time(j.get("job_type")):
            stage["not_full_time"] += 1
        elif _title_excluded(j["title"]):
            stage["seniority_title"] += 1
        elif not passes_experience(j):
            stage["experience"] += 1
        else:
            kept.append(j)
            if mt == "unlisted":
                unlisted[j["company"]] += 1

    for name in ("institution", "off_topic_title", "not_full_time", "seniority_title", "experience"):
        log.drop(name, stage[name])
    log.stage("after_filters", len(kept))
    by_type = Counter(j["match_type"] for j in kept)
    print(f"   kept by match_type: {dict(by_type)}", flush=True)
    if unlisted:
        top = ", ".join(f"{c} ({n})" for c, n in unlisted.most_common(config.LOG_TOP_UNLISTED_COMPANIES))
        print(f"   Most frequent unlisted companies kept: {top}", flush=True)
    return kept
