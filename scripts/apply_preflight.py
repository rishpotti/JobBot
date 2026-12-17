"""Browser-free preflight of an application form (Greenhouse, Lever, Ashby): `apply_tools preflight KEY`.

Fetches the posting's own public application form (the same job-board hosts the scraper reads: the Greenhouse boards
API with ?questions=true, the public Lever apply page, Ashby's public job-board GraphQL), lists the REQUIRED
questions and checks each against what the packet can answer (Form facts, profile-backed questions such as work
authorization and EEO, answer_bank.md headings). Questions nothing covers are the gaps: the caller adds them to the
Questions tab and stops the job before any browser work (CLAUDE.md rule 4) instead of discovering them one browser run
at a time.

Never invents an answer and never logs in. Preflight only reports gaps and warnings. Any fetch error, odd status or
unknown response shape means status "skipped"/"failed": the normal browser path runs unchanged. No LLM calls.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from urllib.parse import urlparse

from scripts.apply_forms import CONSENT_RE, PROFILE_BACKED_RE, clean_for_print, parse_facts, standard_value

TIMEOUT_S = 15
MAX_QUESTIONS = 120
FETCH_ATS = ("greenhouse", "lever", "ashby")
STOP_WORDS = {"a", "an", "the", "of", "to", "in", "for", "you", "your", "are", "is", "do", "does", "have", "has", "be",
              "will", "would", "and", "or", "with", "at", "on", "this", "that", "please", "if", "any", "can", "we",
              "our", "us", "us.", "what", "which", "how", "why", "who", "i", "me", "my", "it", "as", "by", "from"}
ASHBY_QUERY = (
    "query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) { "
    "jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName, jobPostingId: $jobPostingId) { "
    "id applicationForm { sections { fieldEntries { id field isRequired descriptionPlain } } } } }")

# fetch(url, body=None) -> (status, text); a POST when body is given. Raises on network errors (the caller catches).
Fetch = Callable[..., "tuple[int, str]"]


def default_fetch(url: str, body: dict | None = None) -> tuple[int, str]:
    from jobbot.sources.common import http_get, http_post  # throttled, polite User-Agent

    if body is None:
        r = http_get(url, timeout=TIMEOUT_S)
    else:
        r = http_post(url, json=body, timeout=TIMEOUT_S)
    return r.status_code, r.text[:2_000_000]


def _parts(url: str) -> tuple[str, list[str]]:
    p = urlparse(str(url or ""))
    return (p.hostname or "").lower(), [x for x in p.path.split("/") if x]


# ── per-ATS fetch + normalise: each returns [{label, required, type, options}] or None (unknown shape) ──

def _gh_type(t: str) -> str:
    t = str(t or "")
    if t == "input_file":
        return "file"
    if t == "textarea":
        return "textarea"
    if "multi_value" in t:
        return "select"
    return "text"


def fetch_greenhouse(url: str, fetch: Fetch) -> list[dict] | None:
    host, parts = _parts(url)
    if not (host == "greenhouse.io" or host.endswith(".greenhouse.io")) or "jobs" not in parts:
        return None
    i = parts.index("jobs")
    if i < 1 or i + 1 >= len(parts) or not parts[i + 1].isdigit():
        return None
    status, text = fetch(f"https://boards-api.greenhouse.io/v1/boards/{parts[i - 1]}/jobs/{parts[i + 1]}"
                         "?questions=true")
    if status != 200:
        return None
    data = json.loads(text)
    qs = data.get("questions") if isinstance(data, dict) else None
    if not isinstance(qs, list):
        return None
    out = []
    for q in qs:
        if not isinstance(q, dict) or not str(q.get("label") or "").strip():
            continue
        fields = [f for f in (q.get("fields") or []) if isinstance(f, dict)]
        opts = [str(v.get("label")) for f in fields for v in (f.get("values") or []) if isinstance(v, dict)
                and v.get("label")]
        out.append({"label": str(q["label"]).strip(), "required": bool(q.get("required")),
                    "type": _gh_type(fields[0].get("type") if fields else ""), "options": opts[:30]})
    return out


def fetch_lever(url: str, fetch: Fetch) -> list[dict] | None:
    host, parts = _parts(url)
    if not (host == "lever.co" or host.endswith(".lever.co")) or len(parts) < 2:
        return None
    apex = "jobs.eu.lever.co" if ".eu." in host else "jobs.lever.co"
    status, html = fetch(f"https://{apex}/{parts[0]}/{parts[1]}/apply")
    if status != 200:
        return None
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    items = soup.select("li.application-question")
    if not items:
        return None
    out = []
    for li in items:
        lab = li.select_one(".application-label")
        if lab is None:
            continue
        req = lab.select_one(".required") is not None or li.select_one("[required]") is not None
        for span in lab.select(".required"):
            span.extract()
        label = re.sub(r"\s+", " ", lab.get_text(" ", strip=True)).strip(" *✱")
        if not label:
            continue
        kind = "file" if li.select_one("input[type=file]") else "textarea" if li.select_one("textarea") else \
            "select" if li.select_one("select, input[type=radio], input[type=checkbox]") else "text"
        opts = [re.sub(r"\s+", " ", o.get_text(" ", strip=True)) for o in li.select("option, li label")][:30]
        out.append({"label": label, "required": req, "type": kind, "options": [o for o in opts if o]})
    return out


def fetch_ashby(url: str, fetch: Fetch) -> list[dict] | None:
    host, parts = _parts(url)
    if not (host == "ashbyhq.com" or host.endswith(".ashbyhq.com")) or len(parts) < 2:
        return None
    body = {"operationName": "ApiJobPosting", "query": ASHBY_QUERY,
            "variables": {"organizationHostedJobsPageName": parts[0], "jobPostingId": parts[1]}}
    status, text = fetch("https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting", body)
    if status != 200:
        return None
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("errors"):
        return None
    form = ((data.get("data") or {}).get("jobPosting") or {}).get("applicationForm")
    sections = form.get("sections") if isinstance(form, dict) else None
    if not isinstance(sections, list):
        return None
    out = []
    for sec in sections:
        for e in (sec or {}).get("fieldEntries") or []:
            fld = e.get("field") if isinstance(e, dict) else None
            if not isinstance(fld, dict) or not str(fld.get("title") or "").strip():
                continue
            ftype = str(fld.get("type") or "")
            kind = "file" if ftype == "File" else "textarea" if ftype == "LongText" else \
                "select" if ftype in ("ValueSelect", "MultiValueSelect", "Boolean") else "text"
            opts = [str(v.get("label")) for v in fld.get("selectableValues") or [] if isinstance(v, dict)
                    and v.get("label")]
            out.append({"label": str(fld["title"]).strip(), "required": bool(e.get("isRequired")), "type": kind,
                        "options": opts[:30]})
    return out


FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby}


# ── matching ─────────────────────────────────────────────────────────────────

def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", str(text).lower()) if t not in STOP_WORDS and len(t) > 1}


def bank_headings(bank_text: str) -> list[str]:
    return [ln[3:].strip() for ln in str(bank_text).splitlines() if ln.startswith("## ") and ln[3:].strip()]


def covered_by_bank(label: str, headings: list[str]) -> bool:
    """A bank heading is the same question: equal after normalising, one contains the other, or most meaningful words
    are shared (a strict overlap, so a reworded duplicate is accepted but a different question is not)."""
    lt = _tokens(label)
    if not lt:
        return False
    norm = " ".join(sorted(lt))
    for h in headings:
        ht = _tokens(h)
        if not ht:
            continue
        if norm == " ".join(sorted(ht)):
            return True
        inter = len(lt & ht)
        if min(len(lt), len(ht)) >= 3 and inter / min(len(lt), len(ht)) >= 0.8 and inter / len(lt | ht) >= 0.5:
            return True
    return False


def check_questions(questions: list[dict], packet_text: str, bank_text: str) -> dict:
    """{"gaps": [{label, type, options}], "warnings": [...], "required": n, "covered": n}. Pure."""
    facts = parse_facts(packet_text)
    if not bank_text and "## Approved answers" in packet_text:  # the packet embeds the whole bank after this heading
        bank_text = packet_text[packet_text.index("## Approved answers") + len("## Approved answers"):]
    headings = bank_headings(bank_text)
    gaps: list[dict] = []
    warnings: list[str] = []
    required = covered = 0
    approvals = " ".join(v for k, v in facts.items() if k == "standing approval from the user")
    for qn in questions[:MAX_QUESTIONS]:
        if not qn.get("required"):
            continue
        label, kind = str(qn.get("label", "")), str(qn.get("type", "text"))
        required += 1
        if kind == "file":
            if not re.search(r"resume|cv\b|curriculum|cover letter", label, re.I):
                warnings.append(f"required file upload: {clean_for_print(label, 80)}")
            else:
                covered += 1
            continue
        if standard_value(label, facts) is not None or PROFILE_BACKED_RE.search(label):
            covered += 1
            continue
        if kind == "select" and CONSENT_RE.search(label) and not covered_by_bank(label, headings):
            warnings.append(f"consent or terms box: {clean_for_print(label, 80)}"
                            + ("" if approvals else " (no standing approval in the packet)"))
            continue
        if covered_by_bank(label, headings):
            covered += 1
            continue
        gaps.append({"label": label, "type": kind, "options": qn.get("options") or []})
    return {"gaps": gaps, "warnings": warnings, "required": required, "covered": covered}


def run_preflight(claim: dict, packet_text: str, bank_text: str = "", fetch: Fetch | None = None) -> dict:
    """The preflight report. status: ok (no gaps), gaps, skipped (no public form for this ATS/URL) or failed (the fetch
    or parse failed: carry on with the browser path)."""
    ats = str(claim.get("ats", "")).strip().lower()
    url = str(claim.get("url", ""))
    base = {"job_key": claim.get("job_key", ""), "ats": ats, "gaps": [], "warnings": [], "required": 0, "covered": 0}
    fn = FETCHERS.get(ats)
    if fn is None:
        return {**base, "status": "skipped", "note": f"no public form preflight for {ats or 'this ATS'}"}
    try:
        questions = fn(url, fetch or default_fetch)
    except Exception as exc:  # noqa: BLE001 - network, JSON and parser errors all mean: use the browser path
        return {**base, "status": "failed", "note": f"{type(exc).__name__}: {str(exc)[:120]}"}
    if not questions:
        return {**base, "status": "skipped", "note": "form not readable from the public endpoint"}
    res = check_questions(questions, packet_text, bank_text)
    return {**base, **res, "status": "gaps" if res["gaps"] else "ok"}
