"""Web push to the phone's installed app (the second channel next to ntfy). The browser registers a subscription
through the web app (Settings > Notifications on this device); this script, on the laptop, sends to it. The payload is
a title, a short message and a URL only: never a description or candidate data.

    python -m scripts.webpush keygen [--rotate] [--env-file PATH] [--key-file PATH] [--dry-run]
                                      creates the VAPID key pair: VAPID_PRIVATE_KEY and VAPID_PUBLIC_KEY go to .env
                                      (the private key never leaves it), the public key also to web/src/push-key.ts
                                      (public by design; commit it and release the web app). Refuses to overwrite
                                      an existing key unless --rotate (rotating invalidates every subscription:
                                      turn notifications on again on each device).
    python -m scripts.webpush send --title T --message M [--url U] [--dry-run]
    python -m scripts.webpush test [--dry-run]       one test push to every subscription of the owner

The sender reads the owner's subscriptions as the `jobbot_agent` role (JOBBOT_PG_DSN), sends with TTL 1 day, urgency
normal, stamps last_ok_at, and deletes endpoints the push service says are gone (404/410) or that failed 10 times in a
row. `send` never raises. Optional env: VAPID_SUBJECT (a mailto: or https: contact for the push services; default
JOBBOT_APP_URL when https). One of the two is required: some push services reject a placeholder contact.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import db  # noqa: E402

log = logging.getLogger("jobbot.webpush")
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_KEY_FILE = ROOT / "web" / "src" / "push-key.ts"
PRIVATE_ENV = "VAPID_PRIVATE_KEY"
PUBLIC_ENV = "VAPID_PUBLIC_KEY"
TTL_SECONDS = 86_400
MAX_FAILURES = 10
PUSH_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com")
PUSH_SUFFIXES = (".push.apple.com", ".notify.windows.com", ".wns.windows.com")
_KEY_RE = re.compile(r"VAPID_PUBLIC_KEY\s*=\s*'([^']*)'")


def configured() -> bool:
    """True when the private key and the agent's database login are both in the environment."""
    return bool(os.environ.get(PRIVATE_ENV, "").strip() and os.environ.get(db.AGENT_ENV, "").strip())


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def generate_keys() -> tuple[str, str]:
    """(private, public): both URL-safe base64 without padding. The private key is the raw 32-byte scalar (what
    pywebpush/py-vapid read back), the public key the 65-byte uncompressed point the browser needs."""
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid

    v = Vapid()
    v.generate_keys()
    private = v.private_key.private_numbers().private_value.to_bytes(32, "big")
    public = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return _b64url(private), _b64url(public)


def key_file_text(public_key: str) -> str:
    return ("// The VAPID public key for web push (public by design; written by `python -m scripts.webpush keygen`).\n"
            "// Empty means push is not set up yet: Settings then says so.\n"
            f"export const VAPID_PUBLIC_KEY = '{public_key}';\n")


def current_public_key(key_file: Path) -> str:
    try:
        m = _KEY_RE.search(key_file.read_text(encoding="utf-8"))
    except OSError:
        return ""
    return m.group(1) if m else ""


def keygen(env_file: Path = db.DEFAULT_ENV, key_file: Path = DEFAULT_KEY_FILE, rotate: bool = False,
           dry_run: bool = False) -> int:
    existing = bool(db.read_env_file(env_file).get(PRIVATE_ENV, "").strip())
    if (existing or current_public_key(key_file)) and not rotate:
        print("A VAPID key already exists; nothing changed. --rotate makes a new one "
              "(every device must then turn notifications on again).")
        return 1
    if dry_run:
        print(f"[dry-run] would write {PRIVATE_ENV} and {PUBLIC_ENV} to the env file and the public key to "
              f"{key_file.name}")
        return 0
    private, public = generate_keys()
    db.set_env_var(env_file, PRIVATE_ENV, private)
    db.set_env_var(env_file, PUBLIC_ENV, public)
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text(key_file_text(public), encoding="utf-8")
    print(f"VAPID key pair created: {PRIVATE_ENV} and {PUBLIC_ENV} written to the env file, public key written to "
          f"{key_file.name} (commit it and release the web app, then turn notifications on in Settings).")
    return 0


# ── sending ─────────────────────────────────────────────────────────────────────────────────────────────────────

def _subject() -> str:
    """The VAPID contact: VAPID_SUBJECT (mailto: or https:) or an https JOBBOT_APP_URL; "" when neither is set."""
    explicit = os.environ.get("VAPID_SUBJECT", "").strip()
    if explicit:
        return explicit if explicit.startswith(("mailto:", "https://")) else ""
    app = os.environ.get("JOBBOT_APP_URL", "").strip()
    return app if app.startswith("https://") else ""


def allowed_endpoint(endpoint: str) -> bool:
    """True for an https URL on a known push service: no userinfo, no port but 443 (mirrors save_push_subscription)."""
    try:
        u = urlsplit((endpoint or "").strip())
        host, port = (u.hostname or "").lower(), u.port
    except ValueError:
        return False
    if u.scheme != "https" or u.username is not None or u.password is not None or port not in (None, 443):
        return False
    return host in PUSH_HOSTS or any(host.endswith(sfx) and len(host) > len(sfx) for sfx in PUSH_SUFFIXES)


def payload(title: str, message: str, url: str | None) -> str:
    body = {"title": (title or "JobBot")[:100], "body": (message or "")[:300]}
    if url:
        body["url"] = url[:2000]
    return json.dumps(body, ensure_ascii=False)


