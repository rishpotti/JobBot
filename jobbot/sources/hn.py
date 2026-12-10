"""Hacker News "Ask HN: Who is hiring?" (latest month): entry-level comments in target locations."""

from __future__ import annotations

import re
from datetime import datetime

from .. import filters
from ..text import html_to_text
from . import common

SEARCH = "https://hn.algolia.com/api/v1/search_by_date"
ITEM = "https://hn.algolia.com/api/v1/items/{id}"
COMMENT_URL = "https://news.ycombinator.com/item?id={id}"

ENTRY_RE = re.compile(
    r"new[\s-]*grad|entry[\s-]*level|\bjunior\b|\bjr\.?\s|recent\s+grad|early[\s-]career|"
    r"\b0\s*[-–to]+\s*2\s*(?:\+\s*)?years?|university\s+grad",
    re.IGNORECASE,
)
REMOTE_RE = re.compile(r"\bremote\b|\bUSA?\b|\bUnited States\b", re.IGNORECASE)
_ROLE_SPLIT_RE = re.compile(r"\s*(?:,|/|;|\band\b|\bor\b|\+)\s*", re.IGNORECASE)


def first_line(html: str) -> str:
    return html_to_text(re.split(r"(?i)<p>|<br\s*/?>", html or "", maxsplit=1)[0]).split("\n")[0].strip()


def _roles(segment: str) -> list[str]:
    parts = [p.strip() for p in _ROLE_SPLIT_RE.split(segment)
             if p.strip() and p.count("(") == p.count(")")]
    whole = segment.strip()
    return [*parts, whole] if re.search(r"[,;]", whole) else [whole, *parts]


def pick_title(segments: list[str]) -> str:
    """First role candidate (segments after the company) that is in-domain and not excluded."""
    for seg in segments:
        for cand in _roles(seg):
            if filters._title_in_domain(cand) and not filters._title_excluded(cand):
                return cand
    return ""


def pick_location(segments: list[str]) -> str:
    found = [s for s in segments
             if len(s) < 80 and (REMOTE_RE.search(s) or filters._segment_region(s) in ("us", "europe"))]
    return " | ".join(found)


def parse_comment(c: dict) -> dict | None:
    html = c.get("text") or ""
    if not html or c.get("id") is None:
        return None
    text = html_to_text(html)
    if not ENTRY_RE.search(text):
        return None
    segments = [s.strip() for s in first_line(html).split("|") if s.strip()]
    if len(segments) < 2:
        return None
    company, rest = segments[0], segments[1:]
    title = pick_title(rest)
    if not title:
        return None
    location = pick_location(rest)
    if not location and any(filters._segment_region(s) == "other" for s in rest if len(s) < 80):
        return None
    if location and not filters._is_target_location(location):
        return None
    cid = c["id"]
    return common.make_job(
        source="hn", company=company, title=title, location=location,
        url=COMMENT_URL.format(id=cid), native_key=f"hn:{cid}",
        posted_at=common.to_local_date(c.get("created_at")), description=text,
    )


def parse_story(story: dict) -> list[dict]:
    jobs = []
    for c in story.get("children") or []:
        j = parse_comment(c)
        if j:
            jobs.append(j)
    return jobs


def latest_story_id(search: dict) -> str:
    hits = [h for h in search.get("hits", [])
            if re.match(r"\s*ask hn: who is hiring", h.get("title") or "", re.IGNORECASE)]
    hits.sort(key=lambda h: h.get("created_at") or "", reverse=True)
    return str(hits[0]["objectID"]) if hits else ""


def fetch(log) -> list[dict]:
    r = common.http_get(SEARCH, params={"tags": "story,author_whoishiring"}, timeout=60)
    r.raise_for_status()
    sid = latest_story_id(r.json())
    if not sid:
        raise RuntimeError("no 'Who is hiring' story found")
    r = common.http_get(ITEM.format(id=sid), timeout=120)
    r.raise_for_status()
    jobs = parse_story(r.json())
    print(f"   hn: story {sid} ({datetime.now():%Y-%m-%d}), {len(jobs)} entry-level comments", flush=True)
    log.source("hn", len(jobs))
    return jobs
