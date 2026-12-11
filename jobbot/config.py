"""Settings shared by every stage. Secrets come only from the environment."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
COMPANIES_FILE = DATA_DIR / "companies.csv"
ATS_BOARDS_FILE = DATA_DIR / "ats_boards.csv"


def load_env() -> None:
    """Loads ROOT/.env for local runs (git-ignored). No-op on GitHub Actions."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(ROOT / ".env")


def utf8_stdio() -> None:
    """Makes stdout/stderr UTF-8 (undecodable output becomes `?`), so Sheet text never crashes a cp1252 console."""
    import sys

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)  # absent on a StringIO under test
        if reconfigure:
            reconfigure(encoding="utf-8", errors="replace")


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# Regions the scraper keeps. US only for now; add "europe" to re-enable all Europe handling
# (location filter, jobspy Europe queries, speedyapply INTL list). Keep targets.yaml `regions` consistent.
TARGET_REGIONS = ("us",)


# ── jobspy (LinkedIn / Indeed / Google) ──────────────────────────────────────
# How far back jobspy searches. Wider than the schedule so a failed or late
# run doesn't lose postings; history dedup removes the overlap.
HOURS_OLD = 72
RESULTS_WANTED = 100               # Indeed (and Google if enabled), per query
# KEYWORDS is split into this many slots; each boards run covers one slot,
# and the three daily runs cover them all.
KEYWORD_SLOTS = 3
SLEEP_BETWEEN_QUERIES = (8, 20)    # seconds between Indeed/Google queries
# Google Jobs via jobspy returned nothing for every query on Dec 7; off until fixed.
JOBSPY_GOOGLE = False

# LinkedIn throttles hard (HTTP 429 on 21 of 22 queries from a home IP on Dec 7),
# so it is a small, capped extra: a few queries per run alternating US/Europe,
# rotated by day so every keyword gets both regions over time.
LINKEDIN_MAX_QUERIES = 8
LINKEDIN_RESULTS_WANTED = 25
LINKEDIN_SLEEP_BETWEEN_QUERIES = (30, 60)
LINKEDIN_STOP_AFTER_ERRORS = 2     # consecutive failed queries → skip the rest this run
# LinkedIn region for the Europe half of the queries ("" = US only).
JOBSPY_EUROPE_LOCATION = "Europe"
LINKEDIN_DETAIL_MAX = 20           # description fetches per run; stops at the first 429
LINKEDIN_DETAIL_SLEEP = (4, 8)     # seconds between LinkedIn description fetches

KEYWORDS = [
    # --- Core AI / ML engineering ---
    "Machine Learning Engineer",
    "ML Engineer",
    "AI Engineer",
    "Artificial Intelligence Engineer",
    "Applied Scientist",
    "Applied Machine Learning Engineer",
    "Research Scientist",
    "Research Engineer",
    "Algorithm Engineer",
    # --- Data science / quant ---
    "Data Scientist",
    "Data Science Analyst",
    "Quantitative Researcher",
    "Quantitative Analyst",
    "Decision Scientist",
    "Risk Modeling Analyst",
    "Financial Engineer",
    # --- Generative AI / LLMs ---
    "Generative AI Engineer",
    "LLM Engineer",
    "NLP Engineer",
    "Natural Language Processing Engineer",
    "Computer Vision Engineer",
    "Deep Learning Engineer",
    # --- Software engineering ---
    "Software Engineer Machine Learning",
    "Software Engineer AI",
    "Software Engineer Data",
    "Data Engineer",
    "MLOps Engineer",
    "AI Infrastructure Engineer",
    # --- Bio / health ---
    "Biomedical Data Scientist",
    "Computational Biologist",
    "AI Scientist",
]

# ── Company matching ─────────────────────────────────────────────────────────
# Unlisted companies are kept as match_type="unlisted". Indeed size labels
# at or above these upgrade them to match_type="size".
MIN_EMPLOYEES = 1000
MIN_REVENUE_USD = 1_000_000_000
LOG_TOP_UNLISTED_COMPANIES = 20

