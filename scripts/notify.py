"""
Phone push for hot jobs through ntfy.sh. Only company, title and fit score are sent (plus the job URL as the tap
target): never the description or any candidate data. The topic is a secret read from env NTFY_TOPIC (.env) and is
never logged or committed. Web push to the phone's installed web app (scripts/webpush.py) is used instead of ntfy when
VAPID_PRIVATE_KEY and JOBBOT_PG_DSN are set and a device is subscribed (one channel per push, never both); its tap
target is the app's job drawer when JOBBOT_APP_URL is set.

    python -m scripts.notify test
    python -m scripts.notify hot [--dry-run]     push each hot row not yet notified (rated, ready or manual: a row
                                                 below the tailor floor is pushed too, marked "no resume yet"),
                                                 stamping hot_notified per push
    python -m scripts.notify audit --file logs/audit-YYYY-MM-DD.md [--dry-run]
                                                 one push with the counts from the file's AUDIT_SUMMARY line
                                                 (no job text); a no-op without NTFY_TOPIC or web push

    python -m scripts.notify accounts [--max 5] [--dry-run]
                                                 one push per login site needing an account (tap opens the posting
                                                 URL; a "Created" button replies on the derived <topic>-ack topic)
    python -m scripts.notify ack-poll [--dry-run]
                                                 records "created:<site>" replies (only for sites we pushed)

At most `notify_max_per_run` (targets.yaml, default 5) individual pushes per run; the rest become one summary push
("N more hot jobs"). Each row is stamped right after its own push succeeds, so a crash never causes a repeat push.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobbot import config  # noqa: E402
from jobbot import jobqueue as q  # noqa: E402
from scripts import webpush  # noqa: E402

log = logging.getLogger("jobbot.notify")
NTFY_BASE = "https://ntfy.sh/"
TIMEOUT = 10
RETRY_DELAY = 2.0  # seconds before the single retry of a failed push
DEFAULT_MAX_PER_RUN = 5
CLICK_SAFE = ":/?&=#%+,;@~"


def _ascii_header(value: str) -> str:
    """HTTP headers are latin-1; keep them plain ASCII so a stray character never breaks a push."""
    return value.encode("ascii", "ignore").decode().replace("\r", " ").replace("\n", " ").strip()


def click_url(url: str) -> str:
    """Percent-encodes non-ASCII characters (HTTP headers are latin-1; a raw Unicode URL would break the push)."""
    return urllib.parse.quote(url.strip(), safe=CLICK_SAFE)


def _send(req, what: str = "push") -> bool:
    """urlopen with one retry after RETRY_DELAY on a network error or timeout (not on an HTTP 4xx answer)."""
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return 200 <= getattr(resp, "status", 200) < 300
        except urllib.error.HTTPError as exc:
            if attempt == 2 or exc.code < 500:
                log.warning("ntfy %s failed: HTTP %s", what, exc.code)
                return False
        except (urllib.error.URLError, OSError, ValueError, UnicodeError) as exc:
            if attempt == 2 or isinstance(exc, (ValueError, UnicodeError)):
                # never include the request URL: it holds the topic
                log.warning("ntfy %s failed: %s", what, type(exc).__name__)
                return False
        time.sleep(RETRY_DELAY)
    return False


def app_link(job_key: str) -> str | None:
    """Deep link to the job's drawer in the web app (`<JOBBOT_APP_URL>/jobs?job=<key>`); None without JOBBOT_APP_URL."""
    base = config.env("JOBBOT_APP_URL").rstrip("/")
    if not job_key or urllib.parse.urlsplit(base).scheme not in ("http", "https"):
        return None
    return f"{base}/jobs?job={urllib.parse.quote(str(job_key), safe='')}"


