"""Read-only local dashboard: writes one self-contained HTML page (work/dashboard.html).

    python -m scripts.dashboard [--out PATH] [--dry-run] [--open]

Reads the Sheet only; never writes to it. No network calls from the page. Every Sheet-derived string is
escaped (postings are untrusted) and only http(s) URLs become links.
"""

from __future__ import annotations

import argparse
import html
import os
import sys
import webbrowser
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from jobbot import jobqueue as q

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "work" / "dashboard.html"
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
    return ts.date() if ts else None


def collect(sh, today: date | None = None) -> dict:
    """Groups Sheet rows into the dashboard sections. Read-only."""
    today = today or datetime.now(UTC).date()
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


def job_table(rows: list[dict], kind: str = "job") -> str:
    if not rows:
        return '<p class="empty">Nothing here.</p>'
    head = ["Company", "Title", "Location", "Fit", "Pri", "Notes", "Posted", "Docs"]
    if kind == "manual":
        head.insert(2, "Route")
    if kind == "needs":
        head.append("Reason")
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
        out.append(f'<tr data-q="{_search_attr(r)}">' + "".join(cells) + "</tr>")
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
"""

JS = """
const f=document.getElementById('filter');
f.addEventListener('input',()=>{const v=f.value.trim().toLowerCase();
document.querySelectorAll('tr[data-q]').forEach(r=>r.classList.toggle('hide',v!==''&&!r.dataset.q.includes(v)));});
"""


def render(d: dict, generated: datetime | None = None) -> str:
    generated = generated or datetime.now().astimezone()
    c = section_counts(d)
    tiles = [("Hot", c["hot"]), ("Ready", c["ready"]), ("Manual / referral", c["referral_manual"]),
             ("Needs you", c["needs_you"]), ("Applied this week", c["applied_this_week"]),
             ("Applied total", c["applied"]), ("Rated backlog (new)", c["rated_backlog_new"])]
    tile_html = "".join(f'<div class="tile"><b>{n}</b><span>{esc(t)}</span></div>' for t, n in tiles)
    sections = [
        ("Hot: apply now", c["hot"], job_table(d["hot"]), True),
        ("Ready", c["ready"], job_table(d["ready"]), True),
        ("Referral &amp; manual", c["referral_manual"], job_table(d["manual"], "manual"), True),
        ("Needs you", c["needs_you"], needs_html(d), True),
        ("Applied", c["applied"], applied_table(d), False),
        ("Rated, below the ready line (fit &gt;= 5, top 50)", c["rated_below_line"], job_table(d["below"]), False),
        ("Outreach", c["outreach"], outreach_html(d["outreach"]), False),
    ]
    cards = "".join(
        f'<details{" open" if is_open else ""}><summary>{title}<span class="badge">{n}</span></summary>'
        f'<div class="body">{body}</div></details>' for title, n, body, is_open in sections)
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>JobBot dashboard</title>'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><style>{CSS}</style></head><body>'
            f'<h1>JobBot dashboard</h1><div class="sub">Generated {esc(generated.strftime("%Y-%m-%d %H:%M"))}</div>'
            f'<div class="tiles">{tile_html}</div>'
            f'<input id="filter" type="search" placeholder="Filter by company or title" autocomplete="off">'
            f'{cards}<script>{JS}</script></body></html>')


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
    args = build_parser().parse_args(argv)
    if sh is None:
        from jobbot import config
        from jobbot.sinks.sheet import open_sheet

        config.load_env()
        sh = open_sheet()
    return run(args, sh)


if __name__ == "__main__":
    sys.exit(main())
