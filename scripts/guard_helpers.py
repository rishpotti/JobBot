"""Light helpers shared by the applier guard and apply_tools: the per-job key and the URL allow-list.

Imports only the standard library (no jobqueue, gspread or jobbot.config), so the PreToolUse hook starts fast and
cannot be broken by a config problem. apply_tools and rating_tools re-export these names.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

KNOWN_ATS_DOMAINS = (
    "greenhouse.io", "lever.co", "ashbyhq.com", "myworkdayjobs.com", "myworkdaysite.com", "workday.com",
    "smartrecruiters.com", "workable.com", "icims.com", "taleo.net", "successfactors.com", "successfactors.eu",
    "jobvite.com", "bamboohr.com", "recruitee.com", "teamtailor.com", "personio.de", "personio.com", "breezy.hr",
    "jazzhr.com", "applytojob.com", "rippling.com", "dover.com", "wellfound.com", "ycombinator.com",
    "workatastartup.com",
)
MAIL_HOST = "mail.google.com"  # always denied in the browser
SECOND_LEVEL = {"co", "com", "org", "gov", "ac", "net", "edu"}


def safe_key(job_key: str) -> str:
    """Short filesystem-safe name: sanitized prefix (<= 40 chars) + "_" + 8 hex of sha1(job_key). Collision-free in
    practice ('workday:acme:R_1' and 'workday:acme:R1' differ). The one source of truth for per-job paths
    (rating_tools.safe_key is the same function; a test keeps them equal)."""
    raw = str(job_key or "job")
    prefix = re.sub(r"[^A-Za-z0-9\-_.]", "", raw)[:40].strip(".") or "job"
    return f"{prefix}_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:8]}"


# ── per-session files ────────────────────────────────────────────────────────
# Apply sessions can run in parallel. Each one (scripts/apply_session.ps1) sets JOBBOT_APPLY_SESSION, and the
# shared scratch files work/apply/current.json and work/apply/claim.json become current-<id>.json and
# claim-<id>.json, so one session's prepare never repoints another session's guard. Unset: the shared names.

SESSION_ENV = "JOBBOT_APPLY_SESSION"
_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
SESSION_FILES = ("current.json", "claim.json")


def session_id() -> str:
    """This apply session's id, or "" (unset or not a plain token: fall back to the shared files)."""
    sid = os.environ.get(SESSION_ENV, "").strip()
    return sid if _SESSION_RE.match(sid) else ""


def _session_name(name: str) -> str:
    sid = session_id()
    if not sid or name not in SESSION_FILES:
        return name
    p = Path(name)
    return f"{p.stem}-{sid}{p.suffix}"


def session_file(work: Path, name: str) -> Path:
    """work/apply/<name>, or this session's copy of it (current.json -> current-<id>.json)."""
    return work / "apply" / _session_name(name)


def session_path(path: Path) -> Path:
    """Maps a path to work/apply/claim.json or current.json onto this session's copy; any other path is unchanged."""
    p = Path(path)
    if p.parent.name == "apply" and p.parent.parent.name == "work":
        return p.with_name(_session_name(p.name))
    return p


# ── URL allow-list ───────────────────────────────────────────────────────────

def _norm_host(host: str) -> str:
    """Lowercased, trailing-dot-stripped, IDNA-encoded host; "" when it cannot be encoded."""
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return ""
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return ""


def _host(url: str) -> str:
    try:
        return _norm_host(urlparse(url).hostname or "")
    except ValueError:
        return ""


def registrable(host: str) -> str:
    """Last two labels of a host; three for co.uk / com.au style suffixes."""
    labels = [x for x in host.split(".") if x]
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _under(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*")


def url_allowed(url: str, job_url: str, ats: str) -> tuple[bool, str]:
    """Strict: Chrome treats backslash as slash and ignores tabs/newlines, so anything odd is refused outright."""
    if not isinstance(url, str) or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in url):
        return False, "URL contains a backslash, whitespace or control character"
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return False, "unparseable URL"
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return False, f"scheme {scheme or 'none'!r} not allowed"
    if "@" in parsed.netloc:
        return False, "URL with userinfo is not allowed"
    if port not in (None, 80, 443):
        return False, f"port {port} is not allowed"
    raw_host = (parsed.hostname or "").rstrip(".")
    if not raw_host:
        return False, "URL has no host"
    host = _norm_host(raw_host)
    if not host:
        return False, "host is not IDNA-encodable"
    if "[" in parsed.netloc or not HOST_RE.fullmatch(host):
        return False, "host is not a plain DNS name"
    try:
        ipaddress.ip_address(host)
        return False, "IP-literal hosts are not allowed"
    except ValueError:
        pass
    if host.rsplit(".", 1)[-1].isdigit():
        return False, "numeric host is not allowed"
    if _under(host, "linkedin.com"):
        return False, "linkedin.com is never allowed"
    if _under(host, MAIL_HOST):
        return False, "mail is read by the supervisor via the Gmail connector, never in the browser"
    job_host = _host(job_url)
    if job_host and registrable(host) == registrable(job_host):
        return True, "same domain as the job posting"
    for dom in KNOWN_ATS_DOMAINS:
        if _under(host, dom):
            return True, f"known ATS domain {dom}"
    return False, f"{host} is not the job's domain or a known ATS domain"


