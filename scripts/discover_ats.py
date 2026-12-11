"""
Weekly: find ATS boards for companies (data/companies.csv, data/yc_companies.csv) that have none.

1. If a website is known (YC data), read its home page and careers pages for links to a known ATS.
2. Otherwise try slug variants of the company name against the Greenhouse, Lever, Ashby,
   SmartRecruiters and Workable public APIs. A hit needs >=1 posting and a plausible identity:
   the board's own company name matches ours, or (no name exposed) the slug is the website's
   domain label or at least 5 characters long.

Every outcome is cached in data/discovery_cache.json and skipped for 30 days, so reruns are incremental.

    python -m scripts.discover_ats [--only yc|companies] [--max-companies N] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlsplit

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobbot import boards, config  # noqa: E402
from jobbot.companies import load_companies, normalize_company  # noqa: E402
from jobbot.sources import yc  # noqa: E402
from jobbot.sources.common import http_get  # noqa: E402

CACHE_FILE = config.DATA_DIR / "discovery_cache.json"
RECHECK_DAYS = 30
MAX_WORKERS = 16
SLUG_ATS = ("greenhouse", "lever", "ashby", "smartrecruiters", "workable")
SUFFIXES = {"inc", "incorporated", "corp", "corporation", "llc", "ltd", "limited", "co", "company",
            "technologies", "technology", "labs", "lab", "ai", "holdings", "group", "the"}
CAREER_PATHS = ("/careers", "/jobs")
_URL_RE = re.compile(r"https?://[^\s\"'<>\\)]+", re.IGNORECASE)
_HREF_RE = re.compile(r"""<a\b[^>]*?href=["']([^"'#]+)["'][^>]*>(.*?)</a>""", re.IGNORECASE | re.DOTALL)
_CAREER_TEXT = re.compile(r"\b(careers?|jobs|join us|we'?re hiring|work with us)\b", re.IGNORECASE)


# ── name / slug helpers ──────────────────────────────────────────────────────

def _alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def name_matches(ours: str, theirs: str) -> bool:
    """Plausibly the same company: equal after stripping punctuation/suffixes, or one contains the other (>=4 chars)."""
    a, b = _alnum(strip_suffixes(ours)), _alnum(strip_suffixes(theirs))
    if not a or not b:
        return False
    return a == b or (min(len(a), len(b)) >= 4 and (a in b or b in a))


def strip_suffixes(name: str) -> str:
    words = [w for w in re.split(r"[\s,]+", normalize_company(name)) if w]
    while len(words) > 1 and words[-1] in SUFFIXES:
        words.pop()
    if len(words) > 1 and words[0] == "the":
        words.pop(0)
    return " ".join(words)


def domain_label(website: str) -> str:
    host = urlsplit(website if "//" in website else f"//{website}").netloc.lower().split(":")[0]
    parts = [p for p in host.split(".") if p and p != "www"]
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org"):
        return parts[-3]
    return parts[-2] if len(parts) >= 2 else ""


def slug_variants(name: str, website: str = "", slug: str = "", extended: bool = False) -> list[str]:
    """Distinct candidate slugs, strongest first (website label, YC slug, then name forms)."""
    base = re.sub(r"[^a-z0-9 -]", "", strip_suffixes(name).replace("&", " and ").replace("'", ""))
    full = re.sub(r"[^a-z0-9 -]", "", normalize_company(name).replace("&", " and ").replace("'", ""))
    out: list[str] = []
    for v in (domain_label(website), slug, base.replace(" ", ""), base.replace(" ", "-"),
              full.replace(" ", ""), full.replace(" ", "-")):
        v = v.strip("-")
        if v and v not in out:
            out.append(v)
    return out[:4] if not extended else out + _extra_variants(name, website)


def _extra_variants(name: str, website: str) -> list[str]:
    label = domain_label(website) or _alnum(strip_suffixes(name))
    first = _alnum(strip_suffixes(name).split(" ")[0]) if name else ""
    out = []
    for v in (f"{label}hq", f"get{label}", first):
        if v and len(v) >= 3 and v not in out and v != label:
            out.append(v)
    return out


# ── website step ─────────────────────────────────────────────────────────────

def board_from_found_url(url: str) -> dict | None:
    """Like boards.board_from_url, plus Greenhouse's embed form (?for=<slug>)."""
    url = url.rstrip(".,;")
    p = urlsplit(url)
    if "greenhouse.io" in p.netloc and "/embed/" in p.path:
        slug = dict(parse_qsl(p.query)).get("for", "")
        return {"ats": "greenhouse", "slug_or_tenant": slug, "site": ""} if slug else None
    return boards.board_from_url(url)