def _ntfy_push(topic: str, title: str, message: str, url: str | None, dry_run: bool) -> bool:
    if dry_run:
        print(f"[dry-run] would push: {title} | {message}" + (f" | {url}" if url else ""))
        return True
    headers = {"Title": _ascii_header(title), "Priority": "high", "Tags": "briefcase"}
    if url:
        headers["Click"] = click_url(url)
    req = urllib.request.Request(NTFY_BASE + topic, data=message.encode("utf-8"), headers=headers, method="POST")
    return _send(req)


def push(title: str, message: str, url: str | None = None, dry_run: bool = False,
         web_url: str | None = None) -> bool:
    """Posts one notification on ONE channel, so the phone never gets it twice: web push to the web app's
    subscriptions when it is set up (VAPID_PRIVATE_KEY and the agent's database login) and reaches at least one
    device; otherwise ntfy (when NTFY_TOPIC is set), also as the fallback when no device is subscribed or every web push
    failed. `web_url` is the tap target for web push (default: `url`). True when a channel sent (or would, with
    dry_run); False when skipped or failed. Never raises. ntfy-only pushes (accounts needed, with a reply button) use
    `push_json` and are not affected."""
    topic = config.env("NTFY_TOPIC")
    web = webpush.configured()
    if not topic and not web:
        log.warning("NTFY_TOPIC is not set; skipping push")
        return False
    if web:
        try:
            res = webpush.send(title, message, web_url or url, dry_run)
            if res.get("sent"):
                return True
        except Exception as exc:  # noqa: BLE001 - never raises
            log.warning("web push failed: %s", type(exc).__name__)
    if topic:
        return _ntfy_push(topic, title, message, url, dry_run)
    return False


def hot_message(row: dict) -> tuple[str, str]:
    fit = row.get("fit_score")
    fit_txt = f"{float(fit):g}" if q.num(fit) is not None else "?"
    # a rated row has no resume yet (fit below the tailor floor, or not tailored so far): Tailor it from the app
    tail = ", no resume yet" if str(row.get("status", "")).strip().lower() == "rated" else ""
    return "Hot job", f"{row.get('company', '')} \u2014 {row.get('title', '')} (fit {fit_txt}{tail})"


def _recently_hot(row: dict, hours: float | None = None) -> bool:
    """A rated row is pushed only while its hot stamp is within hot_max_age_hours (older ones were never pushed
    because they waited for a resume: no backlog of stale pushes)."""
    if hours is None:
        try:
            hours = float(q.get_targets().get("hot_max_age_hours", q.DEFAULTS["hot_max_age_hours"]))
        except Exception:  # noqa: BLE001 - unreadable targets.yaml: the code default
            hours = float(q.DEFAULTS["hot_max_age_hours"])
    ts = q.parse_ts(row.get("hot"))
    return ts is not None and (q.now() - ts).total_seconds() <= hours * 3600


def notify_hot(sh, dry_run: bool = False, max_pushes: int | None = None) -> dict:
    """Pushes the hot rows not yet notified: the first `max_pushes` one by one (each stamped right after its push),
    the remainder as a single summary push (all stamped once that push succeeds). Rated rows count too: hot starts at
    hot_min_fit (7) but tailoring at min_fit_tailor (8), so waiting for a resume would never push a fit-7 job."""
    if max_pushes is None:
        try:
            max_pushes = int(q.get_targets().get("notify_max_per_run", DEFAULT_MAX_PER_RUN))
        except Exception:  # noqa: BLE001 - unreadable targets.yaml: the code default
            max_pushes = DEFAULT_MAX_PER_RUN
    max_pushes = max(0, max_pushes)
    rows = [r for r in q.hot_rows(sh, include_rated=True) if not str(r.get("hot_notified", "")).strip()
            and (str(r.get("status", "")).strip().lower() != "rated" or _recently_hot(r))]
    sent: list[str] = []
    for r in rows[:max_pushes]:
        title, message = hot_message(r)
        link = app_link(str(r.get("job_key", "")))
        extra = {"web_url": link} if link else {}  # the phone app opens the job's drawer; ntfy keeps the posting URL
        if push(title, message, r.get("url") or None, dry_run, **extra):
            sent.append(r["job_key"])
            if not dry_run:
                q.mark_notified(sh, [r["job_key"]], False)
    rest = rows[max_pushes:]
    summary = False
    if rest and push("Hot jobs", f"{len(rest)} more hot jobs (see the dashboard)", None, dry_run):
        summary = True
        sent += [r["job_key"] for r in rest]
        if not dry_run:
            q.mark_notified(sh, [r["job_key"] for r in rest], False)
    return {"hot_pending": len(rows), "pushed": len(sent), "summary_push": summary, "dry_run": dry_run}


