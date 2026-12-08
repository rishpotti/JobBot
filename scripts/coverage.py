"""
Decide whether a job needs any resume change.

    python -m scripts.coverage match  --job J.json (--pdf R.pdf | --text-file T.txt) [--out work/leftovers.jsonl]
    python -m scripts.coverage decide --job J.json (--pdf R.pdf | --text-file T.txt) --judgments j.json

job.json:        {"job_key", "must_haves": [...], "nice_to_haves": [...], "priority": 0.8}
judgments.json:  {"<requirement>": "implied" | "supported:<master or sup ID>" | "unsupported"}

`match` checks each requirement literally (with data/synonyms.yaml) against the PDF text layer and writes the unmatched
ones to a JSONL file for the model to judge. `decide` merges the judgments and prints one decision:
as_is / swap (<= 3 swaps) / reword / gap, plus the coverage string ("must 5/5, nice 4/6"). No LLM calls.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from functools import lru_cache
from pathlib import Path

import yaml

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent
SYNONYMS_PATH = ROOT / "data" / "synonyms.yaml"
MAX_SWAPS = 3
DEFAULTS = {"coverage_nice_threshold": 0.7, "reword_min_priority": 0.75, "reword_enabled": False}


def norm(text: str) -> str:
    """Lowercase, unify quotes/dashes, collapse whitespace."""
    t = (text or "").lower().replace("\u2019", "'").replace("\u2018", "'")
    t = t.replace("\u2013", "-").replace("\u2014", "-").replace("\u00a0", " ")
    return re.sub(r"\s+", " ", t).strip()


@lru_cache(maxsize=4)
def _load_groups(path: str) -> tuple[tuple[str, ...], ...]:
    p = Path(path)
    if not p.exists():
        return ()
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return tuple(tuple(norm(str(x)) for x in g) for g in data.get("groups", []))


def load_synonyms(path: Path | None = None) -> list[list[str]]:
    return [list(g) for g in _load_groups(str(path or SYNONYMS_PATH))]


def forms(term: str, groups: list[list[str]]) -> set[str]:
    """The term plus every synonym of it."""
    t = norm(term)
    out = {t}
    for g in groups:
        if t in g:
            out.update(g)
    return out


def _contains(text_norm: str, form: str) -> bool:
    pat = r"(?<![a-z0-9+#])" + re.escape(form) + r"(?![a-z0-9+#])"
    return re.search(pat, text_norm) is not None


def term_in_text(term: str, text: str, groups: list[list[str]]) -> bool:
    tn = norm(text)
    return any(_contains(tn, f) for f in forms(term, groups))


def pdf_text(path: str | Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def match_requirements(must: list[str], nice: list[str], text: str, groups: list[list[str]] | None = None) -> dict:
    groups = load_synonyms() if groups is None else groups
    res = {"must_matched": [], "must_left": [], "nice_matched": [], "nice_left": []}
    for kind, items in (("must", must), ("nice", nice)):
        for req in items:
            hit = term_in_text(req, text, groups)
            res[f"{kind}_{'matched' if hit else 'left'}"].append(req)
    return res


def coverage_string(must_total: int, must_ok: int, nice_total: int, nice_ok: int) -> str:
    return f"must {must_ok}/{must_total}, nice {nice_ok}/{nice_total}"


def decide(job: dict, text: str, judgments: dict, targets: dict | None = None, on_page_ids: set[str] | None = None,
           groups: list[list[str]] | None = None) -> dict:
    cfg = {**DEFAULTS, **(targets or {})}
    must = list(job.get("must_haves", []))
    nice = list(job.get("nice_to_haves", []))
    priority = float(job.get("priority") or 0)
    on_page = on_page_ids or set()
    m = match_requirements(must, nice, text, groups)

    implied: list[str] = []
    swap_ids: list[str] = []
    missing: list[str] = []
    must_ok = len(m["must_matched"])
    for req in m["must_left"]:
        j = str(judgments.get(req, "unsupported")).strip()
        if j == "implied":
            must_ok += 1
            implied.append(req)
        elif j.startswith("supported:"):
            sid = j.split(":", 1)[1].strip()
            if sid in on_page:
                must_ok += 1
                implied.append(req)
            else:
                if sid not in swap_ids:
                    swap_ids.append(sid)
        else:
            missing.append(req)

    nice_ok = len(m["nice_matched"])
    nice_swap: list[str] = []
    for req in m["nice_left"]:
        j = str(judgments.get(req, "unsupported")).strip()
        if j == "implied" or (j.startswith("supported:") and j.split(":", 1)[1].strip() in on_page):
            nice_ok += 1
            implied.append(req)
        elif j.startswith("supported:"):
            sid = j.split(":", 1)[1].strip()
            if sid not in nice_swap:
                nice_swap.append(sid)

    covered_must = must_ok == len(must)
    nice_ratio = 1.0 if not nice else nice_ok / len(nice)
    swaps = list(swap_ids)
    if nice_ratio < cfg["coverage_nice_threshold"]:
        swaps += [s for s in nice_swap if s not in swaps]
    extra_swaps = swaps[MAX_SWAPS:]
    swaps = swaps[:MAX_SWAPS]

    if swap_ids or (not missing and swaps):
        decision = "swap"
    elif missing:
        decision = "gap"
    elif implied and cfg["reword_enabled"] and priority >= cfg["reword_min_priority"]:
        decision = "reword"
    else:
        decision = "as_is"

    return {
        "job_key": job.get("job_key"),
        "tailor_decision": decision,
        "coverage": coverage_string(len(must), must_ok, len(nice), nice_ok),
        "swap_ids": swaps if decision == "swap" else [],
        "unused_swap_ids": extra_swaps if decision == "swap" else [],
        "reword_requirements": implied if decision == "reword" else [],
        "missing_reqs": missing,
        "must_covered": covered_must,
    }


def _load_targets() -> dict:
    try:
        from jobbot.candidate import load_targets

        return dict(load_targets())
    except Exception:  # noqa: BLE001 - no candidate dir yet: fall back to defaults
        return {}


def _text_from_args(args) -> str:
    if args.text_file:
        return Path(args.text_file).read_text(encoding="utf-8")
    if args.pdf:
        return pdf_text(args.pdf)
    raise SystemExit("give --pdf or --text-file")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("match", "decide"):
        p = sub.add_parser(name)
        p.add_argument("--job", required=True)
        p.add_argument("--pdf")
        p.add_argument("--text-file")
        p.add_argument("--dry-run", action="store_true", help="do not write files")
        if name == "match":
            p.add_argument("--out", default="work/leftovers.jsonl")
        else:
            p.add_argument("--judgments", required=True)
            p.add_argument("--on-page-ids", default="", help="comma-separated IDs already on the resume")
            p.add_argument("--targets-json", help="thresholds JSON (default: candidate targets.yaml)")
    args = ap.parse_args(argv)

    job = json.loads(Path(args.job).read_text(encoding="utf-8"))
    text = _text_from_args(args)
    if args.cmd == "match":
        m = match_requirements(job.get("must_haves", []), job.get("nice_to_haves", []), text)
        rows = [{"job_key": job.get("job_key"), "kind": "must", "requirement": r} for r in m["must_left"]]
        rows += [{"job_key": job.get("job_key"), "kind": "nice", "requirement": r} for r in m["nice_left"]]
        if not args.dry_run:
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        print(json.dumps({**m, "leftovers": len(rows)}, indent=2))
        return 0

    judgments = json.loads(Path(args.judgments).read_text(encoding="utf-8"))
    targets = json.loads(Path(args.targets_json).read_text(encoding="utf-8")) if args.targets_json else _load_targets()
    ids = {s for s in args.on_page_ids.split(",") if s}
    print(json.dumps(decide(job, text, judgments, targets, ids), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