def find_boards_in_html(page: str) -> list[dict]:
    found, seen = [], set()
    for m in _URL_RE.finditer(page or ""):
        b = board_from_found_url(m.group(0))
        if b and boards.key(b) not in seen:
            seen.add(boards.key(b))
            found.append(b)
    return found


def career_links(page: str, base: str) -> list[str]:
    host = urlsplit(base).netloc.lower()
    out = []
    for href, text in _HREF_RE.findall(page or ""):
        if not _CAREER_TEXT.search(re.sub(r"<[^>]+>", " ", text)):
            continue
        url = urljoin(base, href.strip())
        u = urlsplit(url)
        if u.scheme in ("http", "https") and u.netloc.lower().removeprefix("www.") == host.removeprefix("www."):
            out.append(url)
    return out


def _get_text(url: str) -> str:
    try:
        r = http_get(url, timeout=15, allow_redirects=True)
        return r.text if r.status_code == 200 and "html" in r.headers.get("content-type", "html").lower() else ""
    except Exception:  # noqa: BLE001
        return ""


def discover_via_website(website: str) -> list[dict]:
    """ATS boards linked from the site's home page or careers pages (<=4 page fetches)."""
    if not website:
        return []
    base = website if "//" in website else f"https://{website}"
    home = _get_text(base)
    found = find_boards_in_html(home)
    if found:
        return found
    pages = list(dict.fromkeys(career_links(home, base)[:2] + [urljoin(base, p) for p in CAREER_PATHS]))
    for url in pages[:3]:
        found = find_boards_in_html(_get_text(url))
        if found:
            return found
    return []


# ── slug step ────────────────────────────────────────────────────────────────

_TITLE_RE = re.compile(r"<title[^>]*>([^<]*)</title>", re.IGNORECASE)
_TITLE_HOSTS = {"ashby": "https://jobs.ashbyhq.com/{slug}", "lever": "https://jobs.lever.co/{slug}"}


def hosted_page_name(ats: str, slug: str) -> str:
    """Company name from the hosted board's <title> (Ashby: "Acme Jobs", Lever: "Acme"), "" if unavailable."""
    url = _TITLE_HOSTS.get(ats)
    if not url:
        return ""
    m = _TITLE_RE.search(_get_text(url.format(slug=slug)))
    return re.sub(r"\s+Jobs?$", "", m.group(1).strip(), flags=re.IGNORECASE) if m else ""


def discover_via_slugs(name: str, website: str = "", slug: str = "", extended: bool = False) -> dict | None:
    label = domain_label(website)
    for variant in slug_variants(name, website, slug, extended):
        for ats in SLUG_ATS:
            cand = {"ats": ats, "slug_or_tenant": variant, "site": ""}
            try:
                count, their_name = boards.probe(cand, want_name=True)
                if count <= 0:
                    continue
                their_name = their_name or hosted_page_name(ats, variant)
            except Exception:  # noqa: BLE001
                continue
            if their_name:
                ok = name_matches(name, their_name)
            else:
                ok = variant == label or len(variant) >= 5
            if ok:
                return cand
    return None