AUDIT_RE = re.compile(r"^AUDIT_SUMMARY:\s*applier_suggestions=(\d+)\s+rating_disagreements=(\d+)\s*$", re.M)


def audit_counts(path: Path) -> tuple[int, int] | None:
    """(applier suggestions, rating disagreements) from the audit file's AUDIT_SUMMARY line; None when absent."""
    try:
        m = AUDIT_RE.search(Path(path).read_text(encoding="utf-8"))
    except OSError:
        return None
    return (int(m.group(1)), int(m.group(2))) if m else None


def audit_message(suggestions: int, disagreements: int) -> str:
    return f"Weekly audit: {suggestions} applier suggestions, {disagreements} rating disagreements"


# ── account pushes (phone flow) ──────────────────────────────────────

WORK = q.ROOT / "work"
ACCOUNT_STATE = "apply/account_push_state.json"
REPUSH_DAYS = 3
SUMMARY_HOURS = 24
SITE_ID = r"[a-z0-9][a-z0-9_.:-]{0,79}"
TENANT_RE = re.compile(SITE_ID)
ACK_RE = re.compile(rf"created:({SITE_ID})")
ACCOUNT_BODY = ("{n} job(s) waiting. Tap to open, create the account with Brave's suggested password, "
                "verify the email, then tap Created.")


def ack_topic(topic: str) -> str:
    return topic + "-ack"


def _state_path() -> Path:
    return WORK / ACCOUNT_STATE


def load_account_state() -> dict:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    tenants = data.get("tenants")
    summary = data.get("summary")
    return {"tenants": tenants if isinstance(tenants, dict) else {}, "last_id": str(data.get("last_id") or ""),
            "summary": summary if isinstance(summary, dict) else {}}


def save_account_state(state: dict) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    tmp.replace(path)


def click_target(url: str) -> str | None:
    """The job's posting URL exactly as stored (no /apply suffix); None when it is not an http(s) URL."""
    url = (url or "").strip()
    return url if urllib.parse.urlsplit(url).scheme in ("http", "https") else None


def workday_job_live(url: str) -> bool:
    """False only when the Workday CXS endpoint says the posting is gone (404); True when live or unknown.
    Non-Workday URLs and any error count as live (never drop a tenant on a flaky check)."""
    from jobbot.sources import workday
    from jobbot.sources.common import http_get

    m = workday._URL_RE.match((url or "").strip())
    if not m:
        return True
    host, site, path = m.groups()
    try:
        r = http_get(f"https://{host}.myworkdayjobs.com/wday/cxs/{host.split('.')[0]}/{site}{path}")
    except Exception:  # noqa: BLE001
        return True
    return r.status_code != 404


def live_example(t: dict, check=None) -> str | None:
    """First of the site's ready job URLs that is a valid click target and (Workday) still exists."""
    check = check or workday_job_live
    urls = [str(u) for u in (t.get("urls") or [])] or [str(t.get("example_url", ""))]
    for u in urls:
        target = click_target(u)
        if target and check(target):
            return target
    return None


