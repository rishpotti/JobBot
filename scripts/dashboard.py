"""Local dashboard. Static mode writes one self-contained HTML page (work/dashboard.html); serve mode runs it live.

    python -m scripts.dashboard [--out PATH] [--dry-run] [--open]
    python -m scripts.dashboard serve [--port N] [--no-open]

Static mode reads the Sheet only and never writes to it. Serve mode binds 127.0.0.1 only and adds per-job buttons
(mark applied by hand, not interested, undo) and a "Start apply session" button that opens a terminal running
/apply-batch, a "Tailor selected" button (rated rows with no resume) that opens a terminal running /retailor, and
"Re-tailor selected" (ready/manual rows ticked "re-tailor": /retailor ... force, each keeps its status).
Actions are POST-only, need a per-process token, and are appended to logs/dashboard_actions.jsonl.
Every Sheet-derived string is escaped (postings are untrusted) and only http(s) URLs become links.
"""

from __future__ import annotations

import argparse
import hmac
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote

from jobbot import jobqueue as q
from scripts import apply_tools, pause, runlock

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "work" / "dashboard.html"
ACTION_LOG = ROOT / "logs" / "dashboard_actions.jsonl"
DEFAULT_PORT = 8765
MAX_BODY = 64 * 1024
NOTE_CHARS = 140
BELOW_LINE_TOP = 50
BELOW_LINE_MIN_FIT = 5
LIVE_ROWS = 50  # live page: rows per long table before "Show all" (the rest is fetched on demand)
CACHE_TABS = ("Jobs", "Questions", "Outreach")
CACHE_REFRESH_SECONDS = 20  # the page polls /version every few seconds and redraws on a change
TABS_REFRESH_SECONDS = 600  # the tab list (one metadata read) is re-read this often, not on every reload
ARCHIVE_REFRESH_SECONDS = 1800  # applied rows moved to Archive (after 30 days) still count; re-read this often
SLOW_ACTION_SECONDS = 4.0  # a button that takes longer is noted in logs/dashboard_slow.jsonl (Sheet quota backoff?)
SLOW_LOG = ROOT / "logs" / "dashboard_slow.jsonl"
CHILD_ENV = "JOBBOT_DASH_CHILD"  # set by the `serve` supervisor on the server process it runs
TOKEN_ENV = "JOBBOT_DASH_TOKEN"  # the supervisor's token: the same across restarts, so open pages keep working
WATCH_GLOBS = ("scripts/*.py", "jobbot/**/*.py")  # a change here restarts the served dashboard
WATCH_SECONDS = 1.5


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def safe_url(value) -> str:
    url = str(value or "").strip()
    return url if url.lower().startswith(("http://", "https://")) else ""


def file_uri(value) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        p = Path(raw).resolve()
        return p.as_uri() if p.is_file() else ""
    except (OSError, ValueError):
        return ""


def _status(r: dict) -> str:
    return str(r.get("status", "")).strip().lower()


def _num(r: dict, col: str) -> float:
    n = q.num(r.get(col))
    return n if n is not None else float("-inf")


def _sort_key(r: dict):
    return (0 if str(r.get("hot", "")).strip() else 1, -_num(r, "priority"))


def _day(value) -> date | None:
    ts = q.parse_ts(value)
    return q.local_date(ts) if ts else None  # New York calendar date, like every other daily boundary


def accounts_needed(rows: list[dict], work: Path | None = None) -> list[dict]:
    """Login sites of ready rows without a recorded account. Never raises: shows nothing on any failure."""
    try:
        return apply_tools.accounts_needed(rows, work or ROOT / "work")
    except Exception:  # noqa: BLE001 - a broken ledger or odd row must not break the dashboard
        return []


def submit_blocked(work: Path | None = None) -> list[dict]:
    """Jobs whose Submit click was refused by a permission check (apply_tools submit-blocked). Never raises."""
    try:
        return apply_tools.submit_blocked_jobs(work or ROOT / "work")
    except Exception:  # noqa: BLE001
        return []


def blocked_html(rows: list[dict]) -> str:
    if not rows:
        return ""
    items = "".join(f"<li>{esc(r.get('company'))} - {esc(r.get('title'))}</li>" for r in rows)
    return ('<div class="hint"><b>Submit blocked: click in the open tab.</b> The form is filled and approved; '
            f'Submit it in the Chrome tab, then reply "submitted" in the apply session.<ul>{items}</ul></div>')


def collect(sh, today: date | None = None, work: Path | None = None, top_fit_min: float | None = None) -> dict:
    """Groups Sheet rows into the dashboard sections. Read-only."""
    if top_fit_min is None:
        top_fit_min = float(_visa_targets().get("top_fit_min", q.DEFAULTS["top_fit_min"]))
    today = today or q.local_date(datetime.now(UTC))
    jobs = q.need_tab(sh, "Jobs").rows
    by = {}
    for r in jobs:
        by.setdefault(_status(r), []).append(r)

    def ordered(rows):
        return sorted(rows, key=_sort_key)

    ready, manual = by.get("ready", []), by.get("manual", [])
    hot = [r for r in ready + manual if str(r.get("hot", "")).strip()]
    top = [r for r in ready + manual if not str(r.get("hot", "")).strip() and _num(r, "fit_score") >= top_fit_min]
    needs = by.get("needs_human", [])
    applied = sorted(by.get("applied", []), key=lambda r: str(r.get("applied_at", "")), reverse=True)
    archived = archived_applied(sh)  # applied rows moved to the Archive tab after q.ARCHIVE_DAYS still count
    below = [r for r in by.get("rated", []) if _num(r, "fit_score") >= BELOW_LINE_MIN_FIT]
    below = sorted(below, key=lambda r: (-_num(r, "fit_score"), -_num(r, "priority")))[:BELOW_LINE_TOP]

    week_start = today - timedelta(days=today.weekday())
    weeks = [week_start - timedelta(weeks=i) for i in range(7, -1, -1)]
    counts = dict.fromkeys(weeks, 0)
    for at in [r.get("applied_at") for r in applied] + archived:
        d = _day(at)
        if d:
            ws = d - timedelta(days=d.weekday())
            if ws in counts:
                counts[ws] += 1

    questions = []
    qt = q.open_tab(sh, "Questions")
    if qt:
        questions = [r for r in qt.rows if str(r.get("question", "")).strip()
                     and not str(r.get("answer", "")).strip()]
    outreach = []
    ot = q.open_tab(sh, "Outreach")
    if ot:
        for r in ot.rows:
            st = str(r.get("status", "")).strip().lower()
            due = _day(r.get("follow_up_on"))
            if st == "drafted":
                label = "draft ready, not sent"
            elif st == "followup_drafted":
                label = "follow-up drafted, not sent"
            elif st == "sent" and due and due <= today:
                label = "follow-up due"
            else:
                continue
            outreach.append({**r, "_label": label})
        outreach.sort(key=lambda r: str(r.get("follow_up_on", "")) or "9999")

    return {
        "hot": ordered(hot), "top_fit": sorted(top, key=lambda r: -_num(r, "priority")),
        "ready": ordered(ready), "manual": ordered(manual),
        "needs": ordered(needs), "questions": questions, "applied": applied, "applied_archived": len(archived),
        "weeks": list(counts.items()), "applied_week": counts[week_start],
        "expired": len(by.get("expired", [])), "below": below, "outreach": outreach,
        "backlog": len(by.get("new", [])),
        "accounts_needed": accounts_needed(jobs, work),
        "submit_blocked": submit_blocked(work),
    }


def section_counts(d: dict) -> dict[str, int]:
    return {"hot": len(d["hot"]), "top_fit": len(d["top_fit"]), "ready": len(d["ready"]),
            "referral_manual": len(d["manual"]),
            "needs_you": len(d["needs"]) + len(d["questions"]),
            "applied": len(d["applied"]) + d.get("applied_archived", 0),
            "applied_this_week": d["applied_week"], "expired": d["expired"],
            "rated_below_line": len(d["below"]), "outreach": len(d["outreach"]),
            "rated_backlog_new": d["backlog"]}


# ── rendering ────────────────────────────────────────────────────────────────

def _link(url, text, extra: str = "") -> str:
    u = safe_url(url)
    if not u:
        return esc(text)
    return f'<a href="{esc(u)}" target="_blank" rel="noopener noreferrer"{extra}>{esc(text)}</a>'


def _local_link(path, text) -> str:
    uri = file_uri(path)
    return f'<a href="{esc(uri)}" target="_blank" rel="noopener noreferrer">{esc(text)}</a>' if uri else ""


def _trunc(text: str, n: int = NOTE_CHARS) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _note_cell(text) -> str:
    full = " ".join(str(text or "").split())
    return f'<td class="note" title="{esc(full)}">{esc(_trunc(full))}</td>'


def _search_attr(r: dict) -> str:
    return esc(f"{r.get('company', '')} {r.get('title', '')}".lower())


DOC_AREAS = {"resumes": {".pdf"}, "work/covers": {".txt"}}  # the only files /doc serves (resumes, cover letters)
DOC_TYPES = {".pdf": "application/pdf", ".txt": "text/plain; charset=utf-8"}