# ── guard state: the go gate and the action counter ──────────────────────────
# Lives in work/apply/.guard/<job dir name>/, outside the job dir. The applier may write only <job dir>/result.json
# (applier_guard denies every other Write/Edit and the allowed commands never touch this folder), so it can neither
# clear the go gate nor reset the cap. Only apply_tools (prepare, presubmit, approve) and the guard itself write here.
GUARD_SUBDIR = ".guard"
AWAITING_FILE = "awaiting.json"   # stamped by `apply_tools presubmit`: {"seq": n, "ts": ...}; n grows on every stamp
GO_MARKER = "go.ok"                # written by `apply_tools approve`: {"seq": <awaiting seq it answers>, "kind": ...}
COUNT_FILE = "actions.count"
SUBMIT_FILE = "submit.armed"       # written by `apply_tools approve --submit|--probe`: the ONE click the supervisor
                                   # may make (submit_gate.py turns it into a permission prompt, then consumes it)
SUBMIT_TTL_S = 15 * 60
APPROVAL_CHANNEL_ENV = "JOBBOT_APPROVAL_CHANNEL"  # "app" = phone mode: the go is an in-app approval row
REF_RE = re.compile(r"^ref_[0-9]{1,7}$")


def approval_channel() -> str:
    """"app" in phone mode (the laptop agent sets the env var for the session), else "chat"."""
    return "app" if os.environ.get(APPROVAL_CHANNEL_ENV, "").strip().lower() == "app" else "chat"


def arm_submit(work: Path, job_dir_name: str, armed: dict) -> None:
    gdir = guard_dir(work, job_dir_name)
    gdir.mkdir(parents=True, exist_ok=True)
    (gdir / SUBMIT_FILE).write_text(
        json.dumps({**armed, "ts": datetime.now(UTC).isoformat(timespec="seconds")}), encoding="utf-8")


def take_armed(work: Path, action: str, tab_id, ref: str) -> dict | None:
    """The armed click that matches exactly (action, tabId, ref, not older than SUBMIT_TTL_S), removed so it is used
    once; None when nothing matches (stale or mismatched files are left alone)."""
    root = work / "apply" / GUARD_SUBDIR
    if not root.is_dir():
        return None
    now = datetime.now(UTC)
    for f in sorted(root.glob(f"*/{SUBMIT_FILE}")):
        try:
            a = json.loads(f.read_text(encoding="utf-8"))
            age = (now - datetime.fromisoformat(a["ts"])).total_seconds()
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if (0 <= age <= SUBMIT_TTL_S and a.get("action") == action and str(a.get("tab_id")) == str(tab_id)
                and a.get("ref") == ref):
            f.unlink(missing_ok=True)
            return a
    return None


def guard_dir(work: Path, job_dir_name: str) -> Path:
    return Path(work) / "apply" / GUARD_SUBDIR / job_dir_name


def _read_seq(path: Path) -> int | None:
    try:
        v = json.loads(path.read_text(encoding="utf-8")).get("seq")
    except (OSError, ValueError, AttributeError):
        return None
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def waiting_for_go(gdir: Path) -> bool:
    """True once presubmit stamped the job and no approval answers the latest stamp. Fail closed: a stamp that
    cannot be read counts as waiting."""
    aw = gdir / AWAITING_FILE
    if not aw.exists():
        return False
    seq = _read_seq(aw)
    return seq is None or _read_seq(gdir / GO_MARKER) != seq


def stamp_awaiting(work: Path, job_dir_name: str) -> int:
    gdir = guard_dir(work, job_dir_name)
    gdir.mkdir(parents=True, exist_ok=True)
    seq = (_read_seq(gdir / AWAITING_FILE) or 0) + 1
    (gdir / AWAITING_FILE).write_text(
        json.dumps({"seq": seq, "ts": datetime.now(UTC).isoformat(timespec="seconds")}), encoding="utf-8")
    return seq