def push_json(topic: str, title: str, message: str, click: str | None = None, actions: list | None = None,
              tags: list[str] | None = None) -> bool:
    """JSON publishing (UTF-8 clean). Never raises, never logs the topic."""
    body: dict = {"topic": topic, "title": _ascii_header(title), "message": message}
    if click:
        body["click"] = click_url(click)
    if actions:
        body["actions"] = actions
    if tags:
        body["tags"] = tags
    req = urllib.request.Request(NTFY_BASE, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    return _send(req)


def _due(last: str, now: datetime) -> bool:
    try:
        prev = datetime.fromisoformat(last)
    except (TypeError, ValueError):
        return True
    if prev.tzinfo is None:
        prev = prev.replace(tzinfo=UTC)
    return now - prev >= timedelta(days=REPUSH_DAYS)


def _summary_recent(state: dict, count: int, now: datetime) -> bool:
    prev = state.get("summary") or {}
    try:
        at = datetime.fromisoformat(str(prev.get("at")))
    except (TypeError, ValueError):
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return prev.get("count") == count and now - at < timedelta(hours=SUMMARY_HOURS)


def notify_accounts(needed: list[dict], topic: str, max_pushes: int | None = None, dry_run: bool = False,
                    now: datetime | None = None, job_live=None) -> dict:
    now = now or datetime.now(UTC)
    if max_pushes is None:
        try:
            max_pushes = int(q.get_targets().get("notify_max_per_run", DEFAULT_MAX_PER_RUN))
        except Exception:  # noqa: BLE001
            max_pushes = DEFAULT_MAX_PER_RUN
    max_pushes = max(0, max_pushes)
    state = load_account_state()
    todo = []
    skipped = 0
    gone = 0
    for t in needed:
        site = str(t.get("site") or t.get("tenant") or "").strip().lower()
        if not TENANT_RE.fullmatch(site) or click_target(str(t.get("example_url", ""))) is None:
            skipped += 1
            continue
        if site in state["tenants"] and not _due(str(state["tenants"][site]), now):
            continue
        url = live_example(t, job_live)
        if url is None:
            gone += 1  # no live posting this run; the site stays on the list
            continue
        todo.append((site, t, url))
    pushed = 0
    for site, t, url in todo[:max_pushes]:
        company = _ascii_header(str(t.get("company") or "")) or site
        label = _ascii_header(str(t.get("ats") or "")) or "Workday"
        title = f"{company} needs a {label} account"
        message = ACCOUNT_BODY.format(n=t.get("jobs", 1))
        if dry_run:
            print(f"[dry-run] would push: {title} | {message} | {url}")
            pushed += 1
            continue
        actions = [{"action": "http", "label": "Created ✓", "url": NTFY_BASE + ack_topic(topic),
                    "method": "POST", "body": f"created:{site}", "clear": True}]
        if push_json(topic, title, message, url, actions, ["key"]):
            state["tenants"][site] = now.isoformat()
            save_account_state(state)
            pushed += 1
    rest = todo[max_pushes:]
    summary = False
    if rest and _summary_recent(state, len(rest), now):
        pass  # the same summary went out in the last 24 h
    elif rest:
        text = f"{len(rest)} more companies need an account"
        if dry_run:
            print(f"[dry-run] would push: {text}")
            summary = True
        else:
            summary = push_json(topic, "Accounts needed", text, None, None, ["key"])
            if summary:
                state["summary"] = {"count": len(rest), "at": now.isoformat()}
                save_account_state(state)
    return {"needed": len(needed), "pushed": pushed, "summary_push": summary, "skipped": skipped,
            "skipped_gone": gone, "dry_run": dry_run}


def ack_poll(topic: str, dry_run: bool = False) -> dict:
    """Reads 'created:<tenant>' replies from the ack topic and records the ledger for tenants we pushed."""
    from scripts import apply_tools as at

    state = load_account_state()
    since = state["last_id"] or "168h"
    url = f"{NTFY_BASE}{ack_topic(topic)}/json?poll=1&since={urllib.parse.quote(since, safe='')}"
    res = {"recorded": [], "ignored": 0, "error": False}
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, ValueError, UnicodeError) as exc:
        log.warning("ack poll failed: %s", type(exc).__name__)  # never the URL: it holds the topic
        res["error"] = True
        return res
    last_id = state["last_id"]
    for ln in raw.splitlines():
        try:
            msg = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(msg, dict) or msg.get("event") != "message":
            continue
        if msg.get("id"):
            last_id = str(msg["id"])
        m = ACK_RE.fullmatch(str(msg.get("message", "")).strip())
        if not m or m.group(1) not in state["tenants"]:
            res["ignored"] += 1
            continue
        tenant = m.group(1)
        if tenant in res["recorded"]:
            continue
        at.cmd_account(WORK, tenant, True, dry_run)
        res["recorded"].append(tenant)
        print(f"{'[dry-run] ' if dry_run else ''}account recorded: {tenant}")
    if not dry_run and last_id != state["last_id"]:
        state["last_id"] = last_id
        save_account_state(state)
    return res