# ── Freshness / digest ───────────────────────────────────────────────────────
# Rows whose known posting date is older than this are dropped before the
# Sheet (the rating step skips anything older than max_age_days anyway).
# Rows with no posting date are kept.
MAX_POSTING_AGE_DAYS = 30
DIGEST_MAX_ROWS = 150              # the email shows the best rows; the rest are in the Sheet

# ── History dedup ────────────────────────────────────────────────────────────
# A posting with a new ID but the same (company, title, first location) as one
# seen within this many days is treated as the same job from another source.
MERGE_WINDOW_DAYS = 30

# ── Sheet ────────────────────────────────────────────────────────────────────
DESCRIPTION_MAX_CHARS = 45_000     # Sheets caps a cell at 50,000
SHEET_CHUNK_ROWS = 200
SHEET_CHUNK_BYTES = 4_000_000

# ── HTTP ─────────────────────────────────────────────────────────────────────
HTTP_TIMEOUT = 20
HTTP_MIN_INTERVAL = 1.0            # seconds between requests to the same host
# Hosts that 429 at the default pace (Workable did on 70 of 94 boards at 1 req/s with 2 in flight).
HOST_MIN_INTERVAL = {"apply.workable.com": 3.0}
# Posted dates are computed in this zone (the scraper runs in UTC on GitHub Actions).
LOCAL_TZ = "America/New_York"

USER_AGENT = "JobBot/2.0 (personal job search)"

# ── Workday ──────────────────────────────────────────────────────────────────
# Workday's search is per tenant; each term is paged up to the cap below.
WORKDAY_SEARCH_TERMS = [
    "machine learning", "data scientist", "software engineer", "artificial intelligence",
    "data engineer", "research scientist", "quantitative",
]
WORKDAY_MAX_PAGES_PER_TERM = 3     # 20 postings per page

# ── Detail pages (new rows only) ─────────────────────────────────────────────
DETAIL_FETCH_MAX = 800             # ATS detail fetches per run; the rest keep list data


# ── company tiers (priority ranking) ─────────────────────────────────────────
# Matched as whole words on the normalized company name (jobqueue.builtin_tier). BIG_TECH scores 1.0, SERVICES 0.3.
BIG_TECH = [
    "Google", "Alphabet", "Meta", "Meta Platforms", "Apple", "Amazon", "AWS", "Amazon Web Services", "Microsoft",
    "Netflix", "NVIDIA", "OpenAI", "Anthropic", "Salesforce", "Adobe", "Uber", "Airbnb", "Stripe", "Databricks",
    "Snowflake", "LinkedIn", "Oracle", "IBM", "Intel", "Cisco", "ServiceNow", "Bloomberg", "Spotify", "Pinterest",
    "Snap", "Dropbox", "Shopify", "DoorDash", "Lyft", "Coinbase", "Robinhood", "Palantir", "Scale AI", "Atlassian",
    "Intuit", "Workday", "Qualcomm", "AMD", "Tesla", "Waymo", "Zoox", "Cruise", "Notion", "Figma", "Ramp", "Plaid",
    "Datadog", "MongoDB", "Cloudflare", "Twilio", "Block", "PayPal", "eBay", "Expedia", "Roblox", "Character.AI",
    "Mistral", "Cohere", "Perplexity", "xAI", "Hugging Face",
]  # "X" (Twitter) is left out on purpose: too ambiguous to match
SERVICES = [
    "Accenture", "PwC", "Deloitte", "KPMG", "EY", "Ernst & Young", "Infosys", "TCS", "Tata Consultancy", "Wipro",
    "Cognizant", "Capgemini", "HCL", "Booz Allen",
]
# Common English words (or names that other firms share): the company must be exactly the word, optionally followed
# only by corporate-suffix words, so "Block Financial", "Apple Hospitality" or "Cohere Health" do not match.
STRICT_TIER_NAMES = ["Meta", "Apple", "Block", "Snap", "Ramp", "Plaid", "Notion", "Figma", "Cruise", "Cohere"]
CORPORATE_SUFFIXES = ["Inc", "Inc.", "LLC", "Corp", "Technologies", "Labs", "AI", "HQ"]
