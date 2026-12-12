"""Local dashboard. Static mode writes one self-contained HTML page (work/dashboard.html); serve mode runs it live.

    python -m scripts.dashboard [--out PATH] [--dry-run] [--open]
    python -m scripts.dashboard serve [--port N] [--no-open]

Static mode reads the Sheet only and never writes to it. Serve mode binds 127.0.0.1 only and adds per-job buttons
(mark applied by hand, not interested, undo) and a "Start apply session" button that opens a terminal running
/apply-batch. Actions are POST-only, need a per-process token, and are appended to logs/dashboard_actions.jsonl.
Every Sheet-derived string is escaped (postings are untrusted) and only http(s) URLs become links.
"""

from __future__ import annotations

import argparse
import hmac
import html
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import webbrowser
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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


def collect(sh, today: date | None = None, work: Path | None = None) -> dict:
    """Groups Sheet rows into the dashboard sections. Read-only."""
    today = today or q.local_date(datetime.now(UTC))
    jobs = q.need_tab(sh, "Jobs").rows
    by = {}
    for r in jobs:
        by.setdefault(_status(r), []).append(r)

    def ordered(rows):
        return sorted(rows, key=_sort_key)

    ready, manual = by.get("ready", []), by.get("manual", [])
    hot = [r for r in ready + manual if str(r.get("hot", "")).strip()]
    needs = by.get("needs_human", [])
    applied = sorted(by.get("applied", []), key=lambda r: str(r.get("applied_at", "")), reverse=True)
    below = [r for r in by.get("rated", []) if _num(r, "fit_score") >= BELOW_LINE_MIN_FIT]
    below = sorted(below, key=lambda r: (-_num(r, "fit_score"), -_num(r, "priority")))[:BELOW_LINE_TOP]

    week_start = today - timedelta(days=today.weekday())
    weeks = [week_start - timedelta(weeks=i) for i in range(7, -1, -1)]
    counts = dict.fromkeys(weeks, 0)
    for r in applied:
        d = _day(r.get("applied_at"))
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
        "hot": ordered(hot), "ready": ordered(ready), "manual": ordered(manual),
        "needs": ordered(needs), "questions": questions, "applied": applied,
        "weeks": list(counts.items()), "applied_week": counts[week_start],
        "expired": len(by.get("expired", [])), "below": below, "outreach": outreach,
        "backlog": len(by.get("new", [])),
        "accounts_needed": accounts_needed(jobs, work),
    }