def main(argv: list[str] | None = None, sh=None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    p = argparse.ArgumentParser(prog="notify", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("test")
    sp = sub.add_parser("hot")
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("audit")
    sp.add_argument("--file", type=Path, required=True, help="logs/audit-YYYY-MM-DD.md")
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("accounts", help="one push per login site that needs an account")
    sp.add_argument("--max", type=int, default=None)
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("ack-poll", help="record 'created:<site>' replies from the phone")
    sp.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    config.load_env()
    if args.cmd == "test":
        ok = push("JobBot test", "Test push from JobBot (no job data)")
        print("sent" if ok else "not sent (see warning above)")
        return 0
    if args.cmd in ("accounts", "ack-poll"):
        topic = config.env("NTFY_TOPIC")
        if not topic:
            print("NTFY_TOPIC not set")
            return 0
        try:
            if args.cmd == "ack-poll":
                res = ack_poll(topic, args.dry_run)
                print(f"ack-poll: recorded {len(res['recorded'])}, ignored {res['ignored']}")
                return 0
            if sh is None:
                from scripts import apply_tools as at

                sh = at._open_sheet()
            from scripts import apply_tools as at

            needed = at.accounts_needed(q.need_tab(sh, "Jobs").rows, WORK)
            res = notify_accounts(needed, topic, args.max, args.dry_run)
        except Exception as exc:  # noqa: BLE001 - never fail the run
            log.warning("notify %s failed: %s", args.cmd, type(exc).__name__)
            return 0
        print(f"{'[dry-run] ' if args.dry_run else ''}accounts needed {res['needed']}; pushed {res['pushed']}"
              + ("; summary push" if res["summary_push"] else ""))
        return 0
    if not config.env("NTFY_TOPIC") and not webpush.configured():
        log.warning("NTFY_TOPIC is not set; nothing to do")
        return 0
    if args.cmd == "audit":
        counts = audit_counts(args.file)
        if counts is None:
            log.warning("no AUDIT_SUMMARY line in %s; nothing pushed", args.file)
            return 0
        ok = push("Weekly audit", audit_message(*counts), None, args.dry_run)
        print(("[dry-run] " if args.dry_run else "") + ("pushed" if ok else "not pushed"))
        return 0
    try:
        if sh is None:
            from jobbot.sinks.sheet import ensure_tabs, open_sheet

            sh = open_sheet()
            if not args.dry_run:
                ensure_tabs(sh)  # adds the hot / hot_notified columns if the Sheet predates them
        res = notify_hot(sh, args.dry_run)
    except Exception as exc:  # noqa: BLE001 - a push problem must never fail the rating run
        log.warning("notify hot failed: %s", type(exc).__name__)
        return 0
    print(f"{'[dry-run] ' if args.dry_run else ''}hot rows pending {res['hot_pending']}; pushed {res['pushed']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
