"""
Email lookup for outreach contacts through Hunter.io. Only third-party names and company domains leave the machine.

    python -m scripts.find_emails lookup CONTACTS_JSON [--dry-run] [--max-lookups N]
    python -m scripts.find_emails stats

CONTACTS_JSON is a list of {job_key, company, domain, name, ...}. lookup adds email, email_confidence (0-100) and
email_source (pattern-cache | hunter-finder | hunter-pattern | low-confidence | none) and rewrites the file in place.
--dry-run: no API call, no write; cached patterns are still applied to show what would happen.

Cost model: one domain-search per new domain (1 credit) learns the address pattern, which is cached in
~/.jobbot/email_patterns.json (env JOBBOT_EMAIL_CACHE overrides) and reused for free. A domain with no pattern
(cached as a miss for 30 days) may use one email-finder call per contact, while under hunter.max_lookups_per_day.
The key comes from env HUNTER_API_KEY (.env) and is sent as a header; it is never printed.
Exit codes: 0 ok, 1 unexpected error, 2 validation error, 3 stopped (HTTP 429/401 or no key); partial results
are still written.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobbot.sources.common import local_today  # noqa: E402
from scripts.rating_tools import ToolError  # noqa: E402

API = "https://api.hunter.io/v2"
CACHE_ENV = "JOBBOT_EMAIL_CACHE"
MISS_DAYS = 30
MIN_INTERVAL_S = 1.0
TIMEOUT_S = 20
DEFAULT_HUNTER = {"min_confidence": 80, "max_lookups_per_day": 25}
PATTERN_RE = re.compile(r"^(\{(first|last|f|l)\}|[._-])+$")
TITLES = {"dr", "mr", "mrs", "ms", "mx", "prof", "professor", "sir", "eng", "engr"}
SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "phd", "md", "mba", "cpa", "pmp", "pe", "esq", "msc", "ms", "bsc", "cfa"}


class HunterStop(Exception):
    """Hunter refused (429/401) or no key is set: stop calling and report."""


# ── names and patterns ───────────────────────────────────────────────────────

def clean_name(name: str) -> tuple[str, str] | None:
    """(first, last) as lowercase ASCII, or None for a one-word name. Hyphenated last names are kept."""
    s = re.sub(r"\([^)]*\)", " ", str(name or ""))
    s = s.split(",")[0]
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^A-Za-z\s-]", " ", s.replace("'", "").replace("’", ""))  # drops emoji, digits, dots
    words = [w.strip("-").lower() for w in s.split()]
    words = [w for w in words if w]
    while words and words[0] in TITLES:
        words.pop(0)
    while words and words[-1] in SUFFIXES:
        words.pop()
    if len(words) < 2:
        return None
    return words[0], words[-1]


def build_email(pattern: str, first: str, last: str, domain: str) -> str:
    if not PATTERN_RE.match(pattern or ""):
        return ""
    local = pattern.format(first=first, last=last, f=first[:1], l=last[:1])
    return f"{local}@{domain}"


def clean_domain(domain: str) -> str:
    d = re.sub(r"^[a-z]+://", "", str(domain or "").strip().lower()).split("/")[0].split("?")[0]
    return d[4:] if d.startswith("www.") else d


# ── cache ────────────────────────────────────────────────────────────────────

def cache_path() -> Path:
    raw = os.environ.get(CACHE_ENV, "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".jobbot" / "email_patterns.json"


def load_cache(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_cache(path: Path, cache: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def credits_today(cache: dict, today: str) -> int:
    return int((cache.get("_credits") or {}).get(today, 0))


def _entry_usable(entry, at: datetime) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("pattern"):
        return True
    try:
        fetched = datetime.fromisoformat(str(entry.get("fetched_at", "")).replace("Z", "+00:00"))
    except ValueError:
        return False
    return at - fetched < timedelta(days=MISS_DAYS)


# ── Hunter client ────────────────────────────────────────────────────────────

class Hunter:
    """Thin client: header key, 1 request per second, credits counted in the cache file."""

    def __init__(self, key: str, cache: dict, max_daily: int, max_run: int | None = None, session=None,
                 sleep=time.sleep, clock=time.monotonic, today: str = ""):
        self.key, self.cache, self.max_daily, self.max_run = key, cache, max_daily, max_run
        self.session, self.sleep, self.clock, self.today = session, sleep, clock, today
        self.used_run = 0
        self._last = None

    def budget_left(self) -> bool:
        if credits_today(self.cache, self.today) >= self.max_daily:
            return False
        return self.max_run is None or self.used_run < self.max_run

    def get(self, path: str, params: dict) -> dict | None:
        """Returns the JSON body, or None on a non-fatal failure. Raises HunterStop on 429/401/no key."""
        if not self.key:
            raise HunterStop("HUNTER_API_KEY is not set")
        if self.session is None:
            import requests

            self.session = requests.Session()
        if self._last is not None and self.clock() - self._last < MIN_INTERVAL_S:
            self.sleep(MIN_INTERVAL_S - (self.clock() - self._last))
        try:
            resp = self.session.get(f"{API}/{path}", params=params, headers={"X-API-KEY": self.key},
                                    timeout=TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - never echo the exception: it can carry request details
            self._last = self.clock()
            print(f"warning: Hunter request failed ({type(exc).__name__})", file=sys.stderr)
            return None
        self._last = self.clock()
        if resp.status_code in (401, 429):
            raise HunterStop(f"Hunter returned HTTP {resp.status_code}")
        if resp.status_code != 200:
            return None
        credits = self.cache.setdefault("_credits", {})
        credits[self.today] = int(credits.get(self.today, 0)) + 1
        self.used_run += 1
        try:
            body = resp.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None


# ── lookup ───────────────────────────────────────────────────────────────────

def _confidence(value) -> int:
    try:
        return max(0, min(100, int(float(value))))
    except (TypeError, ValueError):
        return 0


def learn_pattern(hunter: Hunter, domain: str, at: datetime) -> dict | None:
    body = hunter.get("domain-search", {"domain": domain, "limit": 1})
    if body is None:
        return None
    data = body.get("data") or {}
    pattern = data.get("pattern") if isinstance(data, dict) else None
    emails = data.get("emails") if isinstance(data, dict) else None
    conf = _confidence(emails[0].get("confidence")) if emails and isinstance(emails[0], dict) else 0
    if not isinstance(pattern, str) or not PATTERN_RE.match(pattern):
        pattern = None
    entry = {"pattern": pattern, "confidence": conf if pattern else 0, "fetched_at": at.strftime("%Y-%m-%dT%H:%M:%SZ")}
    hunter.cache[domain] = entry
    return entry


def lookup_contact(c: dict, hunter: Hunter | None, cache: dict, min_conf: int, at: datetime, dry: bool,
                   fresh: set[str]) -> dict:
    """Returns the contact with email, email_confidence and email_source filled in."""
    out = {**c, "email": "", "email_confidence": 0, "email_source": "none"}
    names = clean_name(c.get("name", ""))
    domain = clean_domain(c.get("domain", ""))
    if not names or not domain:
        return out
    first, last = names
    email, conf, source = "", 0, "none"
    entry = cache.get(domain)
    if not _entry_usable(entry, at):
        entry = None
        if not dry and hunter and hunter.budget_left():
            entry = learn_pattern(hunter, domain, at)
            if entry:
                fresh.add(domain)
    if entry and entry.get("pattern"):
        email = build_email(entry["pattern"], first, last, domain)
        conf = _confidence(entry.get("confidence"))
        source = "hunter-pattern" if domain in fresh else "pattern-cache"
        fresh.discard(domain)  # later contacts of this domain come from the cache
    elif not dry and hunter and hunter.budget_left():
        body = hunter.get("email-finder", {"domain": domain, "first_name": first, "last_name": last})
        data = (body or {}).get("data") or {}
        if isinstance(data, dict) and data.get("email"):
            email, conf, source = str(data["email"]).strip().lower(), _confidence(data.get("score")), "hunter-finder"
    if email and conf < min_conf:
        return {**out, "email": "", "email_confidence": conf, "email_source": "low-confidence"}
    if not email:
        return out
    return {**out, "email": email, "email_confidence": conf, "email_source": source}


def lookup(contacts: list[dict], path: Path, targets: dict, key: str = "", session=None, dry: bool = False,
           max_lookups: int | None = None, sleep=time.sleep, at: datetime | None = None) -> dict:
    at = at or datetime.now(UTC)
    cfg = {**DEFAULT_HUNTER, **((targets or {}).get("hunter") or {})}
    cache = load_cache(path)
    hunter = Hunter(key, cache, int(cfg["max_lookups_per_day"]), max_lookups, session, sleep,
                    today=local_today(at).isoformat())
    results, stopped, fresh = [], "", set()
    try:
        for c in contacts:
            if stopped:
                results.append({**c, "email": "", "email_confidence": 0, "email_source": "none"})
                continue
            try:
                results.append(lookup_contact(c, hunter, cache, int(cfg["min_confidence"]), at, dry, fresh))
            except HunterStop as exc:
                stopped = str(exc)
                results.append({**c, "email": "", "email_confidence": 0, "email_source": "none"})
    finally:  # credits already spent must be recorded even if something unexpected raised
        if not dry:
            save_cache(path, cache)
    return {"contacts": results, "stopped": stopped, "credits_used_run": hunter.used_run,
            "credits_today": credits_today(cache, hunter.today)}


def read_contacts(path: Path) -> list[dict]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ToolError(f"{path} not readable: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ToolError(f"{path} is not valid JSON ({exc})") from exc
    if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
        raise ToolError(f"{path}: must be a JSON list of objects")
    return data


def stats(path: Path, at: datetime | None = None) -> dict:
    at = at or datetime.now(UTC)
    cache = load_cache(path)
    credits = cache.get("_credits") or {}
    month = local_today(at).strftime("%Y-%m")
    return {"domains_cached": sum(1 for k in cache if not k.startswith("_")),
            "credits_today": credits_today(cache, local_today(at).isoformat()),
            "credits_this_month": sum(int(v) for k, v in credits.items() if k.startswith(month))}


# ── CLI ──────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="find_emails", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("lookup")
    sp.add_argument("contacts", type=Path)
    sp.add_argument("--dry-run", action="store_true", help="no API call, no write; prints the result")
    sp.add_argument("--max-lookups", type=int, default=None, help="cap on API calls (credits) in this run")
    sub.add_parser("stats")
    return p


def main(argv: list[str] | None = None, session=None, sleep=time.sleep) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "stats":
            print(json.dumps(stats(cache_path()), indent=2))
            return 0
        from jobbot import candidate, config

        config.load_env()
        contacts = read_contacts(args.contacts)
        targets = candidate.load_targets()
        rep = lookup(contacts, cache_path(), targets, os.environ.get("HUNTER_API_KEY", "").strip(), session,
                     args.dry_run, args.max_lookups, sleep)
        if args.dry_run:
            print(json.dumps(rep["contacts"], ensure_ascii=False, indent=2))
            print("[dry-run] no API calls made, nothing written")
        else:
            args.contacts.write_text(json.dumps(rep["contacts"], ensure_ascii=False, indent=2), encoding="utf-8")
        found = sum(1 for c in rep["contacts"] if c["email"])
        print(f"{len(rep['contacts'])} contacts, {found} with email; credits used this run {rep['credits_used_run']}, "
              f"today {rep['credits_today']}")
        if rep["stopped"]:
            print(f"STOPPED: {rep['stopped']}", file=sys.stderr)
            return 3
        return 0
    except ToolError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - one line for the skill
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