def section_counts(d: dict) -> dict[str, int]:
    return {"hot": len(d["hot"]), "ready": len(d["ready"]), "referral_manual": len(d["manual"]),
            "needs_you": len(d["needs"]) + len(d["questions"]), "applied": len(d["applied"]),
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


def _docs(r: dict) -> str:
    parts = [_local_link(r.get("resume_file"), "resume"), _local_link(r.get("cover_letter_file"), "cover")]
    return " ".join(p for p in parts if p)


def _fmt_num(v) -> str:
    n = q.num(v)
    return "" if n is None else f"{n:g}"


def _action_cell(r: dict) -> str:
    return ('<td class="act"><button data-act="applied" title="I applied to this by hand">Mark applied</button> '
            '<button data-act="skip">Not interested</button></td>')


def job_table(rows: list[dict], kind: str = "job", actions: bool = False) -> str:
    if not rows:
        return '<p class="empty">Nothing here.</p>'
    head = ["Company", "Title", "Location", "Fit", "Pri", "Notes", "Posted", "Docs"]
    if kind == "manual":
        head.insert(2, "Route")
    if kind == "needs":
        head.append("Reason")
    if actions:
        head.append("Actions")
    out = ["<table><thead><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr></thead><tbody>"]
    for r in rows:
        hot = str(r.get("hot", "")).strip()
        badge = ' <span class="pill hot">hot</span>' if hot else ""
        cells = [f"<td>{esc(r.get('company'))}{badge}</td>", f"<td>{_link(r.get('url'), r.get('title'))}</td>"]
        if kind == "manual":
            notes = str(r.get("apply_notes", "")) + " " + str(r.get("tags", ""))
            route = ("ask for referral" if "referral:" in notes
                     else "apply manually" if "manual:" in notes else "manual")
            cells.append(f'<td><span class="pill">{esc(route)}</span></td>')
        cells += [f"<td>{esc(r.get('location'))}</td>", f"<td class=\"n\">{esc(_fmt_num(r.get('fit_score')))}</td>",
                  f"<td class=\"n\">{esc(_fmt_num(r.get('priority')))}</td>", _note_cell(r.get("fit_notes")),
                  f"<td>{esc(str(r.get('posted_at', ''))[:10])}</td>", f"<td>{_docs(r)}</td>"]
        if kind == "needs":
            reason = r.get("needs_human_reason") or r.get("apply_notes") or r.get("fit_notes")
            cells.append(_note_cell(reason))
        key_attr = ""
        if actions:
            cells.append(_action_cell(r))
            key_attr = f' data-key="{esc(r.get("job_key"))}"'
        out.append(f'<tr data-q="{_search_attr(r)}"{key_attr}>' + "".join(cells) + "</tr>")
    out.append("</tbody></table>")
    return "".join(out)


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
:root{--bg:#f6f7f9;--fg:#1c2330;--card:#fff;--line:#dde1e8;--mut:#667085;--acc:#2456d6;--hot:#c2410c}
@media(prefers-color-scheme:dark){:root{--bg:#12161c;--fg:#e6e9ef;--card:#1b212b;--line:#2c3441;--mut:#9aa4b5;--acc:#7da2ff;--hot:#fb923c}}
body{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:14px/1.4 system-ui,Segoe UI,sans-serif}
h1{font-size:20px;margin:0 0 2px}.sub{color:var(--mut);margin-bottom:12px}
.tiles{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}
.tile{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 14px;min-width:90px}
.tile b{display:block;font-size:22px}.tile span{color:var(--mut);font-size:12px}
#filter{width:100%;max-width:420px;padding:7px 10px;border:1px solid var(--line);border-radius:6px;
background:var(--card);color:var(--fg);margin-bottom:12px}
details{background:var(--card);border:1px solid var(--line);border-radius:8px;margin-bottom:10px}
summary{cursor:pointer;padding:9px 12px;font-weight:600}
.badge{background:var(--acc);color:var(--bg);border-radius:10px;padding:1px 8px;margin-left:6px;font-size:12px}
.body{padding:0 12px 10px;overflow-x:auto}
table{border-collapse:collapse;width:100%;margin-bottom:8px}table.small{width:auto}
th,td{text-align:left;padding:4px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mut);font-weight:600;font-size:12px}td.n{text-align:right}
td.note{color:var(--mut);max-width:380px}a{color:var(--acc)}
.pill{border:1px solid var(--line);border-radius:8px;padding:0 6px;font-size:11px}
.pill.hot{color:var(--hot);border-color:var(--hot)}.empty{color:var(--mut)}
tr.hide{display:none}
.bar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:8px 0 12px}
.bar input[type=number]{width:56px}button{cursor:pointer;border:1px solid var(--line);border-radius:6px;
background:var(--card);color:var(--fg);padding:3px 9px;font:inherit}button:hover{border-color:var(--acc)}
td.act{white-space:nowrap}tr.done{opacity:.5}#msg{color:var(--mut)}.hint{color:var(--mut);font-size:12px}
"""

JS = """
const f=document.getElementById('filter');
f.addEventListener('input',()=>{const v=f.value.trim().toLowerCase();
document.querySelectorAll('tr[data-q]').forEach(r=>r.classList.toggle('hide',v!==''&&!r.dataset.q.includes(v)));});
"""


LIVE_JS = """
const TOKEN=document.querySelector('meta[name=token]').content;
const msg=document.getElementById('msg');
async function post(body){
  const r=await fetch('/action',{method:'POST',headers:{'Content-Type':'application/json','X-Dashboard-Token':TOKEN},
    body:JSON.stringify(body)});
  let data={};try{data=await r.json();}catch(e){}
  if(!r.ok)throw new Error(data.error||('HTTP '+r.status));
  return data;
}
function done(tr,label,orig){
  const td=tr.querySelector('td.act');
  tr.classList.add('done');td.replaceChildren(document.createTextNode(label+' '));
  const a=document.createElement('a');a.href='#';a.textContent='Undo';
  a.addEventListener('click',async e=>{e.preventDefault();
    try{await post({action:'undo',job_key:tr.dataset.key});
      tr.classList.remove('done');td.replaceChildren(...orig);bind(td);}
    catch(err){msg.textContent='Undo failed: '+err.message;}});
  td.appendChild(a);
}
function bind(td){td.querySelectorAll('button[data-act]').forEach(b=>b.addEventListener('click',async()=>{
  const tr=td.closest('tr');const act=b.dataset.act;const orig=[...td.childNodes].map(n=>n.cloneNode(true));
  try{await post({action:act,job_key:tr.dataset.key});msg.textContent='';
    done(tr,act==='applied'?'Marked applied':'Not interested',orig);}
  catch(err){msg.textContent='Failed: '+err.message;}}));}
document.querySelectorAll('td.act').forEach(bind);
document.querySelectorAll('td.wd button').forEach(b=>b.addEventListener('click',async()=>{
  const tr=b.closest('tr');
  try{await post({action:'account_created',site:b.dataset.site});msg.textContent='';
    tr.classList.add('done');b.disabled=true;b.textContent='Recorded';}
  catch(err){msg.textContent='Failed: '+err.message;}}));
document.getElementById('refresh').addEventListener('click',()=>location.reload());
document.getElementById('applyGo').addEventListener('click',async()=>{
  const n=parseInt(document.getElementById('applyN').value,10);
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


def render(d: dict, generated: datetime | None = None, token: str | None = None) -> str:
    """The page. With a `token` (serve mode) it carries action buttons and the apply control."""
    generated = generated or datetime.now().astimezone()
    live = token is not None
    c = section_counts(d)
    tiles = [("Hot", c["hot"]), ("Ready", c["ready"]), ("Manual / referral", c["referral_manual"]),
             ("Needs you", c["needs_you"]), ("Applied this week", c["applied_this_week"]),
             ("Applied total", c["applied"]), ("Rated backlog (new)", c["rated_backlog_new"])]
    tile_html = "".join(f'<div class="tile"><b>{n}</b><span>{esc(t)}</span></div>' for t, n in tiles)
    sections = [
        ("Hot: apply now", c["hot"], job_table(d["hot"], "job", live), True),
        ("Ready", c["ready"], job_table(d["ready"], "job", live), True),
        ("Referral &amp; manual", c["referral_manual"], job_table(d["manual"], "manual", live), True),
        ("Needs you", c["needs_you"], needs_html(d, live), True),
        ("Applied", c["applied"], applied_table(d), False),
        ("Rated, below the ready line (fit &gt;= 5, top 50)", c["rated_below_line"],
         job_table(d["below"], "job", live), False),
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
               f'<button id="pauseBtn" data-paused="{"1" if paused else "0"}">'
               f'{"Resume scheduled runs" if paused else "Pause scheduled runs (4h)"}</button>'
               f'<span class="sub" id="pauseState">{esc(pause_state)}</span><span id="msg"></span></div>'
               '<div class="hint">Start apply session opens a terminal where you approve each submit. '
               '"Mark applied" is only for applications you did by hand.</div>')
        live_js = f"<script>{LIVE_JS}</script>"
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>JobBot dashboard</title>'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">{meta}'
            f'<style>{CSS}</style></head><body>'
            f'<h1>JobBot dashboard</h1><div class="sub">Generated {esc(generated.strftime("%Y-%m-%d %H:%M"))}'
            f' · scheduled runs: {esc(pause_state)}</div>'
            f'{bar}<div class="tiles">{tile_html}</div>'
            f'{accounts_html(d.get("accounts_needed", []), live)}'
            f'<input id="filter" type="search" placeholder="Filter by company or title" autocomplete="off">'
            f'{cards}<script>{JS}</script>{live_js}</body></html>')


# ── serve mode ───────────────────────────────────────────────────────────────

class ActionError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _is_windows() -> bool:
    return sys.platform == "win32"


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


class DashboardState:
    """Everything the request handler needs; one per server process."""

    def __init__(self, sh, token: str | None = None, log_path: Path = ACTION_LOG, root: Path = ROOT):
        self.sh = sh
        self.token = token or secrets.token_urlsafe(32)
        self.log_path = Path(log_path)
        self.root = Path(root)
        self.lock = threading.Lock()
        self.apply_proc = None  # Popen of the last launched apply session

    # -- log --
    def log(self, entry: dict) -> None:
        entry = {"time": q.iso(q.now()), **entry}
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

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
        if action in ("applied", "skip", "undo"):
            key = body.get("job_key")
            if not isinstance(key, str) or not key.strip():
                raise ActionError(400, "job_key is required")
            with self.lock:
                return getattr(self, f"_do_{action}")(key.strip())
        if action in ("account_created", "workday_account"):
            with self.lock:
                return self._do_account_created(body.get("site") or body.get("tenant"))
        if action == "apply":
            return self._do_apply(body.get("n"), body.get("dry", False))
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

    def _do_undo(self, key: str) -> dict:
        entry = self.last_entry(key)
        if not entry or entry.get("action") not in ("applied", "skip") or not isinstance(entry.get("prior"), dict):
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
        """Records that Rish created the account (same as `apply_tools account SITE --created`)."""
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
        proc = self.apply_proc
        if proc is not None and getattr(proc, "poll", None) and proc.poll() is None:
            raise ActionError(409, "an apply session started from this dashboard is still running; finish it first")
        claude = shutil.which("claude")
        if not claude:
            raise ActionError(500, "claude was not found on PATH")
        # always the supervised mode (every click, including Submit, asks first); -Unattended is terminal-only
        script = self.root / "scripts" / "apply_session.ps1"
        command = (f"& {_ps_quote(str(script))} -N {n} -ClaudePath {_ps_quote(claude)}" + (" -Dry" if dry else ""))
        args = [shutil.which("powershell") or "powershell.exe", "-NoExit", "-ExecutionPolicy", "Bypass",
                "-Command", command]
        flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10)
        self.apply_proc = subprocess.Popen(args, cwd=str(self.root), creationflags=flags)  # noqa: S603 - fixed list
        self.log({"action": "apply", "job_key": None, "n": n, "dry": dry})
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
        if self.path.split("?", 1)[0] not in ("/", "/index.html"):
            return self._json(404, {"error": "not found"})
        try:
            page = render(collect(self.state.sh, work=self.state.root / "work"), token=self.state.token)
        except Exception as exc:  # noqa: BLE001 - show the failure instead of a dropped connection
            return self._send(500, f"Could not read the Sheet: {esc(exc)}".encode(), "text/plain; charset=utf-8")
        self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")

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
        try:
            self._json(200, self.state.handle(body))
        except ActionError as exc:
            self._json(exc.status, {"error": exc.message})
        except Exception as exc:  # noqa: BLE001 - e.g. a Sheet API failure
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})


def make_server(sh, port: int = DEFAULT_PORT, token: str | None = None, log_path: Path = ACTION_LOG,
                root: Path = ROOT) -> ThreadingHTTPServer:
    """A server bound to 127.0.0.1; falls back to a free port when `port` is taken."""
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.state = DashboardState(sh, token, log_path, root)  # type: ignore[attr-defined]
    return server


def serve(sh, port: int = DEFAULT_PORT, open_browser: bool = True) -> int:
    server = make_server(sh, port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"dashboard at {url} (Ctrl+C to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def build_serve_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="scripts.dashboard serve", description="live dashboard with action buttons")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--no-open", action="store_true", help="do not open the browser")
    return p


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="scripts.dashboard", description=__doc__.splitlines()[0])
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    p.add_argument("--dry-run", action="store_true", help="print section counts; write nothing")
    p.add_argument("--open", action="store_true", help="open the page after writing")
    return p


def run(args, sh) -> int:
    data = collect(sh)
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