def doc_path(value, root: Path | None = None) -> Path | None:
    """The resume or cover-letter file a row points at, if it sits in one of DOC_AREAS with that area's file type."""
    raw = str(value or "").strip()
    if not raw:
        return None
    root = root or ROOT
    try:
        p = Path(raw).expanduser()
        p = (p if p.is_absolute() else root / p).resolve()
        areas = [((root / a).resolve(), sufs) for a, sufs in DOC_AREAS.items()]
    except (OSError, ValueError):
        return None
    if not any(p.is_relative_to(base) and p.suffix.lower() in sufs for base, sufs in areas) or not p.is_file():
        return None
    return p


def _served_link(value, text) -> str:
    """Live page: browsers block file:// links from an http page, so the server hands out the file at /doc."""
    p = doc_path(value)
    if p is None:
        return ""
    rel = p.relative_to(ROOT.resolve()).as_posix()
    return f'<a href="/doc?f={esc(quote(rel))}" target="_blank" rel="noopener noreferrer">{esc(text)}</a>'


def _docs(r: dict, live: bool = False) -> str:
    link = _served_link if live else _local_link
    parts = [link(r.get("resume_file"), "resume"), link(r.get("cover_letter_file"), "cover")]
    return " ".join(p for p in parts if p)


def _fmt_num(v) -> str:
    n = q.num(v)
    return "" if n is None else f"{n:g}"


def _action_cell(r: dict) -> str:
    manual = ""
    if str(r.get("status", "")).strip().lower() in q.MANUAL_ONLY_FROM:
        manual = ('<button data-act="manual" title="Keep this one for me to apply by hand; apply sessions skip it">'
                  'Manual only</button> ')
    status = str(r.get("status", "")).strip().lower()
    if status in q.BACK_TO_READY_FROM and "referral:" not in str(r.get("apply_notes", "")):
        manual += ('<button data-act="ready" title="Let apply sessions take this job again (e.g. after you answered '
                   'its question in the Sheet); the daily manual picks then leave it alone">Back to ready</button> ')
    rt = ""
    if retailorable(r):
        rt = (f' <label class="rt" title="Tick to rebuild this resume (Re-tailor selected); the job keeps its status">'
              f'<input type="checkbox" class="rpick" value="{esc(r.get("job_key"))}"> re-tailor</label>')
    return ('<td class="act"><button data-act="applied" title="I applied to this by hand">Mark applied</button> '
            f'{manual}<button data-act="skip">Not interested</button>{rt}</td>')


def _pick_cell(r: dict) -> str:
    return f'<td><input type="checkbox" class="pick" value="{esc(r.get("job_key"))}" aria-label="select"></td>'


PICKABLE = ("ready", "manual")  # Apply to selected: ready rows, and manual rows the user picks (never referral ones)


def _no_pick_cell(r: dict) -> str:
    """No tick box; an Indeed listing in an apply-able status says why (the session would refuse it)."""
    status = str(r.get("status", "")).strip().lower()
    if status in PICKABLE and q.is_indeed_url(r.get("url")):
        return ('<td><span class="pill" title="The link is still the Indeed listing; apply sessions need the '
                "company's own application page. Apply by hand, or wait for link resolution.\">"
                "no company link</span></td>")
    return "<td></td>"


def pickable(r: dict) -> bool:
    status = str(r.get("status", "")).strip().lower()
    if status == "manual" and ("referral:" in str(r.get("apply_notes", "")) or q.is_manual_company(r, _visa_targets())):
        return False  # a referral company: ask for the referral and apply by hand
    if q.is_indeed_url(r.get("url")):
        return False  # apply sessions never claim an Indeed listing; it waits for the company's own link
    return status in PICKABLE


def _tailor_cell(r: dict) -> str:
    return (f'<td><input type="checkbox" class="tpick" value="{esc(r.get("job_key"))}" '
            'title="Tick to build a resume for this job (it then becomes manual)" aria-label="select to tailor"></td>')


RETAILOR_FROM = ("ready", "manual")


def retailorable(r: dict) -> bool:
    """A ready or manual row that already has a resume: Re-tailor rebuilds it and the row keeps its status."""
    return (str(r.get("status", "")).strip().lower() in RETAILOR_FROM and bool(str(r.get("resume_file", "")).strip()))


def tailorable(r: dict) -> bool:
    """A rated row with no resume yet: the Tailor button can build one (the row then ends manual)."""
    return (str(r.get("status", "")).strip().lower() == "rated" and not str(r.get("resume_file", "")).strip())


def _visa_targets() -> dict:
    """Targets for the visa pills; the built-in defaults when targets.yaml cannot be loaded."""
    try:
        return q.get_targets()
    except Exception:  # noqa: BLE001 - a broken targets file must not break the page
        return q.DEFAULTS


def job_table(rows: list[dict], kind: str = "job", actions: bool = False, limit: int | None = None,
              section: str = "") -> str:
    """`limit` (live page only): render the first rows and a Show all row that fetches /section?name=<section>."""
    total = len(rows)
    if limit is not None and total > limit:
        rows = rows[:limit]
    else:
        limit = None
    if not rows:
        return '<p class="empty">Nothing here.</p>'
    head = ["Company", "Title", "Location", "Fit", "Pri", "Notes", "Posted", "Docs"]
    if kind == "manual":
        head.insert(2, "Route")
    if kind == "needs":
        head.append("Reason")
    pick = actions and kind in ("job", "manual")
    if pick:
        head.insert(0, "")
    if actions:
        head.append("Actions")
    out = ["<table><thead><tr>" + "".join(_th(h) for h in head) + "</tr></thead><tbody>"]
    vt = _visa_targets()
    for r in rows:
        hot = str(r.get("hot", "")).strip()
        badge = ' <span class="pill hot">hot</span>' if hot else ""
        if label := q.visa_pill(r, vt):
            badge += f' <span class="pill visa">{esc(label)}</span>'
        cells = [f"<td>{esc(r.get('company'))}{badge}</td>", f"<td>{_link(r.get('url'), r.get('title'))}</td>"]
        if pick:
            cells.insert(0, _pick_cell(r) if pickable(r) else _tailor_cell(r) if tailorable(r) else _no_pick_cell(r))
        if kind == "manual":
            notes = str(r.get("apply_notes", "")) + " " + str(r.get("tags", ""))
            route = ("ask for referral" if "referral:" in notes
                     else "apply manually" if "manual:" in notes else "manual")
            cells.append(f'<td><span class="pill">{esc(route)}</span></td>')
        cells += [f"<td>{esc(r.get('location'))}</td>", f"<td class=\"n\">{esc(_fmt_num(r.get('fit_score')))}</td>",
                  f"<td class=\"n\">{esc(_fmt_num(r.get('priority')))}</td>", _note_cell(r.get("fit_notes")),
                  f"<td>{esc(str(r.get('posted_at', ''))[:10])}</td>", f"<td>{_docs(r, actions)}</td>"]
        if kind == "needs":
            reason = r.get("needs_human_reason") or r.get("apply_notes") or r.get("fit_notes")
            cells.append(_note_cell(reason))
        key_attr = ""
        if actions:
            cells.append(_action_cell(r))
            key_attr = f' data-key="{esc(r.get("job_key"))}"'
        out.append(f'<tr data-q="{_search_attr(r)}"{key_attr}>' + "".join(cells) + "</tr>")
    if limit is not None:
        out.append(f'<tr class="more"><td colspan="{len(head)}"><button class="showall" data-section="{esc(section)}">'
                   f"Show all {total}</button></td></tr>")
    out.append("</tbody></table>")
    return "".join(out)


SORTABLE = {"Fit": "num", "Pri": "num", "Posted": "text"}


def _th(h: str) -> str:
    """Fit, Pri and Posted headers sort the table on click (highest first, click again to flip)."""
    kind = SORTABLE.get(h)
    if not kind:
        return f"<th>{h}</th>"
    return f'<th class="sort" data-type="{kind}" title="Sort by {h}">{h}</th>'


LIVE_SECTIONS = {"hot": "job", "top_fit": "job", "ready": "job", "manual": "manual", "below": "job"}


def section_html(d: dict, name: str) -> str:
    """One long table in full, for the live page's Show all."""
    return job_table(d[name], LIVE_SECTIONS[name], True)


def applied_table(d: dict) -> str:
    weeks = "".join(f"<tr><td>{w.isoformat()}</td><td class=\"n\">{c}</td></tr>" for w, c in d["weeks"])
    out = [f'<p>Expired postings: <b>{d["expired"]}</b></p>',
           f'<table class="small"><thead><tr><th>Week of</th><th>Applied</th></tr></thead>'
           f'<tbody>{weeks}</tbody></table>']
    if not d["applied"]:
        return "".join(out) + '<p class="empty">Nothing applied yet.</p>'
    out.append("<table><thead><tr><th>Applied</th><th>Company</th><th>Title</th></tr></thead><tbody>")
    for r in d["applied"]:
        out.append(f'<tr data-q="{_search_attr(r)}"><td>{esc(str(r.get("applied_at", ""))[:10])}</td>'
                   f'<td>{esc(r.get("company"))}</td><td>{_link(r.get("url"), r.get("title"))}</td></tr>')
    out.append("</tbody></table>")
    if d.get("applied_archived"):
        out.append(f'<p class="empty">Plus {d["applied_archived"]} older applications in the Archive tab '
                   f'(moved there after {q.ARCHIVE_DAYS} days; counted above).</p>')
    return "".join(out)


