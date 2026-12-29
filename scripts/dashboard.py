"""Local dashboard: one self-contained, read-only HTML page (work/dashboard.html).

    python -m scripts.dashboard [--out PATH] [--dry-run] [--open]

Reads the Sheet only and never writes to it. The run scripts regenerate it after each run. The hosted web app (web/)
and the laptop agent (scripts/agent.py) do the actions; the live local server that used to live here was retired.
Every Sheet-derived string is escaped (postings are untrusted) and only http(s) URLs become links.
"""

from __future__ import annotations

import argparse
import html
import os
import re
import sys
import webbrowser
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from jobbot import jobqueue as q
from jobbot.store import Stores, backend_for, get_stores
from jobbot.store.sheet import SheetQuestions
from scripts import apply_tools, pause

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "work" / "dashboard.html"
NOTE_CHARS = 400  # notes show two lines (CSS clamp); a click shows the rest
BELOW_LINE_TOP = 50
BELOW_LINE_MIN_FIT = 5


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


def _question_dicts(items) -> list[dict]:
    """Store Questions as the row dicts the page renders."""
    return [{"asked_at": i.asked_at, "job_key": i.job_key, "company": i.company, "question": i.question,
             "field_type": i.field_type, "options": i.options, "answer": i.answer,
             "copied_to_bank": "TRUE" if i.copied_to_bank else "FALSE"} for i in items]


