"""HTML email digest of new roles."""

from __future__ import annotations

import html
import smtplib
from datetime import date
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from jobbot import config


def _num(value) -> float | None:
    try:
        if value in (None, ""):
            return None
        return float(str(value).replace(",", ""))
    except ValueError:
        return None


def _amount(n: float, prefix: str) -> str:
    if n >= 1000:
        k = n / 1000
        return f"{prefix}{k:.0f}k" if abs(k - round(k)) < 0.05 else f"{prefix}{k:.1f}k"
    return f"{prefix}{n:.0f}"


def format_salary(job: dict) -> str:
    lo, hi = _num(job.get("salary_min")), _num(job.get("salary_max"))
    if lo is None and hi is None:
        return ""
    lo = lo if lo is not None else hi
    hi = hi if hi is not None else lo
    cur = str(job.get("salary_currency") or "USD").upper()
    prefix = "$" if cur == "USD" else f"{cur} "
    if lo == hi:
        return _amount(lo, prefix)
    return f"{_amount(lo, prefix)}\u2013{_amount(hi, prefix)}"


def _is_priority(job: dict) -> bool:
    return job.get("is_priority") in (True, 1, "TRUE", "true", "True")


def _row_style(job: dict) -> str:
    if _is_priority(job):
        return "background-color: #fff3cd; font-weight: bold;"
    mt = job.get("match_type")
    if mt in ("list", "yc"):
        return "background-color: #e6fffa;"
    if mt == "size":
        return "background-color: #e7f1ff;"
    return "background-color: #ffffff;"


_MATCH_RANK = {"list": 0, "yc": 1, "size": 2, "unlisted": 3}


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("true", "1", "yes")


def top_rows(jobs: list[dict], limit: int) -> list[dict]:
    """
    The rows worth showing first: priority companies, then listed/YC/large/other
    companies, then rows with a posted salary, then the most recently posted.
    Works with job dicts and with Sheet records (all strings).
    """
    def key(j):
        return (
            0 if _truthy(j.get("is_priority")) else 1,
            _MATCH_RANK.get(str(j.get("match_type") or ""), 4),
            0 if str(j.get("salary_min") or "").strip() else 1,
            "".join(chr(0x10FFFF - ord(c)) for c in str(j.get("posted_at") or "")),  # newest first
        )
    return sorted(jobs, key=key)[:limit]


def build_html(jobs: list[dict], title_date: str, total: int | None = None) -> str:
    def esc(v):
        return html.escape(str(v or ""))

    total = len(jobs) if total is None else total
    more = total - len(jobs)
    more_note = (f" Showing the top {len(jobs)}; the other {more} are in the Sheet's Jobs tab."
                 if more > 0 else "")
    rows = []
    for job in sorted(jobs, key=lambda j: str(j.get("company") or "").lower()):
        link = str(job.get("url") or "")
        apply_cell = f'<a href="{html.escape(link, quote=True)}">Apply</a>' if link else "N/A"
        rows.append(
            f'<tr style="{_row_style(job)}"><td>{esc(job.get("company"))}</td>'
            f'<td>{esc(job.get("title"))}</td><td>{esc(job.get("location"))}</td>'
            f"<td>{esc(format_salary(job))}</td><td>{esc(job.get('source'))}</td>"
            f"<td>{apply_cell}</td></tr>"
        )
    return f"""
    <html>
    <body style="font-family: Arial, sans-serif; font-size: 14px; color: #333;">
    <h2>\U0001f4cb Job Digest \u2014 {esc(title_date)}</h2>
    <p>
      <strong>{total} new roles</strong> since the last digest.{esc(more_note)}<br>
      <span style="color: #856404; font-weight: bold;">\U0001f7e1 Gold = Priority company.</span>
      <span style="color: #0f5132;">\U0001f7e2 Green = company list match.</span>
      <span style="color: #084298;">\U0001f535 Blue = unlisted large company.</span>
      White = other company.
    </p>
    <table border="1" cellpadding="6" cellspacing="0"
           style="border-collapse: collapse; width: 100%; font-size: 13px;">
      <tr style="background-color: #f2f2f2; text-align: left;">
        <th>Company</th><th>Role</th><th>Location(s)</th><th>Salary</th><th>Source</th><th>Link</th>
      </tr>
      {''.join(rows)}
    </table>
    </body>
    </html>
    """


def send_digest(jobs: list[dict], title_date: str | None = None) -> bool:
    sender = config.env("EMAIL_USER")
    password = config.env("EMAIL_PASS")
    receiver = config.env("EMAIL_RECEIVER") or sender
    if not sender or not password:
        print("EMAIL_USER or EMAIL_PASS not set; skipping email.", flush=True)
        return False
    title_date = title_date or date.today().strftime("%B %d, %Y")
    shown = top_rows(jobs, config.DIGEST_MAX_ROWS)

    msg = MIMEMultipart()
    msg["Subject"] = f"\U0001f680 Job Digest ({title_date}): {len(jobs)} New Roles"
    msg["From"] = sender
    msg["To"] = receiver
    msg.attach(MIMEText(build_html(shown, title_date, total=len(jobs)), "html"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(sender, password)
            server.sendmail(sender, receiver, msg.as_string())
        print(f"Email sent to {receiver}.", flush=True)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"Email send failed: {e}", flush=True)
        return False