def needs_html(d: dict, actions: bool = False) -> str:
    out = [job_table(d["needs"], "needs", actions)]
    if d["questions"]:
        out.append("<h3>Open questions</h3><table><thead><tr><th>Company</th><th>Question</th>"
                   "<th>Type</th><th>Options</th><th>Asked</th></tr></thead><tbody>")
        for r in d["questions"]:
            out.append(f'<tr data-q="{_search_attr(r)}"><td>{esc(r.get("company"))}</td>'
                       f'{_note_cell(r.get("question"))}<td>{esc(r.get("field_type"))}</td>'
                       f'{_note_cell(r.get("options"))}<td>{esc(str(r.get("asked_at", ""))[:10])}</td></tr>')
        out.append("</tbody></table>")
    return "".join(out)


def accounts_html(tenants: list[dict], actions: bool = False) -> str:
    if not tenants:
        return ""
    head = "<th>Site</th><th>System</th><th>Company</th><th>Jobs waiting</th><th>Best priority</th><th>Top job</th>"
    extra = "<th>Actions</th>" if actions else "<th>Mark created</th>"
    how = ("then mark it here." if actions else
           "then mark it: in the live dashboard (<code>python -m scripts.dashboard serve</code>) with the "
           "Account created button, by tapping Created on the phone push, or with the command in the last column.")
    out = [f'<details open><summary>Accounts needed<span class="badge">{len(tenants)}</span></summary>'
           '<div class="body"><p class="hint">Create the account yourself in the browser (it saves the password), '
           f'{how} Pushes go to your phone after each rating run.</p>'
           f'<table><thead><tr>{head}{extra}</tr></thead><tbody>']
    for t in tenants:
        pri = "" if t.get("best_priority") is None else f"{t['best_priority']:g}"
        cells = (f'<td>{esc(t["site"])}</td><td>{esc(t.get("ats", ""))}</td><td>{esc(t["company"])}</td>'
                 f'<td class="n">{esc(t["jobs"])}</td><td class="n">{esc(pri)}</td>'
                 f'<td>{_link(t.get("example_url"), "open job")}</td>')
        if actions:
            cells += f'<td class="wd"><button data-site="{esc(t["site"])}">Account created</button></td>'
        else:
            cells += (f'<td><code>python -m scripts.apply_tools account {esc(t["site"])} --created</code></td>')
        out.append(f'<tr data-q="{esc(t["site"])} {esc(str(t["company"]).lower())}">{cells}</tr>')
    out.append("</tbody></table></div></details>")
    return "".join(out)


def outreach_html(rows: list[dict]) -> str:
    if not rows:
        return '<p class="empty">Nothing here.</p>'
    out = ["<table><thead><tr><th>Name</th><th>Company</th><th>Status</th><th>Next date</th>"
           "</tr></thead><tbody>"]
    for r in rows:
        out.append(f'<tr data-q="{esc(str(r.get("company", "")).lower())} {esc(str(r.get("name", "")).lower())}">'
                   f'<td>{_link(r.get("profile_url"), r.get("name"))}</td><td>{esc(r.get("company"))}</td>'
                   f'<td>{esc(r["_label"])}</td><td>{esc(str(r.get("follow_up_on", ""))[:10])}</td></tr>')
    out.append("</tbody></table>")
    return "".join(out)


CSS = """
:root{--bg:#0f0808;--fg:#f1e4e4;--card:#1c0e0f;--line:#3d1a1d;--mut:#b39495;--acc:#e0393e;--hot:#f5b041;
color-scheme:dark}
body{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:14px/1.4 system-ui,Segoe UI,sans-serif}
h1{font-size:20px;margin:0 0 2px;color:var(--acc);letter-spacing:.02em}.sub{color:var(--mut);margin-bottom:12px}
.tiles{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}
.tile{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 14px;min-width:90px}
.tile b{display:block;font-size:22px}.tile span{color:var(--mut);font-size:12px}
#filter{width:100%;max-width:420px;padding:7px 10px;border:1px solid var(--line);border-radius:6px;
background:var(--card);color:var(--fg);margin-bottom:12px}
details{background:var(--card);border:1px solid var(--line);border-left:3px solid #8b0000;
border-radius:8px;margin-bottom:10px}
summary{cursor:pointer;padding:9px 12px;font-weight:600}
.badge{background:var(--acc);color:var(--bg);border-radius:10px;padding:1px 8px;margin-left:6px;font-size:12px}
.body{padding:0 12px 10px;overflow-x:auto}
table{border-collapse:collapse;width:100%;margin-bottom:8px}table.small{width:auto}
th,td{text-align:left;padding:4px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mut);font-weight:600;font-size:12px}td.n{text-align:right}
td.note{color:var(--mut);max-width:380px}a{color:var(--acc)}
.pill{border:1px solid var(--line);border-radius:8px;padding:0 6px;font-size:11px}
.pill.hot{color:var(--hot);border-color:var(--hot)}.pill.visa{color:var(--mut)}.empty{color:var(--mut)}
tr.hide{display:none}
th.sort{cursor:pointer;user-select:none}th.sort:hover{color:var(--acc)}
th.sort[data-dir=desc]::after{content:" \\25BC"}th.sort[data-dir=asc]::after{content:" \\25B2"}
.bar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:8px 0 12px}
.bar input[type=number]{width:56px}button{cursor:pointer;border:1px solid var(--line);border-radius:6px;
background:var(--card);color:var(--fg);padding:3px 9px;font:inherit}button:hover{border-color:var(--acc)}
td.act{white-space:nowrap}tr.done{opacity:.5}#msg{color:var(--mut)}.hint{color:var(--mut);font-size:12px}
#recent{display:flex;flex-wrap:wrap;gap:12px;font-size:12px;color:var(--mut);margin:-4px 0 6px}
"""

JS = """
const f=document.getElementById('filter');
function applyFilter(){const v=f.value.trim().toLowerCase();
document.querySelectorAll('tr[data-q]').forEach(r=>r.classList.toggle('hide',v!==''&&!r.dataset.q.includes(v)));}
f.addEventListener('input',applyFilter);
function sortTable(t,col,dir){
  const h=t.tHead.rows[0].cells[col];if(!h)return;const num=h.dataset.type==='num';
  const tb=t.tBodies[0];const more=tb.querySelector('tr.more');
  const val=r=>{const c=r.cells[col];const v=c?c.textContent.trim():'';
    if(v==='')return null;if(!num)return v;const n=parseFloat(v);return isNaN(n)?null:n;};
  const rows=[...tb.querySelectorAll('tr[data-q]')];
  rows.sort((a,b)=>{const x=val(a),y=val(b);if(x===y)return 0;if(x===null)return 1;if(y===null)return -1;
    return (x<y?-1:1)*dir;});
  rows.forEach(r=>tb.insertBefore(r,more));
  t.querySelectorAll('th.sort').forEach(c=>delete c.dataset.dir);h.dataset.dir=dir>0?'asc':'desc';
}
function resort(body){const s=body.dataset.sort;const t=body.querySelector('table');
  if(!s||!t)return;const [c,d]=s.split(':').map(Number);sortTable(t,c,d);}
document.addEventListener('click',e=>{
  const h=e.target.closest('th.sort');if(!h)return;const t=h.closest('table');
  const dir=h.dataset.dir==='desc'?1:-1;const body=t.closest('div.body');
  if(body)body.dataset.sort=h.cellIndex+':'+dir;
  const b=t.querySelector('button[data-section]');  // live page: load the whole section, then sort
  if(b&&typeof showAll==='function'){showAll(b);return;}
  sortTable(t,h.cellIndex,dir);
});
"""