# ── cache + orchestration ────────────────────────────────────────────────────

def load_cache(path: Path = CACHE_FILE) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_cache(cache: dict, path: Path = CACHE_FILE) -> None:
    Path(path).write_text(json.dumps(cache, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def fresh(entry: dict | None, today: date) -> bool:
    try:
        return bool(entry) and today - date.fromisoformat(entry["checked"]) < timedelta(days=RECHECK_DAYS)
    except (KeyError, ValueError):
        return False


def discover_one(target: dict) -> dict | None:
    """A verified board dict for the company, or None."""
    for b in discover_via_website(target.get("website", "")):
        try:
            if boards.probe(b)[0] > 0:
                return b
        except Exception:  # noqa: BLE001
            continue
    return discover_via_slugs(target["name"], target.get("website", ""), target.get("slug", ""))


def build_targets(only: str | None, board_rows: list[dict]) -> list[dict]:
    active = {normalize_company(r["company"]) for r in board_rows if r["active"] == "1"}
    targets: list[dict] = []
    if only in (None, "yc"):
        for c in yc.load_companies():
            targets.append({"name": c["name"], "website": c.get("website", ""),
                            "slug": c.get("slug", ""), "kind": "yc"})
    if only in (None, "companies"):
        for c in load_companies():
            targets.append({"name": c["name"], "website": "", "slug": "", "kind": "companies"})
    seen, out = set(), []
    for t in targets:
        n = normalize_company(t["name"])
        if n in active or n in seen:
            continue
        seen.add(n)
        out.append(t)
    return out


def run(only: str | None = None, max_companies: int | None = None, dry_run: bool = False,
        today: date | None = None) -> dict:
    today = today or date.today()
    rows = boards.load_all()
    cache = load_cache()
    todo = [t for t in build_targets(only, rows) if not fresh(cache.get(t["name"]), today)]
    if max_companies is not None:
        todo = todo[:max_companies]
    print(f"discover: {len(todo)} companies to check (cache holds {len(cache)})", flush=True)
    lock = threading.Lock()
    done = [0]
    hits = [0]

    def work(t: dict) -> None:
        try:
            b = discover_one(t)
            entry = {"checked": str(today), "result": "found" if b else "none"}
            if b:
                entry["board"] = b
        except Exception as e:  # noqa: BLE001 - an error is cached as unresolved, retried next window
            b, entry = None, {"checked": str(today), "result": f"error: {e}"[:120]}
        with lock:
            cache[t["name"]] = entry
            if b:
                hits[0] += 1
                row = boards.new_row(t["name"], b["ats"], b["slug_or_tenant"], b.get("site", ""), "discovery")
                boards.record_check(row, True, today)
                boards.upsert(rows, row)
            done[0] += 1
            if done[0] % 50 == 0:
                print(f"   {done[0]}/{len(todo)} checked, {hits[0]} boards found", flush=True)
                if not dry_run:
                    save_cache(cache)
                    boards.save_all(rows)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        list(ex.map(work, todo))

    # Coverage of US-region hiring YC companies (the report's denominator).
    active = {normalize_company(r["company"]) for r in rows if r["active"] == "1"}
    us = [c for c in yc.load_companies() if yc.is_us_region(c["regions"].split(";"))]
    covered = sum(1 for c in us if normalize_company(c["name"]) in active)
    summary = {"checked": len(todo), "found": hits[0], "yc_us_total": len(us), "yc_us_with_board": covered}
    print(f"discover summary: {summary}", flush=True)
    if not dry_run:
        save_cache(cache)
        boards.save_all(rows)
    else:
        print("dry run: nothing written", flush=True)
    return summary


def main(argv: list[str] | None = None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--only", choices=("yc", "companies"))
    ap.add_argument("--max-companies", type=int)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    t0 = time.monotonic()
    run(args.only, args.max_companies, args.dry_run)
    print(f"done in {time.monotonic() - t0:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