def record_go(work: Path, job_dir_name: str, kind: str) -> bool:
    """Answer the latest awaiting stamp. False when nothing is waiting."""
    gdir = guard_dir(work, job_dir_name)
    seq = _read_seq(gdir / AWAITING_FILE)
    if seq is None:
        return False
    (gdir / GO_MARKER).write_text(
        json.dumps({"seq": seq, "kind": kind, "ts": datetime.now(UTC).isoformat(timespec="seconds")}),
        encoding="utf-8")
    return True


def reset_guard(work: Path, job_dir_name: str) -> None:
    """A new attempt starts from zero: no stamp, no approval, counter 0."""
    gdir = guard_dir(work, job_dir_name)
    shutil.rmtree(gdir, ignore_errors=True)
    gdir.mkdir(parents=True, exist_ok=True)


# ── budgets: screenshots, repeated calls, Backspace/Delete ───────────────────
# Per job (reset_guard wipes the folder at prepare, so a long Workday form gets a fresh budget on every job and every
# attempt). Screenshots are the biggest token cost: each one stays in the conversation and is re-sent on every turn.

CALLS_FILE = "calls.json"
DEFAULT_SHOT_BUDGET = 8
REPEAT_LIMIT = 3  # the third identical state-changing call in a row is blocked
SHOT_ACTIONS = ("screenshot", "zoom")
NEUTRAL_COMPUTER = ("scroll", "scroll_to", "hover", "wait", "mouse_move") + SHOT_ACTIONS
DELETE_KEYS = ("backspace", "delete", "del")


def _load_calls(gdir: Path) -> dict:
    try:
        d = json.loads((gdir / CALLS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _is_delete_key(inp: dict) -> bool:
    raw = f"{inp.get('text', '')} {inp.get('key', '')}"
    return any(t in DELETE_KEYS for t in re.split(r"[\s+,]+", raw.lower()) if t)


def call_budget(gdir: Path, name: str, inp: dict, shot_budget: int = DEFAULT_SHOT_BUDGET) -> tuple[bool, str, dict]:
    """Judges one browser call against the per-job budgets. Returns (allow, reason, new_state); the caller writes
    the state with `save_calls` only after every other check passed, so a blocked call is never recorded."""
    st = _load_calls(gdir)
    action = str(inp.get("action", "")).lower() if name == "computer" else ""
    if name == "computer" and action in SHOT_ACTIONS:
        n = int(st.get("shots", 0) or 0)
        if n + 1 > shot_budget:
            return False, (f"screenshot budget used up ({shot_budget} for this job): use find or read_page to inspect "
                           "the page; if a screenshot is truly the only way, stop needs_human"), st
        return True, f"screenshot {n + 1}/{shot_budget}", {**st, "shots": n + 1}
    if name == "tabs_create_mcp" or name == "tabs_close_mcp" or (name == "computer" and action in NEUTRAL_COMPUTER):
        return True, "no budget", st
    kind = "type" if (name == "computer" and action == "type") else "other"
    if name == "computer" and action == "key" and _is_delete_key(inp):
        if st.get("last_kind") != "type":
            return False, ("Backspace/Delete is allowed only right after typing text (on an empty box it deletes "
                           "chips or entries already added). To clear a box, select all with ctrl+a and type the "
                           "new text over it"), st
        kind = "delete"
    sig = json.dumps({"t": name, **inp}, sort_keys=True, default=str, ensure_ascii=False)
    recent = [x for x in st.get("recent", []) if isinstance(x, str)][-(REPEAT_LIMIT - 1):]
    if len(recent) >= REPEAT_LIMIT - 1 and all(x == sig for x in recent):
        return False, (f"the same call was already made {REPEAT_LIMIT - 1} times in a row and changed nothing: "
                       "read the page again (read_page or find) and use a different ref or approach, "
                       "or stop needs_human"), st
    return True, "within budget", {**st, "recent": (recent + [sig])[-(REPEAT_LIMIT - 1):], "last_kind": kind}


def save_calls(gdir: Path, state: dict) -> None:
    gdir.mkdir(parents=True, exist_ok=True)
    (gdir / CALLS_FILE).write_text(json.dumps(state), encoding="utf-8")


def count_action(gdir: Path, cap: int) -> tuple[bool, str]:
    f = gdir / COUNT_FILE
    try:
        n = int(f.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        n = 0
    if n + 1 > cap:
        return False, "action cap reached: stop and return needs_human"
    gdir.mkdir(parents=True, exist_ok=True)
    f.write_text(str(n + 1), encoding="utf-8")
    return True, f"action {n + 1}/{cap}"