LIVE_JS = """
const TOKEN=document.querySelector('meta[name=token]').content;
const msg=document.getElementById('msg');
const LABEL={applied:'Marked applied',skip:'Not interested',manual:'Manual only',ready:'Back to ready'};
function tfetch(url,opts,ms){  // a GET that gives up after `ms`, so one stuck request never freezes the live updates
  const c=new AbortController();const t=setTimeout(()=>c.abort(),ms||15000);
  return fetch(url,{...(opts||{}),signal:c.signal}).finally(()=>clearTimeout(t));}
async function post(body){
  const r=await fetch('/action',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':TOKEN},
    body:JSON.stringify(body)});
  let data={};try{data=await r.json();}catch(e){}
  if(!r.ok)throw new Error(data.error||('HTTP '+r.status));
  return data;
}
function rowsFor(key){return [...document.querySelectorAll('tr[data-key]')].filter(t=>t.dataset.key===key);}
function setDone(tr,label){
  const td=tr.querySelector('td.act');if(!td)return;
  if(!tr._orig)tr._orig=[...td.childNodes].map(n=>n.cloneNode(true));
  tr.classList.add('done');td.replaceChildren(document.createTextNode(label+' '));
  const a=document.createElement('a');a.href='#';a.textContent='Undo';
  a.addEventListener('click',e=>{e.preventDefault();undo(tr.dataset.key,label);});
  td.appendChild(a);
  const cb=tr.querySelector('input.pick');if(cb){cb.checked=false;cb.disabled=true;}
}
function setOpen(tr){
  const td=tr.querySelector('td.act');if(!td||!tr._orig)return;
  tr.classList.remove('done');td.replaceChildren(...tr._orig.map(n=>n.cloneNode(true)));tr._orig=null;bindAct(td);
  const cb=tr.querySelector('input.pick');if(cb){cb.disabled=false;}
}
function companyOf(key){const tr=rowsFor(key)[0];if(!tr)return key;  // first cell without a tick box
  const td=[...tr.cells].find(c=>!c.querySelector('input'));
  return td&&td.firstChild?td.firstChild.textContent.trim():key;}
const recent=[];  // the last actions, each with Undo; kept outside the redrawn sections
function drawRecent(){const box=document.getElementById('recent');if(!box)return;box.replaceChildren();
  recent.forEach(e=>{const s=document.createElement('span');s.className='rec';
    s.textContent=e.label+': '+e.company+' ';const a=document.createElement('a');a.href='#';a.textContent='Undo';
    a.addEventListener('click',ev=>{ev.preventDefault();undo(e.key,e.label);});s.appendChild(a);box.appendChild(s);});}
const GONE={applied:1,skip:1};  // actions that take a job out of every job table
async function act(key,a){  // the row changes at once; the Sheet write and the redraw follow within a second or two
  const company=companyOf(key);rowsFor(key).forEach(tr=>setDone(tr,LABEL[a]+' (saving)'));updPick();
  const slow=setTimeout(()=>{msg.textContent='Still saving '+company+': the Google Sheet is answering slowly '+
    '(its per-minute limit); this finishes by itself, no need to click again.';},5000);
  try{await post({action:a,job_key:key});clearTimeout(slow);msg.textContent='';
    if(GONE[a])rowsFor(key).forEach(tr=>tr.remove());else rowsFor(key).forEach(tr=>setDone(tr,LABEL[a]));
    updPick();
    const i=recent.findIndex(e=>e.key===key);if(i>=0)recent.splice(i,1);
    recent.unshift({key,label:LABEL[a],company});recent.splice(5);drawRecent();refreshLive();}
  catch(err){clearTimeout(slow);rowsFor(key).forEach(setOpen);updPick();msg.textContent='Not saved: '+err.message;}
}
async function undo(key,label){
  rowsFor(key).forEach(setOpen);updPick();
  try{await post({action:'undo',job_key:key});msg.textContent='Undone: '+label;
    const i=recent.findIndex(e=>e.key===key);if(i>=0)recent.splice(i,1);drawRecent();refreshLive();}
  catch(err){msg.textContent='Undo failed: '+err.message;}
}
function bindAct(td){td.querySelectorAll('button[data-act]').forEach(b=>b.addEventListener('click',()=>{
  const tr=td.closest('tr');act(tr.dataset.key,b.dataset.act);}));}
function picked(){return [...new Set([...document.querySelectorAll('input.pick:checked')].map(c=>c.value))];}
function tpicked(){return [...new Set([...document.querySelectorAll('input.tpick:checked')].map(c=>c.value))];}
function rpicked(){return [...new Set([...document.querySelectorAll('input.rpick:checked')].map(c=>c.value))];}
function updPick(){const n=picked().length;const b=document.getElementById('applySel');
  b.textContent='Apply to selected ('+n+')';b.disabled=n===0||n>10;
  const t=tpicked().length;const tb=document.getElementById('tailorSel');
  tb.textContent='Tailor selected ('+t+')';tb.disabled=t===0||t>25;
  const r=rpicked().length;const rb=document.getElementById('retailorSel');
  rb.textContent='Re-tailor selected ('+r+')';rb.disabled=r===0||r>25;}
function unpick(cls,keys){const ks=new Set(keys);  // untick the jobs a session was started for
  document.querySelectorAll('input.'+cls).forEach(c=>{if(ks.has(c.value))c.checked=false;});updPick();}
function bindPick(c){c.addEventListener('change',()=>{
  document.querySelectorAll('input.'+c.className).forEach(o=>{if(o.value===c.value)o.checked=c.checked;});updPick();});}
function wire(root){
  root.querySelectorAll('td.act').forEach(bindAct);
  root.querySelectorAll('input.pick,input.tpick,input.rpick').forEach(bindPick);
  root.querySelectorAll('button.showall').forEach(b=>b.addEventListener('click',()=>showAll(b)));
}
async function showAll(b){
  const body=b.closest('div.body');const chosen=new Set(picked().concat(tpicked(),rpicked()));
  b.disabled=true;b.textContent='Loading...';
  try{const r=await tfetch('/section?name='+encodeURIComponent(b.dataset.section),{},20000);
    if(!r.ok)throw new Error('HTTP '+r.status);
    body.innerHTML=await r.text();wire(body);resort(body);const det=body.closest('details');if(det)det.dataset.all='1';
    body.querySelectorAll('input.pick,input.tpick,input.rpick').forEach(c=>{if(chosen.has(c.value))c.checked=true;});
    applyFilter();updPick();}
  catch(err){b.disabled=false;b.textContent='Show all';msg.textContent='Could not load: '+err.message;}
}
async function loadAll(){for(const b of [...document.querySelectorAll('button.showall')])await showAll(b);}
f.addEventListener('input',()=>{if(f.value.trim())loadAll();});
document.getElementById('applySel').addEventListener('click',async()=>{
  const keys=picked();msg.textContent='Starting a session for '+keys.length+' job(s)...';
  try{await post({action:'apply',job_keys:keys,dry:document.getElementById('applyDry').checked});unpick('pick',keys);
    msg.textContent='Apply session for '+keys.length+' selected job(s) opened in a new terminal window.';}
  catch(err){msg.textContent='Could not start: '+err.message;}});
document.getElementById('tailorSel').addEventListener('click',async()=>{
  const keys=tpicked();msg.textContent='Starting a tailor session for '+keys.length+' job(s)...';
  try{await post({action:'tailor',job_keys:keys,dry:document.getElementById('applyDry').checked});unpick('tpick',keys);
    msg.textContent='Tailor session for '+keys.length+' job(s) opened in a new terminal window; they end as manual.';}
  catch(err){msg.textContent='Could not start: '+err.message;}});
document.getElementById('retailorSel').addEventListener('click',async()=>{
  const keys=rpicked();msg.textContent='Starting a re-tailor session for '+keys.length+' job(s)...';
  try{await post({action:'retailor',job_keys:keys,dry:document.getElementById('applyDry').checked});
    unpick('rpick',keys);
    msg.textContent='Re-tailor session for '+keys.length+' job(s) opened in a new terminal; they keep their status.';}
  catch(err){msg.textContent='Could not start: '+err.message;}});
function wireAccounts(root){root.querySelectorAll('td.wd button').forEach(b=>b.addEventListener('click',async()=>{
  const tr=b.closest('tr');tr.classList.add('done');b.disabled=true;b.textContent='Recorded';
  try{await post({action:'account_created',site:b.dataset.site});msg.textContent='';refreshLive();}
  catch(err){tr.classList.remove('done');b.disabled=false;b.textContent='Account created';
    msg.textContent='Not saved: '+err.message;}}));}
wire(document);wireAccounts(document);
// Live updates: redraw the tiles, accounts and sections in place (ticks, open sections, Show all, sorting and the
// filter are kept) after every action and whenever /version says the Sheet data changed.
let liveV=null,liveB=null,busy=false,again=false;
function codeReload(){  // the server restarted with new code: reload the page, keeping the ticks
  try{sessionStorage.setItem('ticks',JSON.stringify(picked().concat(tpicked(),rpicked())));}catch(e){}
  location.reload();}
try{const t=JSON.parse(sessionStorage.getItem('ticks')||'[]');sessionStorage.removeItem('ticks');
  const ks=new Set(t);if(ks.size){document.querySelectorAll('input.pick,input.tpick,input.rpick').forEach(c=>{
    if(ks.has(c.value)&&!c.disabled)c.checked=true;});updPick();}}catch(e){}
async function refreshLive(){
  if(busy){again=true;return;}busy=true;
  try{
    const r=await tfetch('/',{cache:'no-store'},20000);if(!r.ok)throw new Error('HTTP '+r.status);
    const doc=new DOMParser().parseFromString(await r.text(),'text/html');
    const top=doc.getElementById('liveTop'),cards=doc.getElementById('liveCards');if(!top||!cards)return;
    const ticks={};['pick','tpick','rpick'].forEach(c=>{ticks[c]=new Set(
      [...document.querySelectorAll('input.'+c+':checked')].map(x=>x.value));});
    const cur=[...document.querySelectorAll('#liveCards details')];
    const open=cur.map(d=>d.open);
    const sorts=cur.map(d=>{const b=d.querySelector('div.body');return b?b.dataset.sort||'':'';});
    const allIdx=cur.map((d,i)=>d.dataset.all==='1'?i:-1).filter(i=>i>=0);
    document.getElementById('liveTop').replaceChildren(...top.childNodes);
    document.getElementById('liveCards').replaceChildren(...cards.childNodes);
    const now=[...document.querySelectorAll('#liveCards details')];
    now.forEach((d,i)=>{if(i<open.length)d.open=open[i];const b=d.querySelector('div.body');
      if(b&&sorts[i])b.dataset.sort=sorts[i];});
    wire(document.getElementById('liveCards'));wireAccounts(document.getElementById('liveTop'));
    for(const i of allIdx){const b=now[i]&&now[i].querySelector('button.showall');if(b)await showAll(b);}
    now.forEach(d=>{const b=d.querySelector('div.body');if(b)resort(b);});
    Object.entries(ticks).forEach(([c,set])=>document.querySelectorAll('input.'+c).forEach(x=>{
      if(set.has(x.value)&&!x.disabled)x.checked=true;}));
    applyFilter();updPick();
  }catch(e){/* keep the current page; the next poll tries again */}
  finally{busy=false;if(again){again=false;refreshLive();}}
}
async function poll(){
  if(document.hidden)return;
  try{const r=await tfetch('/version',{cache:'no-store'},5000);const j=await r.json();
    const age=document.getElementById('age');if(age)age.textContent=j.age;
    if(liveB!==null&&j.build&&j.build!==liveB){codeReload();return;}if(j.build)liveB=j.build;
    if(liveV!==null&&j.v!==liveV)refreshLive();liveV=j.v;}catch(e){}
}
poll();setInterval(poll,4000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)poll();});
document.getElementById('refresh').addEventListener('click',()=>location.reload());
document.getElementById('clearSel').addEventListener('click',()=>{
  document.querySelectorAll('input.pick,input.tpick,input.rpick').forEach(c=>{c.checked=false;});updPick();});
document.getElementById('applyGo').addEventListener('click',async()=>{
  const n=parseInt(document.getElementById('applyN').value,10);msg.textContent='Starting...';
  try{await post({action:'apply',n:n,dry:document.getElementById('applyDry').checked});
    msg.textContent='Apply session opened in a new terminal window.';}
  catch(err){msg.textContent='Could not start: '+err.message;}});
document.getElementById('pauseBtn').addEventListener('click',async()=>{
  const b=document.getElementById('pauseBtn');const paused=b.dataset.paused==='1';
  try{const r=await post({action:paused?'resume':'pause',hours:paused?null:4});
    b.dataset.paused=r.paused?'1':'0';b.textContent=r.paused?'Resume scheduled runs':'Pause scheduled runs (4h)';
    document.getElementById('pauseState').textContent=r.state;}
  catch(err){msg.textContent='Failed: '+err.message;}});
"""


