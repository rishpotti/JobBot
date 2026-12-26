"""Writes web/.env.local (the public Supabase settings the web app build needs) from the repo .env.

Never prints values. Refuses key names that look secret (service role keys etc.).

    python -m scripts.web_env [--dry-run] [--key NAME ...]
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# repo .env name -> web/.env.local name (the VITE_ names are accepted as sources too)
KEY_MAP = {"SUPABASE_URL": "VITE_SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY": "VITE_SUPABASE_PUBLISHABLE_KEY"}
DEFAULT_KEYS = tuple(KEY_MAP.values())
URL_RE = re.compile(r"^(https://[a-z0-9-]+\.supabase\.co|http://(127\.0\.0\.1|localhost)(:\d+)?)/?$", re.I)
SECRET_NAME = re.compile(r"service|secret|private|password|passwd|token|dsn|database_url|anon_?jwt", re.I)


def looks_secret(name: str) -> bool:
    return bool(SECRET_NAME.search(name))


def check_value(target: str, value: str) -> str | None:
    """Returns a reason (never the value) when the value must not go into the public bundle."""
    if target == "VITE_SUPABASE_URL" and not URL_RE.match(value):
        return "URL is not https://<project>.supabase.co (or http://127.0.0.1 / localhost)"
    if target == "VITE_SUPABASE_PUBLISHABLE_KEY":
        if value.startswith("sb_secret_"):
            return "this is a secret key, not the publishable key"
        if value.startswith("sb_publishable_"):
            return None
        parts = value.split(".")
        if len(parts) == 3:
            try:
                payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            except (ValueError, TypeError):
                payload = {}
            if isinstance(payload, dict) and payload.get("role") == "anon":
                return None
            return "JWT role is not anon"
        return "key does not start with sb_publishable_ and is not an anon JWT"
    return None


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def write_env(env_file: Path, out_file: Path, keys: tuple[str, ...] = DEFAULT_KEYS, dry_run: bool = False) -> int:
    """Returns 0 when every key was found (and written unless dry run), 1 when a key is missing, 2 on refusal."""
    refused = [k for k in keys if looks_secret(k)]
    if refused:
        print(f"refused (secret-looking key names): {', '.join(refused)}", file=sys.stderr)
        return 2
    if not env_file.is_file():
        print(f"no env file at {env_file}", file=sys.stderr)
        return 1
    from dotenv import dotenv_values

    raw = dotenv_values(env_file)
    sources = {v: k for k, v in KEY_MAP.items()}
    values: dict[str, str] = {}
    for k in keys:
        for src in (sources.get(k), k):
            if src and (raw.get(src) or "").strip():
                values[k] = (raw[src] or "").strip()
                break
    found = [k for k in keys if k in values]
    missing = [k for k in keys if k not in found]
    bad = [(k, why) for k in found if (why := check_value(k, values[k]))]
    if bad:
        for k, why in bad:
            print(f"refused {k}: {why}", file=sys.stderr)
        return 2
    if found and not dry_run:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text("".join(f"{k}={_quote(values[k])}\n" for k in found), encoding="utf-8")
    verb = "would write" if dry_run else "wrote"
    if found:
        print(f"{verb} {out_file}: {', '.join(found)}")
    if missing:
        print(f"missing in {env_file.name}: {', '.join(missing)}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    ap.add_argument("--key", action="append", default=[], help="extra key to copy (secret-looking names are refused)")
    ap.add_argument("--env-file", type=Path, default=ROOT / ".env")
    ap.add_argument("--out", type=Path, default=ROOT / "web" / ".env.local")
    args = ap.parse_args(argv)
    keys = tuple(dict.fromkeys([*DEFAULT_KEYS, *args.key]))
    return write_env(args.env_file, args.out, keys, args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