def collect(sh, today: date | None = None, work: Path | None = None, top_fit_min: float | None = None,
            stores: Stores | None = None) -> dict:
    """Groups Sheet rows into the dashboard sections. Read-only. Open questions come from the Questions tab (through
    `sh`, so a cached Sheet costs no read) unless the questions store is on another backend: then from `stores`."""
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
    if stores is not None and not isinstance(stores.questions, SheetQuestions) or (
            stores is None and backend_for("questions") != "sheet"):
        stores = stores or get_stores(sh=sh)
        questions = [r for r in _question_dicts(stores.questions.all()) if r["question"].strip()
                     and not r["answer"].strip()]
    else:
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

    shown = {r.get("job_key") for r in hot + top}  # Ready / Manual list only the jobs not already in Hot or Top fit
    return {
        "hot": ordered(hot), "top_fit": sorted(top, key=lambda r: -_num(r, "priority")),
        "ready": ordered(ready), "manual": ordered(manual),
        "ready_other": ordered([r for r in ready if r.get("job_key") not in shown]),
        "manual_other": ordered([r for r in manual if r.get("job_key") not in shown]),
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
            "ready_other": len(d.get("ready_other", d["ready"])),
            "manual_other": len(d.get("manual_other", d["manual"])),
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


_TOKEN = re.compile(r"[a-z][a-z0-9_]*=\S*")  # machine notes such as variant=as or pay_est=120k


def clean_note(text) -> str:
    """The note without its `| key=value` tokens (they are for scripts, not for reading)."""
    parts = [p.strip() for p in " ".join(str(text or "").split()).split("|")]
    return " | ".join(p for p in parts if p and not _TOKEN.fullmatch(p))


def _note_cell(text) -> str:
    full = clean_note(text)
    return (f'<td class="note" title="{esc(full)}"><div class="clamp">{esc(_trunc(full, NOTE_CHARS))}</div></td>')


def _search_attr(r: dict) -> str:
    return esc(f"{r.get('company', '')} {r.get('title', '')}".lower())


def _docs(r: dict) -> str:
    parts = [_local_link(r.get("resume_file"), "resume"), _local_link(r.get("cover_letter_file"), "cover")]
    return " ".join(p for p in parts if p)


def _fmt_num(v) -> str:
    n = q.num(v)
    return "" if n is None else f"{n:g}"


def _fmt_pri(v) -> str:
    """Priority (a 0-1 weighted score, a little above 1 with boosts) as a whole number out of 100."""
    n = q.num(v)
    return "" if n is None else str(round(n * 100))


PICKABLE = ("ready", "manual")  # Apply to selected: ready rows, and manual rows the user picks (never referral ones)


def pickable(r: dict) -> bool:
    status = str(r.get("status", "")).strip().lower()
    if status == "manual" and ("referral:" in str(r.get("apply_notes", "")) or q.is_manual_company(r, _visa_targets())):
        return False  # a referral company: ask for the referral and apply by hand
    if q.is_indeed_url(r.get("url")):
        return False  # apply sessions never claim an Indeed listing; it waits for the company's own link
    return status in PICKABLE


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


def job_table(rows: list[dict], kind: str = "job") -> str:
    if not rows:
        return '<p class="empty">Nothing here.</p>'
    head = ["Company", "Title", "Location", "Fit", "Pri", "Notes", "Posted", "Docs"]
    if kind == "manual":
        head.insert(2, "Route")
    if kind == "needs":
        head.append("Reason")
    out = ["<table><thead><tr>" + "".join(_th(h) for h in head) + "</tr></thead><tbody>"]
    vt = _visa_targets()
    for r in rows:
        hot = str(r.get("hot", "")).strip()
        badge = ' <span class="pill hot">hot</span>' if hot else ""
        if label := q.visa_pill(r, vt):
            badge += f' <span class="pill visa">{esc(label)}</span>'
        cells = [f"<td>{esc(r.get('company'))}{badge}</td>", f"<td>{_link(r.get('url'), r.get('title'))}</td>"]
        if kind == "manual":
            notes = str(r.get("apply_notes", "")) + " " + str(r.get("tags", ""))
            route = ("ask for referral" if "referral:" in notes
                     else "apply manually" if "manual:" in notes else "manual")
            cells.append(f'<td><span class="pill">{esc(route)}</span></td>')
        cells += [f"<td>{esc(r.get('location'))}</td>",
                  f"<td class=\"n\" data-l=\"Fit\">{esc(_fmt_num(r.get('fit_score')))}</td>",
                  f"<td class=\"n\" data-l=\"Pri\">{esc(_fmt_pri(r.get('priority')))}</td>",
                  _note_cell(r.get("fit_notes")),
                  f"<td>{esc(str(r.get('posted_at', ''))[:10])}</td>", f"<td>{_docs(r)}</td>"]
        if kind == "needs":
            reason = r.get("needs_human_reason") or r.get("apply_notes") or r.get("fit_notes")
            cells.append(_note_cell(reason))
        out.append(f'<tr data-q="{_search_attr(r)}">' + "".join(cells) + "</tr>")
    out.append("</tbody></table>")
    return "".join(out)


SORTABLE = {"Fit": "num", "Pri": "num", "Posted": "text"}


def _th(h: str) -> str:
    """Fit, Pri and Posted headers sort the table on click (highest first, click again to flip)."""
    kind = SORTABLE.get(h)
    if not kind:
        return f"<th>{h}</th>"
    return f'<th class="sort" data-type="{kind}" title="Sort by {h}">{h}</th>'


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


def needs_html(d: dict) -> str:
    out = [job_table(d["needs"], "needs")]
    if d["questions"]:
        out.append("<h3>Open questions</h3><table><thead><tr><th>Company</th><th>Question</th>"
                   "<th>Type</th><th>Options</th><th>Asked</th></tr></thead><tbody>")
        for r in d["questions"]:
            out.append(f'<tr data-q="{_search_attr(r)}"><td>{esc(r.get("company"))}</td>'
                       f'{_note_cell(r.get("question"))}<td>{esc(r.get("field_type"))}</td>'
                       f'{_note_cell(r.get("options"))}<td>{esc(str(r.get("asked_at", ""))[:10])}</td></tr>')
        out.append("</tbody></table>")
    return "".join(out)


def accounts_html(tenants: list[dict]) -> str:
    if not tenants:
        return ""
    head = "<th>Site</th><th>System</th><th>Company</th><th>Jobs waiting</th><th>Best priority</th><th>Top job</th>"
    out = ['<p class="hint">Create the account yourself in the browser (it saves the password), then mark it: in the '
           'web app, by tapping Created on the phone push, or with the command in the last column. '
           'Pushes go to your phone after each rating run.</p>'
           f'<table><thead><tr>{head}<th>Mark created</th></tr></thead><tbody>']
    for t in tenants:
        pri = "" if t.get("best_priority") is None else f"{t['best_priority']:g}"
        cells = (f'<td>{esc(t["site"])}</td><td>{esc(t.get("ats", ""))}</td><td>{esc(t["company"])}</td>'
                 f'<td class="n">{esc(t["jobs"])}</td><td class="n">{esc(pri)}</td>'
                 f'<td>{_link(t.get("example_url"), "open job")}</td>'
                 f'<td><code>python -m scripts.apply_tools account {esc(t["site"])} --created</code></td>')
        out.append(f'<tr data-q="{esc(t["site"])} {esc(str(t["company"]).lower())}">{cells}</tr>')
    out.append("</tbody></table>")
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
:root{--bg:#0f0808;--fg:#f1e4e4;--card:#1c0e0f;--line:#3d1a1d;--mut:#bfa3a4;--acc:#e0393e;--link:#ff9ea1;
--hot:#f5b041;--err:#ff6b6b;--ok:#7bd88f;color-scheme:dark}
@media (prefers-color-scheme:light){:root{--bg:#fbf7f7;--fg:#241414;--card:#fff;--line:#e7d4d4;--mut:#6b5050;
--acc:#b3161b;--link:#9e1218;--hot:#9a5700;--err:#c0001a;--ok:#1d7a33;color-scheme:light}}
body{margin:0;padding:0 16px 96px;background:var(--bg);color:var(--fg);font:14px/1.4 system-ui,Segoe UI,sans-serif}
header.top{position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:1px solid var(--line);
padding:8px 0 6px;margin-bottom:10px}
.row1{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:baseline}
h1{font-size:18px;margin:0;color:var(--acc);letter-spacing:.02em}.sub{color:var(--mut);font-size:12px}
.tiles{display:flex;flex-wrap:wrap;gap:8px;margin:4px 0 12px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:6px 12px;min-width:84px;
color:inherit;text-decoration:none}a.tile:hover{border-color:var(--acc)}
.tile b{display:block;font-size:20px;font-variant-numeric:tabular-nums}.tile span{color:var(--mut);font-size:12px}
#filter{width:260px;max-width:100%;padding:5px 9px;border:1px solid var(--line);border-radius:6px;
background:var(--card);color:var(--fg)}
details{background:var(--card);border:1px solid var(--line);border-left:3px solid #8b0000;
border-radius:8px;margin-bottom:10px;scroll-margin-top:110px}
summary{cursor:pointer;padding:8px 12px;font-weight:600}
.badge{background:var(--acc);color:#fff;border-radius:10px;padding:1px 8px;margin-left:6px;font-size:12px}
.body{padding:0 12px 10px;overflow-x:auto}
table{border-collapse:collapse;width:100%;margin-bottom:8px}table.small{width:auto}
th,td{text-align:left;padding:3px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mut);font-weight:600;font-size:12px}td.n{text-align:right;font-variant-numeric:tabular-nums}
td.note{color:var(--mut);min-width:240px;max-width:560px;cursor:pointer}a{color:var(--link)}
.clamp{display:-webkit-box;-webkit-line-clamp:2;line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
td.note.full .clamp{display:block;-webkit-line-clamp:unset;line-clamp:unset}
.pill{border:1px solid var(--line);border-radius:8px;padding:0 6px;font-size:11px}
.pill.hot{color:var(--hot);border-color:var(--hot)}.pill.visa{color:var(--mut)}.empty{color:var(--mut)}
tr.hide{display:none}
th.sort{cursor:pointer;user-select:none}th.sort:hover{color:var(--link)}
th.sort[data-dir=desc]::after{content:" \\25BC"}th.sort[data-dir=asc]::after{content:" \\25B2"}
.hint{color:var(--mut);font-size:12px}
@media (max-width:700px){
body{padding:0 8px 96px}#filter{width:100%}header.top{position:static}details{scroll-margin-top:8px}
.tile{min-width:0;padding:4px 10px}.tile b{font-size:16px}
.body table:not(.small) td:empty{display:none}
.body table:not(.small) td.n{display:inline-block;text-align:left}
td.n[data-l]::before{content:attr(data-l) " ";color:var(--mut)}
.body table:not(.small),.body table:not(.small) tbody,.body table:not(.small) tr,.body table:not(.small) td{
  display:block}
.body table:not(.small) thead{display:none}
.body table:not(.small) tr{border:1px solid var(--line);border-radius:8px;margin:8px 0;padding:6px 4px}
.body table:not(.small) td{border:0;padding:2px 6px}td.note{max-width:none;min-width:0}}
"""

JS = """
const f=document.getElementById('filter');
function applyFilter(){const v=f.value.trim().toLowerCase();
document.querySelectorAll('tr[data-q]').forEach(r=>r.classList.toggle('hide',v!==''&&!r.dataset.q.includes(v)));}
f.addEventListener('input',applyFilter);
function sortTable(t,col,dir){
  const h=t.tHead.rows[0].cells[col];if(!h)return;const num=h.dataset.type==='num';
  const tb=t.tBodies[0];
  const val=r=>{const c=r.cells[col];const v=c?c.textContent.trim():'';
    if(v==='')return null;if(!num)return v;const n=parseFloat(v);return isNaN(n)?null:n;};
  const rows=[...tb.querySelectorAll('tr[data-q]')];
  rows.sort((a,b)=>{const x=val(a),y=val(b);if(x===y)return 0;if(x===null)return 1;if(y===null)return -1;
    return (x<y?-1:1)*dir;});
  rows.forEach(r=>tb.appendChild(r));
  t.querySelectorAll('th.sort').forEach(c=>delete c.dataset.dir);h.dataset.dir=dir>0?'asc':'desc';
}
function openSec(id){const d=document.getElementById(id);if(!d)return;d.open=true;
  d.scrollIntoView({behavior:'smooth',block:'start'});}
document.addEventListener('click',e=>{
  const tile=e.target.closest('a.tile');if(tile){e.preventDefault();openSec(tile.dataset.sec);return;}
  const note=e.target.closest('td.note');if(note&&!e.target.closest('a')){note.classList.toggle('full');return;}
  const h=e.target.closest('th.sort');if(!h)return;const t=h.closest('table');
  const dir=h.dataset.dir==='desc'?1:-1;
  sortTable(t,h.cellIndex,dir);
});
"""


def render(d: dict, generated: datetime | None = None) -> str:
    """The static page: read-only, no buttons."""
    generated = generated or datetime.now().astimezone()
    c = section_counts(d)
    tiles = [("Hot", "hot", c["hot"]), ("Top fit", "top_fit", c["top_fit"]), ("Other ready", "ready", c["ready_other"]),
             ("Other manual / referral", "manual", c["manual_other"]), ("Needs you", "needs", c["needs_you"]),
             ("Applied this week", "applied", c["applied_this_week"]), ("Applied total", "applied", c["applied"])]
    tile_html = "".join(f'<a class="tile" href="#sec-{s}" data-sec="sec-{s}"><b>{n}</b><span>{esc(t)}</span></a>'
                        for t, s, n in tiles)
    accounts = d.get("accounts_needed", [])
    sections = [
        ("hot", "Hot: apply now", c["hot"], job_table(d["hot"], "job"), True),
        ("top_fit", "Top fit: rated high, not hot", c["top_fit"], job_table(d["top_fit"], "job"), True),
        ("ready", "Other ready (not in Hot or Top fit)", c["ready_other"],
         job_table(d.get("ready_other", d["ready"]), "job"), True),
        ("manual", "Other referral &amp; manual", c["manual_other"],
         job_table(d.get("manual_other", d["manual"]), "manual"), True),
        ("needs", "Needs you", c["needs_you"], needs_html(d), True),
    ]
    if accounts:
        sections.append(("accounts", f"Accounts needed: {len(accounts)} sites", len(accounts),
                         accounts_html(accounts), False))
    sections += [
        ("applied", "Applied", c["applied"], applied_table(d), False),
        ("below", "Rated, below the ready line (fit &gt;= 5, top 50)", c["rated_below_line"],
         job_table(d["below"], "job"), False),
        ("outreach", "Outreach", c["outreach"], outreach_html(d["outreach"]), False),
    ]
    cards = "".join(
        f'<details id="sec-{sid}"{" open" if is_open else ""}><summary>{title}<span class="badge">{n}</span></summary>'
        f'<div class="body">{body}</div></details>' for sid, title, n, body, is_open in sections)
    pause_state = pause.describe()
    backlog = f" · {c['rated_backlog_new']} new rows waiting to be rated" if c["rated_backlog_new"] else ""
    status_line = (f'<div class="sub">Generated {esc(generated.strftime("%Y-%m-%d %H:%M"))}'
                   f' · scheduled runs: {esc(pause_state)}{backlog}</div>')
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>JobBot dashboard</title>'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<style>{CSS}</style></head><body>'
            f'<header class="top"><div class="row1"><h1>JobBot dashboard</h1>'
            f'<input id="filter" type="search" placeholder="Filter by company or title" autocomplete="off">'
            f'{status_line}</div></header>'
            f'<div class="tiles">{tile_html}</div>'
            f'{blocked_html(d.get("submit_blocked", []))}'
            f'{cards}<script>{JS}</script></body></html>')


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
    """applied_at of every applied row in the Archive tab (read once)."""
    return archived_applied_dates_from(sh.worksheets())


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
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    if sh is None:
        from jobbot import config
        from jobbot.sinks.sheet import open_sheet

        config.load_env()
        sh = open_sheet()
    return run(args, sh)


if __name__ == "__main__":
    sys.exit(main())