def render(d: dict, generated: datetime | None = None, token: str | None = None,
           data_age: str | None = None) -> str:
    """The page. With a `token` (serve mode) it carries action buttons and the apply control."""
    generated = generated or datetime.now().astimezone()
    live = token is not None
    c = section_counts(d)
    tiles = [("Hot", c["hot"]), ("Top fit", c["top_fit"]), ("Ready", c["ready"]),
             ("Manual / referral", c["referral_manual"]),
             ("Needs you", c["needs_you"]), ("Applied this week", c["applied_this_week"]),
             ("Applied total", c["applied"]), ("Rated backlog (new)", c["rated_backlog_new"])]
    tile_html = "".join(f'<div class="tile"><b>{n}</b><span>{esc(t)}</span></div>' for t, n in tiles)
    lim = LIVE_ROWS if live else None
    sections = [
        ("Hot: apply now", c["hot"], job_table(d["hot"], "job", live, lim, "hot"), True),
        ("Top fit: rated high, not hot", c["top_fit"], job_table(d["top_fit"], "job", live, lim, "top_fit"), True),
        ("Ready", c["ready"], job_table(d["ready"], "job", live, lim, "ready"), True),
        ("Referral &amp; manual", c["referral_manual"], job_table(d["manual"], "manual", live, lim, "manual"), True),
        ("Needs you", c["needs_you"], needs_html(d, live), True),
        ("Applied", c["applied"], applied_table(d), False),
        ("Rated, below the ready line (fit &gt;= 5, top 50)", c["rated_below_line"],
         job_table(d["below"], "job", live, lim, "below"), False),
        ("Outreach", c["outreach"], outreach_html(d["outreach"]), False),
    ]
    cards = "".join(
        f'<details{" open" if is_open else ""}><summary>{title}<span class="badge">{n}</span></summary>'
        f'<div class="body">{body}</div></details>' for title, n, body, is_open in sections)
    meta = bar = live_js = ""
    pause_state = pause.describe()
    paused = pause_state != "running"
    if live:
        meta = f'<meta name="token" content="{esc(token)}">'
        bar = ('<div class="bar"><button id="refresh">Refresh</button>'
               '<label>Jobs <input id="applyN" type="number" min="1" max="10" value="3"></label>'
               '<label><input id="applyDry" type="checkbox"> dry run</label>'
               '<button id="applyGo">Start apply session</button>'
               '<button id="applySel" disabled title="Tick ready or manual jobs (up to 10)">'
               'Apply to selected (0)</button>'
               '<button id="tailorSel" disabled title="Tick rated jobs in the below-the-line table (up to 25)">'
               'Tailor selected (0)</button>'
               '<button id="retailorSel" disabled title="Tick re-tailor on ready or manual jobs (up to 25)">'
               'Re-tailor selected (0)</button>'
               '<button id="clearSel" title="Untick every job (apply, tailor and re-tailor ticks)">'
               'Clear selection</button>'
               f'<button id="pauseBtn" data-paused="{"1" if paused else "0"}">'
               f'{"Resume scheduled runs" if paused else "Pause scheduled runs (4h)"}</button>'
               f'<span class="sub" id="pauseState">{esc(pause_state)}</span><span id="msg"></span></div>'
               '<div id="recent"></div>'
               + (f'<div class="hint">Sheet data from <span id="age">{esc(data_age)}</span> (re-read every '
                  f'{CACHE_REFRESH_SECONDS} s; this page updates by itself) · '
                  '<a href="/?reload=1">Reload from the Sheet now</a></div>'
                  if data_age else "") +
               '<div class="hint">Start apply session takes the top N ready jobs; Apply to selected takes the ticked '
               'ones. Both open a terminal where you approve each submit. "Manual only" keeps a job for you to apply '
               'by hand (apply sessions skip it). "Mark applied" is only for applications you did by hand. '
               'Tailor selected builds resumes for the ticked rated jobs (no resume yet) in a new terminal; each ends '
               'as manual, so you apply by hand and apply sessions skip it. Re-tailor selected rebuilds the resumes '
               'of the ready or manual jobs ticked "re-tailor"; each keeps its status.</div>')
        live_js = f"<script>{LIVE_JS}</script>"
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>JobBot dashboard</title>'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">{meta}'
            f'<style>{CSS}</style></head><body>'
            f'<h1>JobBot dashboard</h1><div class="sub">Generated {esc(generated.strftime("%Y-%m-%d %H:%M"))}'
            f' · scheduled runs: {esc(pause_state)}</div>'
            f'{bar}<div id="liveTop"><div class="tiles">{tile_html}</div>'
            f'{blocked_html(d.get("submit_blocked", []))}'
            f'{accounts_html(d.get("accounts_needed", []), live)}</div>'
            f'<input id="filter" type="search" placeholder="Filter by company or title" autocomplete="off">'
            f'<div id="liveCards">{cards}</div><script>{JS}</script>{live_js}</body></html>')


# ── serve mode ───────────────────────────────────────────────────────────────

SAFE_KEY = re.compile(r"[A-Za-z0-9:._\-/%?=~+]{1,300}")  # url: keys carry / % ? = ~ +


class ActionError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class CachedWorksheet:
    """A worksheet whose reads come from the SheetCache; writes go to the Sheet and patch the cache."""

    def __init__(self, cache: SheetCache, ws):
        self._cache = cache
        self._ws = ws
        self.title = ws.title

    def get_all_values(self):
        return self._cache.values(self.title)

    def batch_update(self, updates, **kw):
        self._ws.batch_update(updates, **kw)
        self._cache.patch(self.title, updates)

    def __getattr__(self, name):
        return getattr(self._ws, name)


_A1 = re.compile(r"([A-Z]+)(\d+)")


def archived_applied_dates_from(wss) -> list[str]:
    """applied_at of every applied row in the Archive tab: applied rows move there after q.ARCHIVE_DAYS and must
    still count. Reads only its header and two columns; [] when there is no Archive tab or the read fails."""
    ws = next((w for w in wss if getattr(w, "title", "") == "Archive"), None)
    if ws is None:
        return []
    try:
        if hasattr(ws, "row_values") and hasattr(ws, "col_values"):
            hdr = [str(h).strip() for h in ws.row_values(1)]
            if "status" not in hdr or "applied_at" not in hdr:
                return []
            sts = ws.col_values(hdr.index("status") + 1)[1:]
            ats = ws.col_values(hdr.index("applied_at") + 1)[1:]
        else:  # test fakes
            allv = ws.get_all_values()
            hdr = [str(h).strip() for h in (allv[0] if allv else [])]
            if "status" not in hdr or "applied_at" not in hdr:
                return []
            i, j = hdr.index("status"), hdr.index("applied_at")
            sts = [r[i] if i < len(r) else "" for r in allv[1:]]
            ats = [r[j] if j < len(r) else "" for r in allv[1:]]
    except Exception as exc:  # noqa: BLE001 - the count is a nicety; never break the page for it
        print(f"archive read failed: {exc}", flush=True)
        return []
    ats = list(ats) + [""] * max(0, len(sts) - len(ats))
    return [str(a) for s, a in zip(sts, ats, strict=False) if str(s).strip().lower() == "applied"]


def archived_applied(sh) -> list[str]:
    """The live cache keeps its own copy; anything else (the static page) reads the Archive tab once."""
    fn = getattr(sh, "archived_applied_at", None)
    if callable(fn):
        return fn()
    return archived_applied_dates_from(sh.worksheets())


