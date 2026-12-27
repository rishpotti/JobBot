"""PreToolUse guard for the `applier` subagent. Fails CLOSED: exit 2 blocks, exit 0 allows.

Reads work/apply/current.json (written by `apply_tools prepare`) and enforces the applier's hard rules on every
tool call: command shape, file paths, URLs, uploads and the browser action cap. Set JOBBOT_GUARD_WORK to point at
another work directory (tests). Never logs typed form values.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
from datetime import UTC, datetime
from pathlib import Path

from scripts.guard_helpers import (
    AWAITING_FILE,
    DEFAULT_SHOT_BUDGET,
    _load_calls,
    _read_seq,
    call_budget,
    count_action,
    guard_dir,
    safe_key,
    save_calls,
    session_file,
    url_allowed,
    waiting_for_go,
)

ROOT = Path(__file__).resolve().parent.parent
CHROME = "mcp__claude-in-chrome__"
FREE_CHROME = {"tabs_context_mcp", "read_page", "find", "get_page_text"}
COUNTED_CHROME = {"navigate", "form_input", "file_upload", "computer", "tabs_create_mcp", "tabs_close_mcp"}
# Allow-list of computer actions that cannot press Submit or type: never gated by the go wait. Anything else
# (every click kind, key, type, drag, unknown or missing action) is treated as submit-capable.
READONLY_COMPUTER = {"screenshot", "zoom"}  # also not counted against the action cap
HARMLESS_COMPUTER = READONLY_COMPUTER | {"scroll", "scroll_to", "hover", "wait", "mouse_move"}
APPLY_SUBS = {"check-url", "presubmit", "check", "account-wall", "fill-plan"}
PAGE_FILE = "page.txt"  # the applier's read_page output for `apply_tools fill-plan` (the only file besides result.json)
PAGE_MAX_CHARS = 80_000
CMD_RE = re.compile(
    r"^python -m scripts\.(apply_tools (?P<sub>[a-z][a-z-]*)|sheet (?P<sheet>add-question))(?P<rest>(?: .*)?)$", re.S)
BAD_CHARS = set(";&|><`\n\r")
BAD_SUBSTR = ("${", "$(")
# Arguments may use only these characters: no ( ) { } [ ] % @ ~ $ ; & | < > # or backtick, which PowerShell or a
# shell would treat as subexpressions, variables, splatting, redirection or comments. Questions that contain such
# characters must be reworded by the applier (see applier.md).
ARG_OK = re.compile(r"^[A-Za-z0-9 _:./\\=,'\"?!+-]*$")
URL_SUBS = {"check-url", "account-wall"}  # their URL argument may also carry %XX escapes, # and ~
CD_RE = re.compile(r"(?<![\w.-])cd\s", re.I)  # a cd word, not "...3035cd " at the end of a safe_key
PATH_LIKE = re.compile(r"^(?:[A-Za-z]:[\\/]|[\\/]|~)|[\\/].*\.\w{1,6}$")


def work_dir() -> Path:
    env = os.environ.get("JOBBOT_GUARD_WORK", "").strip()
    return Path(env) if env else ROOT / "work"


def _norm(p: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _inside(p: Path | str, base: Path) -> bool:
    np_, nb = _norm(p), _norm(base)
    return np_ == nb or np_.startswith(nb.rstrip("\\/") + os.sep)


def _resolve(raw: str, root: Path) -> Path:
    # the applier writes Windows paths; treat "\\" as a separator on every OS (a POSIX file name with a literal
    # backslash is not something the applier ever needs)
    raw = raw.replace("\\", "/") if os.sep == "/" else raw
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        p = root / p
    return p.resolve()


def load_current(work: Path) -> dict:
    f = session_file(work, "current.json")
    if not f.is_file():
        raise ValueError(f"no current job: work/apply/{f.name} is missing (run apply_tools prepare)")
    cur = json.loads(f.read_text(encoding="utf-8"))
    if not isinstance(cur, dict) or not all(k in cur for k in ("job_key", "dir", "resume", "job_url", "action_cap")):
        raise ValueError("current.json is malformed")
    return cur


def job_dir(cur: dict, work: Path) -> Path:
    d = (work.parent / str(cur["dir"])).resolve()
    if not _inside(d, (work / "apply").resolve()) or _norm(d) == _norm((work / "apply").resolve()):
        raise ValueError("current.json dir is outside work/apply")
    return d


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)


def check_command(cmd: str, cur: dict, jdir: Path, root: Path) -> tuple[bool, str]:
    cmd = cmd.strip()
    bad = sorted({c for c in cmd if c in BAD_CHARS} - {"\n", "\r"})
    if (bad or "\n" in cmd or "\r" in cmd or any(s in cmd for s in BAD_SUBSTR) or CD_RE.search(cmd)
            or re.search(r"\$[A-Za-z_]", cmd)):
        found = f" ({' '.join(bad)})" if bad else ""
        return False, (f"command contains a chaining, redirection, substitution or cd construct{found}; even inside "
                       "quotes, leave out ; & | < > ` and $")
    m = CMD_RE.match(cmd)
    if not m:
        return False, ("only `python -m scripts.apply_tools <sub> ...` and "
                       "`python -m scripts.sheet add-question ...` are allowed")
    sub = m.group("sub")
    rest = m.group("rest")
    probe = re.sub(r"%[0-9A-Fa-f]{2}", "", rest).replace("#", "").replace("~", "") if sub in URL_SUBS else rest
    odd = sorted({c for c in probe if not ARG_OK.match(c)})
    if odd:
        return False, ("argument contains characters that are not allowed (" + " ".join(odd) + "); use only letters, "
                       "digits, spaces and _ : . / \\ = , ' \" ? ! + -, e.g. reword a question without brackets")
    if sub is not None and sub not in APPLY_SUBS:
        return False, f"apply_tools {sub} is not allowed for the applier"
    try:
        tokens = [t.strip("\"'") for t in shlex.split(m.group("rest"), posix=False)]
    except ValueError:
        return False, "unparseable command"
    if any(t.split("=", 1)[0] in ("--work-dir", "--apps-dir") for t in tokens):
        return False, "--work-dir/--apps-dir are not allowed"
    if sub is not None:
        positional = [t for t in tokens if not t.startswith("--")]
        if sub in ("check-url", "account-wall", "fill-plan"):
            positional = positional[:1]
            if positional and positional[0] not in (jdir.name, safe_key(cur["job_key"]), cur["job_key"]) \
                    and not _inside(_resolve(positional[0], root), jdir):
                return False, "target is not the current job"
        else:
            for t in positional:
                if (PATH_LIKE.search(t) or t.endswith((".json", ".md"))) and not _inside(_resolve(t, root), jdir):
                    return False, f"path {t!r} is outside the job dir"
    for t in tokens:
        if ".." in t.replace("\\", "/").split("/"):
            return False, "path traversal is not allowed"
        if re.search(r"work[\\/]+apply", t, re.I) and not _inside(_resolve(t, root), jdir):
            return False, f"path {t!r} is outside the job dir"
    for hit in re.findall(r"work[\\/]+apply[^\s\"']*", cmd, re.I):
        if not _inside(_resolve(hit, root), jdir):
            return False, f"path {hit!r} is outside the job dir"
    return True, "command allowed"


def check_upload(inp: dict, cur: dict) -> tuple[bool, str]:
    allowed = {_norm(cur["resume"])}
    if cur.get("cover"):
        allowed.add(_norm(cur["cover"]))
    found = [s for s in _strings(inp) if PATH_LIKE.search(s)]
    if not found:
        return False, "file_upload without a verifiable file path"
    for s in found:
        if _norm(s) not in allowed:
            return False, "file_upload path is not the current resume or cover letter"
    return True, "upload of packet file"


def check_chrome(tool: str, inp: dict, cur: dict, jdir: Path, work: Path) -> tuple[bool, str]:
    name = tool[len(CHROME):]
    if name in FREE_CHROME:
        return True, "read-only browser tool"
    if name not in COUNTED_CHROME:
        return False, f"browser tool {name} is not allowed"
    if name == "tabs_close_mcp":
        return True, "closing a tab"  # cleanup is never capped
    action = str(inp.get("action", "")).lower()
    if name == "computer" and (inp.get("tabId") is None or str(inp.get("tabId")).strip() == ""):
        return False, "computer call without tabId: pass the tabId of the form tab (see tabs_context_mcp)"
    gdir = guard_dir(work, jdir.name)
    budget = _shot_budget(cur)
    if name == "computer" and action == "screenshot" and inp.get("save_to_disk") is True:
        ok, why = _go_screenshot(gdir, cur)
        if ok:
            return True, why
    if name == "computer" and action in READONLY_COMPUTER:
        ok, why, state = call_budget(gdir, name, inp, budget)
        if ok:
            save_calls(gdir, state)
        return ok, why
    if name == "computer" and action not in HARMLESS_COMPUTER and waiting_for_go(gdir):
        return False, "waiting for the user's go: no clicks or typing after awaiting_go until the supervisor records it"
    url = inp.get("url")
    if url is not None and not (name == "navigate" and str(url).strip().lower() in ("back", "forward")):
        ok, why = url_allowed(str(url), str(cur["job_url"]), str(cur.get("ats", "")))
        if not ok:
            return False, f"url denied: {why}"
    if name == "file_upload":
        ok, why = check_upload(inp, cur)
        if not ok:
            return False, why
    ok, why, state = call_budget(gdir, name, inp, budget)
    if not ok:
        return False, why
    ok, why = count_action(gdir, int(cur["action_cap"]))
    if ok:
        save_calls(gdir, state)
    return ok, why


def _go_screenshot(gdir: Path, cur: dict) -> tuple[bool, str]:
    """Phone mode only: the one screenshot saved to disk per awaiting_go stamp (the user sees it in the approval). It
    is read-only, not a click, and does not use the per-job screenshot budget; nothing else is loosened. A second one
    in the same state falls through to the ordinary screenshot budget."""
    if cur.get("approval_channel") != "app" or not waiting_for_go(gdir):
        return False, "not the phone-mode screenshot"
    seq = _read_seq(gdir / AWAITING_FILE)
    st = _load_calls(gdir)
    if seq is None or st.get("go_shot_seq") == seq:
        return False, "already taken for this awaiting_go"
    save_calls(gdir, {**st, "go_shot_seq": seq})
    return True, "approval screenshot at awaiting_go"


def _shot_budget(cur: dict) -> int:
    v = cur.get("screenshot_budget", DEFAULT_SHOT_BUDGET)
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else DEFAULT_SHOT_BUDGET


def decide(payload: dict, work: Path | None = None) -> tuple[bool, str]:
    """Returns (allow, reason). Raises on anything unexpected (caller fails closed)."""
    work = (work or work_dir()).resolve()
    root = work.parent
    tool = payload.get("tool_name")
    inp = payload.get("tool_input")
    if not isinstance(tool, str) or not isinstance(inp, dict):
        raise ValueError("malformed hook payload")
    cur = load_current(work)
    jdir = job_dir(cur, work)
    if tool in ("Bash", "PowerShell"):
        if "scripts.approvals" in re.sub(r"[\s\"'^`]+", "", str(inp.get("command", ""))):
            return False, "the applier never calls scripts.approvals; the supervisor asks the user"
        return check_command(str(inp.get("command", "")), cur, jdir, root)
    if tool in ("Write", "Edit", "Read"):
        raw = inp.get("file_path")
        if not isinstance(raw, str) or not raw:
            return False, f"{tool} without file_path"
        target = _resolve(raw, root)
        if tool == "Read":
            if _inside(target, jdir):
                return True, "Read inside job dir"
            return False, "Read outside the current job dir is not allowed"
        # Write/Edit: the applier's outputs are result.json and page.txt (read_page text for `apply_tools fill-plan`,
        # size-capped). Everything else in the job dir (packet.md, claim.json, presubmit.md, ...) and everything
        # outside it, including the guard state, is denied.
        if _norm(target) == _norm(jdir / "result.json"):
            return True, f"{tool} of result.json"
        if _norm(target) == _norm(jdir / PAGE_FILE):
            if len(str(inp.get("content", inp.get("new_string", "")))) > PAGE_MAX_CHARS:
                return False, f"{PAGE_FILE} is limited to {PAGE_MAX_CHARS} characters"
            return True, f"{tool} of {PAGE_FILE}"
        return False, f"{tool} is limited to the job's result.json and {PAGE_FILE}"
    if tool.startswith(CHROME):
        return check_chrome(tool, inp, cur, jdir, work)
    if tool == "SubagentHandback":  # the final report back to the supervising session
        return True, "report to supervisor"
    return False, f"tool {tool} is not allowed for the applier"


CHROME_ACTIONS = {"navigate": "navigate", "form_input": "form_input", "read_page": "read_page", "find": "find",
                  "file_upload": "upload", "get_page_text": "get_page_text", "tabs_context_mcp": "tabs",
                  "tabs_create_mcp": "tabs", "tabs_close_mcp": "tabs"}
COMPUTER_ACTIONS = {"screenshot": "screenshot", "zoom": "screenshot", "left_click": "click", "right_click": "click",
                    "double_click": "click", "triple_click": "click", "middle_click": "click", "click": "click",
                    "type": "type", "key": "type", "scroll": "other", "mouse_move": "other"}
LOG_SUB_RE = re.compile(r"^\s*python -m scripts\.(?:apply_tools|sheet) ([a-z][a-z-]*)")


def _host_only(url) -> str:
    """Host of an http(s) URL, nothing else (no path, query, port or userinfo)."""
    try:
        from urllib.parse import urlparse

        p = urlparse(str(url).strip())
        return (p.hostname or "").lower() if p.scheme.lower() in ("http", "https") else ""
    except ValueError:
        return ""


def describe_call(tool: str, inp: dict | None) -> dict:
    """Audit fields for one call: action kind, host (navigations only) and the apply_tools/sheet subcommand name.
    Never returns typed text, form values, file contents, URL paths or queries."""
    inp = inp if isinstance(inp, dict) else {}
    out: dict = {}
    if tool.startswith(CHROME):
        name = tool[len(CHROME):]
        if name == "computer":
            out["action"] = COMPUTER_ACTIONS.get(str(inp.get("action", "")).lower(), "other")
        else:
            out["action"] = CHROME_ACTIONS.get(name, "other")
        if name in ("navigate", "tabs_create_mcp") and inp.get("url") is not None:
            host = _host_only(inp.get("url"))
            if host:
                out["host"] = host
    elif tool in ("Bash", "PowerShell"):
        out["action"] = "bash"
        m = LOG_SUB_RE.match(str(inp.get("command", "")))
        if m:
            out["sub"] = m.group(1)
    elif tool == "Read":
        out["action"] = "read"
    elif tool in ("Write", "Edit"):
        out["action"] = "write"
    else:
        out["action"] = "other"
    return out


def _log(work: Path, tool: str, allow: bool, reason: str, inp: dict | None = None) -> None:
    try:
        cur = load_current(work)
        d = job_dir(cur, work)
        line = {"ts": datetime.now(UTC).isoformat(timespec="seconds"), "tool": tool,
                "decision": "allow" if allow else "deny", "reason": reason[:300], **describe_call(tool, inp)}
        if not allow and tool in ("Bash", "PowerShell") and isinstance(inp, dict):
            line["command"] = str(inp.get("command", ""))[:200]  # what was refused, for the efficiency audit
        with (d / "guard.log").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - logging must never change the decision
        pass


def main() -> int:
    try:
        sys.path.insert(0, str(ROOT))
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict):
            raise ValueError("payload is not an object")
        work = work_dir().resolve()
        allow, reason = decide(payload, work)
        _log(work, str(payload.get("tool_name")), allow, reason, payload.get("tool_input"))
        if allow:
            return 0
        print(f"applier_guard: blocked: {reason}", file=sys.stderr)
        return 2
    except BaseException as exc:  # noqa: BLE001 - fail closed
        try:
            print(f"applier_guard error: {type(exc).__name__}: {exc}", file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
        return 2


if __name__ == "__main__":
    sys.exit(main())
