"""In-app approvals for phone mode: the apply session asks the user a question (or for the go on a Submit) as an
`approvals` row, the user answers in the web app, the session waits for that answer. Only the web app answers: this
CLI has no `answer` command, and the database refuses the agent role any change to a verdict (the submit gate then
checks the go in the database at click time, see scripts/submit_gate.py).

    python -m scripts.approvals ask KEY --kind submit|question|confirm --title T (--body T | --body-file F)
                                    [--options "a|b"] [--screenshot PNG] [--expires-min 120] [--dry-run]
                                    prints {"approval_id": N}; pushes to the phone (ntfy) with a link to the approval
    python -m scripts.approvals wait ID [--timeout 100] [--poll 5] [--dry-run]
                                    prints {"status","verdict","answer"}; exit 0 answered, 3 still pending (call again;
                                    the 100 s default is under the Bash tool's 2-minute limit), 4 expired/cancelled
    python -m scripts.approvals show ID
                                    prints the row (debug)

Env: JOBBOT_COMMAND_ID links the approval to the command that started the session; JOBBOT_APP_URL (the web app's
address) turns the push into a tap-to-open link JOBBOT_APP_URL/approvals/<id>.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobbot import config  # noqa: E402
from jobbot.store import remote  # noqa: E402

MAX_BODY = 20000
MAX_TITLE = 300
MIMES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
EXIT_PENDING, EXIT_CLOSED = 3, 4
EXPIRES_MIN = (5, 240)
DEFAULT_TIMEOUT = 100  # seconds: under the Bash tool's 2-minute default, so a wait is never killed mid-call
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def _looks_like_image(data: bytes) -> bool:
    """The path comes from the applier's result.json (untrusted): only real image bytes are ever uploaded."""
    return (data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff")
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"))


def clean_title(title: str) -> str:
    """Control characters out (they would reach the push notification), trimmed, at most MAX_TITLE characters."""
    return CONTROL_RE.sub(" ", title).strip()[:MAX_TITLE]


def _apply_root() -> Path:
    env = os.environ.get("JOBBOT_GUARD_WORK", "").strip()  # the same work dir override the guards use (tests)
    return ((Path(env) if env else Path(__file__).resolve().parent.parent / "work") / "apply").resolve()


def _inside(p: Path, base: Path) -> bool:
    try:
        p.resolve().relative_to(base)
        return True
    except (OSError, ValueError):
        return False


def _recorded_screenshot(job_key: str | None) -> Path | None:
    """The screenshot_path the applier recorded in the job's result.json (None when there is none)."""
    if not job_key:
        return None
    try:
        from scripts.guard_helpers import safe_key

        data = json.loads((_apply_root() / safe_key(job_key) / "result.json").read_text(encoding="utf-8"))
        raw = data.get("screenshot_path")
        return Path(raw).resolve() if isinstance(raw, str) and raw else None
    except (OSError, ValueError, ImportError, AttributeError):
        return None


def read_screenshot(path: str | None, job_key: str | None = None) -> tuple[bytes | None, str]:
    """(bytes, mime) of the screenshot file; (None, "") with a warning when it is missing, too big or not an image.
    Only a file under work/apply/ or the path recorded in the job's result.json is read."""
    if not path:
        return None, ""
    p = Path(path)
    try:
        allowed = _inside(p, _apply_root()) or _recorded_screenshot(job_key) == p.resolve()
    except OSError:
        allowed = False
    if not allowed:
        _warn(f"screenshot {p.name} is outside work/apply/ and not the job's recorded screenshot; asking without it")
        return None, ""
    mime = MIMES.get(p.suffix.lower())
    if mime is None:
        _warn(f"screenshot {p.name} is not png/jpg/jpeg/webp; asking without it")
        return None, ""
    try:
        if not p.is_file():
            _warn(f"screenshot {p.name} not found; asking without it")
            return None, ""
        if p.stat().st_size > remote.MAX_SCREENSHOT:
            _warn(f"screenshot {p.name} is larger than {remote.MAX_SCREENSHOT} bytes; asking without it")
            return None, ""
        data = p.read_bytes()
        if not _looks_like_image(data):
            _warn(f"screenshot {p.name} is not an image file; asking without it")
            return None, ""
        return data, mime
    except OSError as e:
        _warn(f"screenshot {p.name} unreadable ({e}); asking without it")
        return None, ""


def read_body(body: str | None, body_file: Path | None) -> str:
    if body_file is not None:
        if not _inside(Path(body_file), _apply_root()):
            raise ValueError("--body-file must be a file under work/apply/")
        try:
            text = Path(body_file).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            _warn(f"body file unreadable ({e}); asking with an empty body")
            text = ""
    else:
        text = body or ""
    return text[:MAX_BODY]


def push_for(kind: str, title: str, approval_id: int, dry_run: bool = False) -> bool:
    from scripts import notify

    base = config.env("JOBBOT_APP_URL").rstrip("/")
    url = f"{base}/approvals/{approval_id}" if base else None
    head = f"JobBot: approve {title}" if kind == "submit" else "JobBot: question"
    msg = "Tap to review and answer" if kind == "submit" else title
    return notify.push(head, msg, url, dry_run)


def command_id() -> int | None:
    raw = config.env("JOBBOT_COMMAND_ID")
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        _warn(f"JOBBOT_COMMAND_ID={raw!r} is not a number; ignored")
        return None


def cmd_ask(args) -> int:
    if not EXPIRES_MIN[0] <= args.expires_min <= EXPIRES_MIN[1]:
        raise ValueError(f"--expires-min must be {EXPIRES_MIN[0]} to {EXPIRES_MIN[1]}")
    title = clean_title(args.title)
    body = read_body(args.body, args.body_file)
    options = [o.strip() for o in (args.options or "").split("|") if o.strip()]
    shot, mime = read_screenshot(args.screenshot, args.job_key)
    if args.dry_run:
        print(json.dumps({"approval_id": 0, "dry_run": True, "kind": args.kind, "title": title,
                          "body_chars": len(body), "options": options, "screenshot": shot is not None}))
        push_for(args.kind, title, 0, dry_run=True)
        return 0
    aid = remote.create_approval(args.job_key, args.kind, title, body, options=options, command_id=command_id(),
                                 screenshot=shot, mime=mime or "image/png", expires_minutes=args.expires_min)
    print(json.dumps({"approval_id": aid}))
    push_for(args.kind, title, aid)  # best effort: never raises; the approval exists either way
    return 0


def _expired(row: dict) -> bool:
    try:
        return datetime.fromisoformat(str(row["expires_at"]).replace("Z", "+00:00")) <= datetime.now(UTC)
    except (KeyError, ValueError):
        return False


def _summary(row: dict) -> dict:
    return {"status": row["status"], "verdict": row.get("verdict"), "answer": row.get("answer", "")}


def cmd_wait(args) -> int:
    if args.dry_run:
        print(json.dumps({"status": "dry_run", "verdict": None, "answer": ""}))
        return 0
    deadline = time.monotonic() + max(0, args.timeout)
    while True:
        row = remote.approval_status(args.approval_id)
        if row["status"] == "answered":
            print(json.dumps(_summary(row)))
            return 0
        if row["status"] in ("expired", "cancelled") or (row["status"] == "pending" and _expired(row)):
            print(json.dumps({**_summary(row), "status": row["status"] if row["status"] != "pending" else "expired"}))
            return EXIT_CLOSED
        if time.monotonic() >= deadline:
            print(json.dumps(_summary(row)))
            return EXIT_PENDING
        time.sleep(max(0.1, min(args.poll, deadline - time.monotonic())))


def cmd_show(args) -> int:
    row = remote.get_approval(args.approval_id)
    print(json.dumps({k: v for k, v in row.items() if not isinstance(v, (bytes, memoryview))}, ensure_ascii=False,
                     indent=2, default=str))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="approvals", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("ask", help="create an approval and push to the phone")
    sp.add_argument("job_key")
    sp.add_argument("--kind", required=True, choices=["submit", "question", "confirm"])
    sp.add_argument("--title", required=True)
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--body")
    g.add_argument("--body-file", type=Path)
    sp.add_argument("--options", help='choices for question/confirm, "a|b"')
    sp.add_argument("--screenshot", help="png/jpg/jpeg/webp file of the filled form (max 1.5 MB)")
    sp.add_argument("--expires-min", type=int, default=120)
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("wait", help="poll until the user answers (exit 0), the timeout passes (3) or it closes (4)")
    sp.add_argument("approval_id", type=int)
    sp.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    sp.add_argument("--poll", type=float, default=5)
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("show", help="print one approval row (debug)")
    sp.add_argument("approval_id", type=int)
    return p


def main(argv: list[str] | None = None) -> int:
    config.utf8_stdio()
    args = build_parser().parse_args(argv)
    config.load_env()
    try:
        return {"ask": cmd_ask, "wait": cmd_wait, "show": cmd_show}[args.cmd](args)
    except (RuntimeError, LookupError, ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 - database errors: stop with a message, never a traceback with a DSN
        print(f"error: {type(e).__name__}: {str(e)[:300]}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