class SheetCache:
    """Jobs/Questions/Outreach values held in memory for the live dashboard. Reads cost nothing; a full reload
    (one batch read) runs in the background every CACHE_REFRESH_SECONDS and on "Reload from the Sheet now".
    Before a button changes a row, `refresh_row` re-reads that one row, so a stale cache never decides a write."""

    def __init__(self, sh):
        self.sh = sh
        self.lock = threading.RLock()
        self._wss = None
        self._vals: dict[str, list[list[str]]] = {}
        self._reloading = False
        self._pending: list[tuple[str, list]] = []
        self.loaded_at: datetime | None = None
        self._wss_at = 0.0  # time.monotonic() of the last tab-list read
        self._archive: list[str] = []  # applied_at of the applied rows in the Archive tab
        self._archive_at = 0.0
        self.version = 0  # bumped whenever the cached values change (reload, a write, a re-read row): the page redraws

    def _fetch(self, wss) -> dict[str, list[list[str]]]:
        titles = [w.title for w in wss if w.title in CACHE_TABS]
        batch = getattr(self.sh, "values_batch_get", None)
        if callable(batch) and titles:
            resp = batch([f"'{t}'" for t in titles])
            ranges = resp.get("valueRanges", [])
            return {t: [list(map(str, r)) for r in vr.get("values", [])] for t, vr in zip(titles, ranges, strict=True)}
        return {w.title: [list(r) for r in w.get_all_values()] for w in wss if w.title in CACHE_TABS}

    def reload(self, full: bool = False) -> None:
        """One batch read of the cached tabs. The tab list is re-read only every TABS_REFRESH_SECONDS (or `full`,
        or after a failed read), so a background reload costs one Sheet read, not two: the per-minute read quota is
        shared with apply sessions and rating runs, and running out makes every button wait for the retry backoff."""
        with self.lock:
            self._reloading = True
            self._pending = []
        tabs_fresh = (self._wss is not None and not full
                      and time.monotonic() - self._wss_at < TABS_REFRESH_SECONDS)
        try:
            wss = self._wss if tabs_fresh else self.sh.worksheets()
            try:
                vals = self._fetch(wss)
            except Exception:
                if not tabs_fresh:
                    raise
                wss = self.sh.worksheets()  # a tab was renamed or added: read the list again and retry once
                tabs_fresh = False
                vals = self._fetch(wss)
        finally:
            with self.lock:
                self._reloading = False
        if full or time.monotonic() - self._archive_at >= ARCHIVE_REFRESH_SECONDS:
            self._archive = archived_applied_dates_from(wss)
            self._archive_at = time.monotonic()
        with self.lock:
            before = self._vals
            if not tabs_fresh:
                self._wss_at = time.monotonic()
            self._wss, self._vals = wss, vals
            for title, updates in self._pending:  # writes made while the reload was reading
                self._apply(title, updates)
            self._pending = []
            self.loaded_at = datetime.now().astimezone()
            if self._vals != before:
                self.version += 1

    def _ensure(self) -> None:
        if self._wss is None:
            self.reload()

    def archived_applied_at(self) -> list[str]:
        """applied_at of the applied rows already moved to the Archive tab (re-read every ARCHIVE_REFRESH_SECONDS)."""
        return list(self._archive)

    def worksheets(self):
        self._ensure()
        return [CachedWorksheet(self, w) if w.title in CACHE_TABS else w for w in self._wss]

    def values(self, title: str) -> list[list[str]]:
        self._ensure()
        with self.lock:
            return [list(r) for r in self._vals.get(title, [])]

    def _apply(self, title: str, updates) -> None:
        grid = self._vals.setdefault(title, [])
        for u in updates:
            m = _A1.fullmatch(str(u.get("range", "")))
            if not m:
                continue
            col = 0
            for ch in m.group(1):
                col = col * 26 + ord(ch) - 64
            r = int(m.group(2))
            while len(grid) < r:
                grid.append([])
            row = grid[r - 1]
            while len(row) < col:
                row.append("")
            row[col - 1] = str(u["values"][0][0])

    def patch(self, title: str, updates) -> None:
        with self.lock:
            self._apply(title, updates)
            self.version += 1
            if self._reloading:
                self._pending.append((title, list(updates)))

    def refresh_row(self, title: str, n: int, job_key: str) -> bool:
        """Re-reads row `n` from the Sheet into the cache. False when that row no longer holds `job_key`."""
        self._ensure()
        ws = next((w for w in self._wss if w.title == title), None)
        if ws is None:
            return False
        if hasattr(ws, "row_values"):
            live = [str(v) for v in ws.row_values(n)]
        else:  # test fakes
            allv = ws.get_all_values()
            live = list(allv[n - 1]) if n <= len(allv) else []
        with self.lock:
            grid = self._vals.setdefault(title, [])
            header = [str(h).strip() for h in (grid[0] if grid else [])]
            if "job_key" not in header:
                return False
            i = header.index("job_key")
            if (live[i] if i < len(live) else "") != job_key:
                return False
            while len(grid) < n:
                grid.append([])
            if grid[n - 1] != live:
                grid[n - 1] = live
                self.version += 1
            return True

    def age_label(self) -> str:
        return self.loaded_at.strftime("%H:%M:%S") if self.loaded_at else "not loaded"

    def stale(self, seconds: float) -> bool:
        return self.loaded_at is None or (datetime.now().astimezone() - self.loaded_at).total_seconds() > seconds


def _is_windows() -> bool:
    return sys.platform == "win32"


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


