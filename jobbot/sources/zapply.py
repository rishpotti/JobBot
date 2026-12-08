"""zapplyjobs new-grad READMEs (SWE and Data Science 2027): decode zapply.jobs/l/d links."""

from __future__ import annotations

import re
from datetime import date

from .. import dedup
from . import common
from .speedyapply import parse_age

URLS = (
    "https://raw.githubusercontent.com/zapplyjobs/New-Grad-Software-Engineering-Jobs-2027/{branch}/README.md",
    "https://raw.githubusercontent.com/zapplyjobs/New-Grad-Data-Science-Jobs-2027/{branch}/README.md",
)
BRANCHES = ("main", "master")

_LINK_RE = re.compile(r"\((https://zapply\.jobs/l/d/([^?)\s]+)[^)\s]*)\)")
_UUID_TAIL = re.compile(r"^(.+)-([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _workday_req_start(tokens: list[str]) -> int | None:
    """Index of the first token (after tenant and site) that starts a requisition id."""
    for i in range(2, len(tokens)):
        if tokens[i] == tokens[i].upper() and (re.search(r"\d", tokens[i]) or tokens[i] in ("J", "R", "JR", "REQ")):
            return i
    return None


def decode(slug: str) -> tuple[str, str, str]:
    """
    zapply slug -> (ats, board, canonical ATS URL or ""). Slugs look like
    workday-<tenant>-<site...>-<REQ>, greenhouse-<board>-<id>, ashby/lever-<board>-<uuid>,
    sr-<company>-<id>. The URL is synthetic, only used to derive the dedup key.
    """
    ats, _, rest = slug.partition("-")
    ats = ats.lower()
    if ats in ("greenhouse", "gh"):
        board, _, jid = rest.rpartition("-")
        if board and jid.isdigit():
            return "greenhouse", board, f"https://boards.greenhouse.io/{board}/jobs/{jid}"
    elif ats in ("ashby", "lever"):
        m = _UUID_TAIL.match(rest)
        if m:
            host = "jobs.ashbyhq.com" if ats == "ashby" else "jobs.lever.co"
            return ats, m.group(1), f"https://{host}/{m.group(1)}/{m.group(2)}"
    elif ats == "sr":
        board, _, jid = rest.rpartition("-")
        if board and jid.isdigit():
            return "smartrecruiters", board, f"https://jobs.smartrecruiters.com/{board}/{jid}"
    elif ats == "workday":
        tokens = rest.split("-")
        i = _workday_req_start(tokens)
        if i is not None and len(tokens) > 2:
            tenant, site, req = tokens[0], "-".join(tokens[1:i]), "-".join(tokens[i:])
            return "workday", tenant, f"https://{tenant}.wd1.myworkdayjobs.com/en-US/{site}/job/x/t_{req}"
    return (ats if re.fullmatch(r"[a-z]+", ats) else ""), "", ""


def _posted(text: str, today: date | None) -> str:
    text = text.strip()
    return text if _ISO_DATE.match(text) else parse_age(text, today)


def parse(markdown: str, today: date | None = None) -> list[dict]:
    jobs = []
    for line in markdown.splitlines():
        m = _LINK_RE.search(line)
        if not line.startswith("|") or not m:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split(" | ")]
        if len(cells) < 6:
            continue
        company, title, location, posted, visa = (re.sub(r"[*]", "", cells[0]), *cells[1:5])
        ats, board, ats_url = decode(m.group(2))
        key = dedup.ats_key_from_url(ats_url) if ats_url else ""
        flags = []
        if visa:
            flags.append("sponsorship:no" if re.search(r"citizen|no\b", visa, re.I) else "sponsorship:yes")
        jobs.append(common.make_job(
            source="zapply", company=company, title=title, location=location,
            url=m.group(1), ats=ats, board=board, native_key=key,
            url_direct="" if ats == "workday" else ats_url,   # workday's URL is synthetic
            posted_at=_posted(posted, today), flags=flags,
        ))
    return jobs


def fetch(log) -> list[dict]:
    jobs, seen = [], set()
    for template in URLS:
        text = None
        for branch in BRANCHES:
            try:
                r = common.http_get(template.format(branch=branch), timeout=60)
            except Exception as e:  # noqa: BLE001
                print(f"   ⚠️ zapply {branch}: {e}", flush=True)
                continue
            if r.status_code == 200:
                text = r.text
                break
        if text is None:
            print(f"   ⚠️ zapply: could not fetch {template.split('/')[4]}", flush=True)
            continue
        for j in parse(text):
            ident = j["native_key"] or j["url"].split("?")[0]
            if ident not in seen:
                seen.add(ident)
                jobs.append(j)
    log.source("zapply", len(jobs))
    return jobs