def _status_of(exc: Exception) -> int | None:
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    return code if isinstance(code, int) else None


def _subscriptions() -> list[dict]:
    from jobbot.store import pg

    return pg._run("select id, endpoint, p256dh, auth, failures from public.push_subscriptions order by id")  # noqa: SLF001


def send(title: str, message: str, url: str | None = None, dry_run: bool = False) -> dict:
    """Pushes to every subscription of the agent's owner. Never raises. Returns
    {subscriptions, sent, gone, failed}; with dry_run `sent` is the number that would be sent."""
    res = {"subscriptions": 0, "sent": 0, "gone": 0, "failed": 0}
    private = os.environ.get(PRIVATE_ENV, "").strip()
    if not private:
        log.warning("%s is not set; skipping web push", PRIVATE_ENV)
        return res
    try:
        from jobbot.store import pg

        subs = _subscriptions()
        res["subscriptions"] = len(subs)
        if dry_run:
            res["sent"] = len(subs)
            print(f"[dry-run] would web-push to {len(subs)} subscription(s): {title} | {message}"
                  + (f" | {url}" if url else ""))
            return res
        from pywebpush import WebPushException, webpush

        subject = _subject()
        if not subject:
            log.warning("web push skipped: set VAPID_SUBJECT (mailto: or https:) or an https JOBBOT_APP_URL")
            return res
        data = payload(title, message, url)
        for s in subs:
            if not allowed_endpoint(s["endpoint"]):
                log.warning("web push: dropping a stored endpoint that is not a known push service")
                pg._run("delete from public.push_subscriptions where id = %s", (s["id"],), fetch=False)  # noqa: SLF001
                res["subscriptions"] -= 1
                continue
            try:
                info = {"endpoint": s["endpoint"], "keys": {"p256dh": s["p256dh"], "auth": s["auth"]}}
                webpush(subscription_info=info, data=data, vapid_private_key=private,
                        vapid_claims={"sub": subject}, ttl=TTL_SECONDS,
                        headers={"Urgency": "normal"}, timeout=10)
            except WebPushException as exc:
                code = _status_of(exc)
                if code in (404, 410):
                    pg._run("delete from public.push_subscriptions where id = %s", (s["id"],), fetch=False)  # noqa: SLF001
                    res["gone"] += 1
                else:
                    _record_failure(pg, s)
                    res["failed"] += 1
                    log.warning("web push failed: HTTP %s", code if code else type(exc).__name__)
                continue
            except Exception as exc:  # noqa: BLE001 - a bad key or a network error must not stop the others
                _record_failure(pg, s)
                res["failed"] += 1
                log.warning("web push failed: %s", type(exc).__name__)
                continue
            pg._run("update public.push_subscriptions set last_ok_at = now(), failures = 0 where id = %s",  # noqa: SLF001
                    (s["id"],), fetch=False)
            res["sent"] += 1
    except ModuleNotFoundError:
        log.warning("web push unavailable: pywebpush is not installed (pip install -r requirements-laptop.txt)")
    except Exception as exc:  # noqa: BLE001 - never raises: the caller's run must not fail on a push
        log.warning("web push unavailable: %s", type(exc).__name__)
    return res


def _record_failure(pg, s: dict) -> None:
    try:
        if int(s.get("failures") or 0) + 1 >= MAX_FAILURES:
            pg._run("delete from public.push_subscriptions where id = %s", (s["id"],), fetch=False)  # noqa: SLF001
        else:
            pg._run("update public.push_subscriptions set failures = failures + 1 where id = %s",  # noqa: SLF001
                    (s["id"],), fetch=False)
    except Exception:  # noqa: BLE001
        pass


def _summary(res: dict) -> str:
    return (f"subscriptions {res['subscriptions']}; sent {res['sent']}, gone {res['gone']}, failed {res['failed']}")


def main(argv: list[str] | None = None) -> int:
    from jobbot import config

    config.utf8_stdio()
    p = argparse.ArgumentParser(prog="webpush", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("keygen")
    sp.add_argument("--rotate", action="store_true")
    sp.add_argument("--env-file", type=Path, default=db.DEFAULT_ENV)
    sp.add_argument("--key-file", type=Path, default=DEFAULT_KEY_FILE)
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("send")
    sp.add_argument("--title", required=True)
    sp.add_argument("--message", required=True)
    sp.add_argument("--url", default=None)
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("test")
    sp.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.cmd == "keygen":
        return keygen(args.env_file, args.key_file, args.rotate, args.dry_run)
    config.load_env()
    if not configured():
        print(f"Web push is not set up: needs {PRIVATE_ENV} (python -m scripts.webpush keygen) and {db.AGENT_ENV} "
              "(python -m scripts.db setup).")
        return 1
    if not _subject():
        print("Web push needs a contact: set VAPID_SUBJECT (mailto:you@example.org or an https URL) in .env, or an "
              "https JOBBOT_APP_URL.")
        return 1
    if args.cmd == "test":
        res = send("JobBot test", "Test push from JobBot (no job data)", None, args.dry_run)
    else:
        res = send(args.title, args.message, args.url, args.dry_run)
    print(("[dry-run] " if args.dry_run else "") + _summary(res))
    return 0 if args.dry_run or res["sent"] or not res["subscriptions"] else 1


if __name__ == "__main__":
    sys.exit(main())