class DashboardState:
    """Everything the request handler needs; one per server process."""

    def __init__(self, sh, token: str | None = None, log_path: Path = ACTION_LOG, root: Path = ROOT):
        self.cache = sh if isinstance(sh, SheetCache) else SheetCache(sh)
        self.sh = self.cache  # every read below comes from the cache; writes go through to the Sheet
        self.token = token or secrets.token_urlsafe(32)
        self.log_path = Path(log_path)
        self.root = Path(root)
        self.lock = threading.Lock()
        self.apply_proc = None  # Popen of the last launched apply session
        self.tailor_proc = None  # Popen of the last launched tailor session

    # -- log --
    def log(self, entry: dict) -> None:
        entry = {"time": q.iso(q.now()), **entry}
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def note_slow(self, body: dict, seconds: float) -> None:
        """A button that took longer than SLOW_ACTION_SECONDS: one line in logs/dashboard_slow.jsonl and the console
        (kept apart from the action log, which Undo reads)."""
        if seconds < SLOW_ACTION_SECONDS:
            return
        entry = {"time": q.iso(q.now()), "action": body.get("action"), "job_key": body.get("job_key"),
                 "seconds": round(seconds, 1)}
        print(f"slow action: {entry}", flush=True)
        try:
            path = self.log_path.parent / SLOW_LOG.name
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError:
            pass

    def last_entry(self, job_key: str) -> dict | None:
        if not self.log_path.exists():
            return None
        found = None
        for line in self.log_path.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("job_key") == job_key:
                found = e
        return found

    # -- actions --
    def handle(self, body: dict) -> dict:
        action = body.get("action")
        if action in ("applied", "skip", "manual", "ready", "undo"):
            key = body.get("job_key")
            if not isinstance(key, str) or not key.strip():
                raise ActionError(400, "job_key is required")
            with self.lock:
                self._fresh_row(key.strip())
                return getattr(self, f"_do_{action}")(key.strip())
        if action in ("account_created", "workday_account"):
            with self.lock:
                return self._do_account_created(body.get("site") or body.get("tenant"))
        if action == "apply":
            if "job_keys" in body:
                return self._do_apply_selected(body.get("job_keys"), body.get("dry", False))
            return self._do_apply(body.get("n"), body.get("dry", False))
        if action in ("tailor", "retailor"):
            return self._do_tailor_selected(body.get("job_keys"), body.get("dry", False), force=action == "retailor")
        if action == "pause":
            hours = body.get("hours")
            bad = isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours <= 72
            if hours is not None and bad:
                raise ActionError(400, "hours must be a number from 0 to 72")
            pause.pause_on(hours)
            self.log({"action": "pause", "job_key": None, "hours": hours})
            return {"paused": True, "state": pause.describe()}
        if action == "resume":
            pause.pause_off()
            self.log({"action": "resume", "job_key": None})
            return {"paused": False, "state": pause.describe()}
        raise ActionError(400, f"unknown action {action!r}")

    def _fresh_row(self, key: str) -> None:
        """Re-reads this job's row from the Sheet before a write; reloads everything if the row moved."""
        row = next((r for r in q.need_tab(self.sh, "Jobs").rows if r["job_key"] == key), None)
        if row is None or not self.cache.refresh_row("Jobs", row["_row"], key):
            self.cache.reload()

    def _queue_call(self, fn, *args) -> dict:
        try:
            return fn(self.sh, *args, False)
        except LookupError as exc:
            raise ActionError(404, str(exc)) from exc
        except ValueError as exc:
            raise ActionError(409, str(exc)) from exc

    def _do_applied(self, key: str) -> dict:
        res = self._queue_call(q.mark_manual_applied, key)
        self.log({"action": "applied", "job_key": key, "prior": res["prior"], "after_status": "applied"})
        return {"ok": True, "job_key": key, "status": "applied"}

    def _do_skip(self, key: str) -> dict:
        res = self._queue_call(q.mark_not_interested, key)
        self.log({"action": "skip", "job_key": key, "prior": res["prior"], "after_status": "skip"})
        return {"ok": True, "job_key": key, "status": "skip"}

    def _do_manual(self, key: str) -> dict:
        res = self._queue_call(q.mark_manual_only, key)
        self.log({"action": "manual", "job_key": key, "prior": res["prior"], "after_status": "manual"})
        return {"ok": True, "job_key": key, "status": "manual"}

    def _do_ready(self, key: str) -> dict:
        res = self._queue_call(q.mark_back_to_ready, key)
        self.log({"action": "ready", "job_key": key, "prior": res["prior"], "after_status": "ready"})
        return {"ok": True, "job_key": key, "status": "ready"}

    def _do_undo(self, key: str) -> dict:
        entry = self.last_entry(key)
        undoable = ("applied", "skip", "manual", "ready")
        if not entry or entry.get("action") not in undoable or not isinstance(entry.get("prior"), dict):
            raise ActionError(409, "nothing to undo for this row (only dashboard actions can be undone)")
        jobs = q.need_tab(self.sh, "Jobs")
        row = next((r for r in jobs.rows if r["job_key"] == key), None)
        if row is None:
            raise ActionError(404, f"job_key {key} not found")
        if str(row.get("status", "")).strip().lower() != entry.get("after_status"):
            raise ActionError(409, "the row changed since that action; not undoing")
        res = self._queue_call(q.restore_row, key, entry["prior"])
        self.log({"action": "undo", "job_key": key, "prior": res["prior"], "restored": entry["prior"]})
        return {"ok": True, "job_key": key, "status": res["status"]}

    def _do_account_created(self, site) -> dict:
        """Records that the user created the account (same as `apply_tools account SITE --created`)."""
        if not isinstance(site, str) or not site.strip():
            raise ActionError(400, "site is required")
        site = site.strip().lower()
        work = self.root / "work"
        needed = {t["site"] for t in accounts_needed(q.need_tab(self.sh, "Jobs").rows, work)}
        if site not in needed:
            raise ActionError(409, f"{site} is not in the current accounts-needed list")
        _, text = apply_tools.cmd_account(work, site, True, False)
        self.log({"action": "account_created", "job_key": None, "site": site})
        return {"ok": True, "site": site, "tenant": site, "result": text}

    def _do_apply(self, n, dry) -> dict:
        if isinstance(n, str) and n.strip().isdigit():
            n = int(n.strip())
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 10:
            raise ActionError(400, "n must be an integer from 1 to 10")
        return self._launch(n, dry, [])

    def _do_apply_selected(self, keys, dry) -> dict:
        """An apply session for exactly these ready or manual rows (the session claims each by job_key, in this order;
        a manual row goes back to manual if it is released)."""
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k.strip() for k in keys):
            raise ActionError(400, "job_keys must be a non-empty list of job keys")
        keys = list(dict.fromkeys(k.strip() for k in keys))
        if len(keys) > 10:
            raise ActionError(400, "select at most 10 jobs")
        if any(not SAFE_KEY.fullmatch(k) for k in keys):
            raise ActionError(400, "job_keys contain unexpected characters")
        with self.lock:
            for k in keys:
                self._fresh_row(k)
        rows = {r["job_key"]: r for r in q.need_tab(self.sh, "Jobs").rows}
        for k in keys:
            if k not in rows:
                raise ActionError(404, f"job_key {k} not found")
            status = str(rows[k].get("status", "")).strip().lower()
            if q.is_indeed_url(rows[k].get("url")):
                raise ActionError(409, f"{rows[k].get('company', k)}: the link is still the Indeed listing (no company "
                                       "application page yet); apply by hand")
            if not pickable(rows[k]):
                raise ActionError(409, f"{k} is {status!r}; only ready rows and manual rows (not referral companies) "
                                       "can be applied to")
        return self._launch(len(keys), dry, keys)

    @staticmethod
    def _running(proc) -> bool:
        return proc is not None and getattr(proc, "poll", None) is not None and proc.poll() is None

    def _do_tailor_selected(self, keys, dry, force: bool = False) -> dict:
        """A tailor session (`/retailor`) for exactly these rated rows with no resume yet; each ends `manual`.
        `force` (Re-tailor selected): ready/manual rows that have a resume; each keeps its status."""
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k.strip() for k in keys):
            raise ActionError(400, "job_keys must be a non-empty list of job keys")
        keys = list(dict.fromkeys(k.strip() for k in keys))
        if len(keys) > 25:
            raise ActionError(400, "select at most 25 jobs")
        if any(not SAFE_KEY.fullmatch(k) for k in keys):
            raise ActionError(400, "job_keys contain unexpected characters")
        if isinstance(dry, str):
            dry = dry.strip().lower() in ("1", "true", "on", "yes")
        if not isinstance(dry, bool):
            raise ActionError(400, "dry must be true or false")
        with self.lock:
            for k in keys:
                self._fresh_row(k)
        rows = {r["job_key"]: r for r in q.need_tab(self.sh, "Jobs").rows}
        for k in keys:
            if k not in rows:
                raise ActionError(404, f"job_key {k} not found")
            status = str(rows[k].get("status", "")).strip().lower()
            if force and not retailorable(rows[k]):
                raise ActionError(409, f"{k} is {status!r} or has no resume; only ready or manual rows with a resume "
                                       "can be re-tailored")
            if not force and not tailorable(rows[k]):
                raise ActionError(409, f"{k} is {status!r} or already has a resume; only rated rows with no resume "
                                       "can be tailored here")
        if not _is_windows():
            raise ActionError(501, "starting a tailor session is only supported on Windows")
        if runlock.lock_is_live():
            raise ActionError(409, "a rating or contacts run is active right now; try again when it has finished")
        claude = shutil.which("claude")
        if not claude:
            raise ActionError(500, "claude was not found on PATH")
        script = self.root / "scripts" / "tailor_session.ps1"
        command = (f"& {_ps_quote(str(script))} -Job {_ps_quote(','.join(keys))}"
                   f" -ClaudePath {_ps_quote(claude)}" + (" -Force" if force else "") + (" -Dry" if dry else ""))
        args = [shutil.which("powershell") or "powershell.exe", "-ExecutionPolicy", "Bypass", "-Command", command]
        flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10)
        with self.lock:  # check and start together: a double click must not start two sessions
            if self._running(self.tailor_proc):
                raise ActionError(409, "a tailor session started from this dashboard is still running; finish it first")
            if self._running(self.apply_proc):
                raise ActionError(409, "an apply session started from this dashboard is still running; "
                                       "it may re-tailor too, so wait for it")
            self.tailor_proc = subprocess.Popen(args, cwd=str(self.root), creationflags=flags)  # noqa: S603
        self.log({"action": "retailor" if force else "tailor", "job_key": None, "dry": dry, "job_keys": keys})
        return {"started": True}

    def _launch(self, n: int, dry, keys: list[str]) -> dict:
        if isinstance(dry, str):
            dry = dry.strip().lower() in ("1", "true", "on", "yes")
        if not isinstance(dry, bool):
            raise ActionError(400, "dry must be true or false")
        if not _is_windows():
            raise ActionError(501, "starting an apply session is only supported on Windows")
        if pause.state()[0]:
            raise ActionError(409, f"JobBot is {pause.describe()}; resume it before starting an apply session")
        if runlock.lock_is_live():
            raise ActionError(409, "a rating or contacts run is active right now; try again when it has finished")
        claude = shutil.which("claude")
        if not claude:
            raise ActionError(500, "claude was not found on PATH")
        # always the supervised mode (every click, including Submit, asks first); -Unattended is terminal-only
        script = self.root / "scripts" / "apply_session.ps1"
        command = (f"& {_ps_quote(str(script))} -N {n}"
                   + (f" -Job {_ps_quote(','.join(keys))}" if keys else "")
                   + f" -ClaudePath {_ps_quote(claude)}" + (" -Dry" if dry else ""))
        args = [shutil.which("powershell") or "powershell.exe", "-ExecutionPolicy", "Bypass",
                "-Command", command]
        flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10)
        with self.lock:  # check and start together: a double click must not start two sessions
            proc = self.apply_proc
            if proc is not None and getattr(proc, "poll", None) and proc.poll() is None:
                raise ActionError(409, "an apply session started from this dashboard is still running; finish it first")
            if self._running(self.tailor_proc):
                raise ActionError(409, "a tailor session started from this dashboard is still running; finish it first")
            self.apply_proc = subprocess.Popen(args, cwd=str(self.root), creationflags=flags)  # noqa: S603 - fixed list
        self.log({"action": "apply", "job_key": None, "n": n, "dry": dry, **({"job_keys": keys} if keys else {})})
        return {"started": True}


class Handler(BaseHTTPRequestHandler):
    server_version = "JobBotDashboard"
    protocol_version = "HTTP/1.0"

    @property
    def state(self) -> DashboardState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    def _origins(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj: dict) -> None:
        self._send(status, json.dumps(obj).encode("utf-8"), "application/json")

    def _host_ok(self) -> bool:
        return (self.headers.get("Host") or "").strip().lower() in self._origins()

    def do_GET(self):  # noqa: N802
        if not self._host_ok():
            return self._json(403, {"error": "bad Host header"})
        path, _, query = self.path.partition("?")
        params = dict(p.partition("=")[::2] for p in query.split("&") if p)
        if path == "/doc":
            return self._doc(unquote(params.get("f", "")))
        if path == "/version":  # polled by the page: cheap, never reads the Sheet
            st = self.state
            return self._json(200, {"v": st.cache.version, "age": st.cache.age_label(), "build": BUILD_ID})
        if path not in ("/", "/index.html", "/section"):
            return self._json(404, {"error": "not found"})
        st = self.state
        try:
            if params.get("reload") == "1":
                st.cache.reload(full=True)
            elif st.cache.stale(CACHE_REFRESH_SECONDS * 3):
                st.cache.reload()
            d = collect(st.sh, work=st.root / "work")
            if path == "/section":
                if params.get("name") not in LIVE_SECTIONS:
                    return self._json(404, {"error": "unknown section"})
                return self._send(200, section_html(d, params["name"]).encode("utf-8"), "text/html; charset=utf-8")
            page = render(d, token=st.token, data_age=st.cache.age_label())
        except q.SheetNotSetUp:
            return self._send(200, not_set_up_page().encode("utf-8"), "text/html; charset=utf-8")
        except Exception as exc:  # noqa: BLE001 - show the failure instead of a dropped connection
            return self._send(500, f"Could not read the Sheet: {esc(exc)}".encode(), "text/plain; charset=utf-8")
        self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")

    def _doc(self, rel: str):
        """Serves one resume PDF or cover-letter text (path relative to the repo; anything else is 404)."""
        root = self.state.root
        p = doc_path(root / rel, root) if rel and not Path(rel).is_absolute() else None
        if p is None:
            return self._json(404, {"error": "no such document"})
        try:
            body = p.read_bytes()
        except OSError:
            return self._json(404, {"error": "no such document"})
        return self._send(200, body, DOC_TYPES[p.suffix.lower()])

    def do_POST(self):  # noqa: N802
        if not self._host_ok():
            return self._json(403, {"error": "bad Host header"})
        origin = self.headers.get("Origin")
        if origin is not None and origin.strip().lower() not in {f"http://{o}" for o in self._origins()}:
            return self._json(403, {"error": "bad Origin"})
        if self.path.split("?", 1)[0] != "/action":
            return self._json(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            return self._json(400, {"error": "bad body size"})
        raw = self.rfile.read(length).decode("utf-8", "replace")
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        try:
            if ctype == "application/json":
                body = json.loads(raw or "{}")
            else:
                from urllib.parse import parse_qs

                body = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
        except ValueError:
            return self._json(400, {"error": "unreadable body"})
        if not isinstance(body, dict):
            return self._json(400, {"error": "body must be an object"})
        token = str(self.headers.get("X-Dashboard-Token") or body.get("token") or "")
        if not hmac.compare_digest(token.encode(), self.state.token.encode()):
            return self._json(403, {"error": "bad or missing token"})
        t0 = time.monotonic()
        try:
            self._json(200, self.state.handle(body))
        except ActionError as exc:
            self._json(exc.status, {"error": exc.message})
        except Exception as exc:  # noqa: BLE001 - e.g. a Sheet API failure
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
        finally:
            self.state.note_slow(body, time.monotonic() - t0)


def code_fingerprint(root: Path = ROOT) -> str:
    """Changes whenever a watched code file is saved, added or removed."""
    files = sorted({f for g in WATCH_GLOBS for f in root.glob(g) if f.is_file()})
    stamp = 0
    for f in files:
        try:
            stamp = max(stamp, f.stat().st_mtime_ns)
        except OSError:
            continue
    return f"{len(files)}-{stamp}"


BUILD_ID = code_fingerprint()  # the code this process loaded; the page reloads itself when /version shows another


class _Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second server bind a port that is still in use, and an old dashboard would then
    # keep answering some requests; there the bind must fail instead (a closed port is free again at once anyway).
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True

    def handle_error(self, request, client_address):
        # The page or the supervisor gave up on a request (a timeout, a closed tab): nothing went wrong here.
        if isinstance(sys.exc_info()[1], (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def make_server(sh, port: int = DEFAULT_PORT, token: str | None = None, log_path: Path = ACTION_LOG,
                root: Path = ROOT, strict_port: bool = False) -> ThreadingHTTPServer:
    """A server bound to 127.0.0.1; falls back to a free port when `port` is taken, unless `strict_port` (a restart
    under the supervisor waits up to 10 s for its old port so open pages keep their address)."""
    server = None
    for _ in range(20 if strict_port else 1):
        try:
            server = _Server(("127.0.0.1", port), Handler)
            break
        except OSError:
            if strict_port:
                time.sleep(0.5)
    if server is None:
        if strict_port:
            raise OSError(f"port {port} is still in use")
        server = _Server(("127.0.0.1", 0), Handler)
    server.state = DashboardState(sh, token, log_path, root)  # type: ignore[attr-defined]
    return server


def _refresher(cache: SheetCache, stop: threading.Event) -> None:
    while not stop.wait(CACHE_REFRESH_SECONDS):
        try:
            cache.reload()
        except Exception as exc:  # noqa: BLE001 - keep serving the last good copy
            print(f"background reload failed: {exc}", flush=True)


def serve(sh, port: int = DEFAULT_PORT, open_browser: bool = True) -> int:
    child = os.environ.get(CHILD_ENV) == "1"
    cache = sh if isinstance(sh, SheetCache) else SheetCache(sh)
    cache.reload()  # before the port opens: the first page load is instant and no request waits on the Sheet
    server = make_server(cache, port, token=os.environ.get(TOKEN_ENV) or None, strict_port=child)
    state = server.state  # type: ignore[attr-defined]
    stop = threading.Event()
    threading.Thread(target=_refresher, args=(state.cache, stop), daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"dashboard at {url}" + ("" if child else " (Ctrl+C to stop)"), flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
    return 0


def _wait_up(port: int, seconds: float = 30.0) -> bool:
    import urllib.request

    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/version", timeout=2):  # noqa: S310 - localhost
                return True
        except OSError:
            time.sleep(0.5)
    return False


def _stop(proc) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def supervise(port: int = DEFAULT_PORT, open_browser: bool = True, root: Path = ROOT, spawn=None,
              fingerprint=None, sleep=time.sleep, cycles: int | None = None) -> int:
    """`serve`: runs the dashboard in a child process and restarts it about a second after a watched code file
    changes (WATCH_GLOBS), so code edits never need a manual restart. Same port and token across restarts; the page
    notices the new code through /version and reloads itself. A child that crashes (say a half-saved file) is
    started again on the next change. `--no-reload` serves in this process instead."""
    token = secrets.token_urlsafe(32)
    fingerprint = fingerprint or (lambda: code_fingerprint(root))

    def start():
        env = {**os.environ, CHILD_ENV: "1", TOKEN_ENV: token}
        args = [sys.executable, "-m", "scripts.dashboard", "serve", "--port", str(port), "--no-open"]
        return subprocess.Popen(args, cwd=str(root), env=env)  # noqa: S603

    spawn = spawn or start
    seen = fingerprint()
    proc = spawn()
    print(f"watching code for changes: the dashboard restarts by itself (port {port}; Ctrl+C to stop)", flush=True)
    if open_browser and _wait_up(port):
        webbrowser.open(f"http://127.0.0.1:{port}/")
    reported = False
    n = 0
    try:
        while cycles is None or n < cycles:
            n += 1
            sleep(WATCH_SECONDS)
            now = fingerprint()
            if now != seen:
                sleep(0.5)  # let a multi-file save finish
                seen = fingerprint()
                print("code changed: restarting the dashboard", flush=True)
                _stop(proc)
                proc = spawn()
                reported = False
            elif proc.poll() is not None and not reported:
                print(f"the dashboard stopped (exit {proc.returncode}); it starts again on the next code change, "
                      "or press Ctrl+C and run serve again", flush=True)
                reported = True
    except KeyboardInterrupt:
        pass
    finally:
        _stop(proc)
    return 0


def build_serve_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="scripts.dashboard serve", description="live dashboard with action buttons")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--no-open", action="store_true", help="do not open the browser")
    p.add_argument("--no-reload", action="store_true", help="serve in this process; do not restart on code changes")
    return p


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="scripts.dashboard", description=__doc__.splitlines()[0])
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    p.add_argument("--dry-run", action="store_true", help="print section counts; write nothing")
    p.add_argument("--open", action="store_true", help="open the page after writing")
    return p


def not_set_up_page() -> str:
    return ("<!doctype html><meta charset=utf-8><title>JobBot dashboard</title>"
            "<body style='font-family:sans-serif;max-width:40em;margin:3em auto'><h1>Sheet not set up yet</h1>"
            f"<p>{esc(q.NOT_SET_UP_MESSAGE)}</p></body>")


def run(args, sh) -> int:
    try:
        data = collect(sh)
    except q.SheetNotSetUp as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        if not args.dry_run:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(not_set_up_page(), encoding="utf-8")
        return 2
    counts = section_counts(data)
    if args.dry_run:
        print("[dry-run] " + ", ".join(f"{k}={v}" for k, v in counts.items()))
        return 0
    page = render(data)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(page, encoding="utf-8")
    print(f"wrote {args.out} (" + ", ".join(f"{k}={v}" for k, v in counts.items()) + ")")
    if args.open:
        if hasattr(os, "startfile"):
            os.startfile(args.out)  # type: ignore[attr-defined]
        else:
            webbrowser.open(args.out.resolve().as_uri())
    return 0


def main(argv: list[str] | None = None, sh=None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    argv = sys.argv[1:] if argv is None else argv
    serving = bool(argv) and argv[0] == "serve"
    args = build_serve_parser().parse_args(argv[1:]) if serving else build_parser().parse_args(argv)
    if serving and sh is None and not args.no_reload and os.environ.get(CHILD_ENV) != "1":
        return supervise(args.port, not args.no_open)
    if sh is None:
        from jobbot import config
        from jobbot.sinks.sheet import open_sheet

        config.load_env()
        sh = open_sheet()
    if serving:
        return serve(sh, args.port, not args.no_open)
    return run(args, sh)


if __name__ == "__main__":
    sys.exit(main())
