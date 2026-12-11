"""
Decide whether a job needs any resume change.

    python -m scripts.coverage match  --job J.json (--pdf R.pdf | --text-file T.txt) [--out work/leftovers.jsonl]
    python -m scripts.coverage decide --job J.json (--pdf R.pdf | --text-file T.txt) --judgments j.json
    python -m scripts.coverage keywords (--job J.json | --job-key KEY [--jsonl work/to_tailor.jsonl])
                                        [--plan plan.json | --pdf R.pdf | --text-file T.txt] [--jd-file P.txt]

job.json:        {"job_key", "must_haves": [...], "nice_to_haves": [...], "priority": 0.8}
judgments.json:  {"<requirement>": "implied" | "supported:<master or sup ID>" | "unsupported"}

`match` checks each requirement literally (with data/synonyms.yaml) against the PDF text layer and writes the unmatched
ones to a JSONL file for the model to judge. `decide` merges the judgments and prints one decision:
as_is / swap (<= 3 swaps) / reword / gap, plus the coverage string ("must 5/5, nice 4/6").
`keywords` lists the posting's key terms (must/nice plus candidate terms the posting repeats) with their count on the
(planned) resume and `have` (in the candidate's skills or bullet tags) or `gap`. No LLM calls.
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
MIN_TERM_COUNT = 2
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


def candidate_vocab(master: dict) -> dict[str, dict]:
    """Normalized term -> {"skills": [skill ids], "bullets": [bullet ids]} from skill names/aliases and bullet tags."""
    vocab: dict[str, dict] = {}

    def add(term: object, kind: str, ident: str) -> None:
        t = norm(str(term))
        if t:
            ids = vocab.setdefault(t, {"skills": [], "bullets": []})[kind]
            if ident not in ids:
                ids.append(ident)

    for sk in master.get("skills") or []:
        for t in (sk["name"], *(sk.get("aliases") or [])):
            add(t, "skills", sk["id"])
    for key in ("roles", "projects"):
        for ent in master.get(key) or []:
            for b in ent.get("bullets") or []:
                for t in b.get("tags") or []:
                    add(t, "bullets", b["id"])
    return vocab


def have_info(term: str, vocab: dict[str, dict], groups: list[list[str]]) -> dict | None:
    """Where the candidate truly has this term (skills / bullet tags), or None for a gap."""
    skills: list[str] = []
    bullets: list[str] = []
    for f in forms(term, groups):
        hit = vocab.get(f)
        if hit:
            skills += [x for x in hit["skills"] if x not in skills]
            bullets += [x for x in hit["bullets"] if x not in bullets]
    return {"skills": skills, "bullets": bullets} if skills or bullets else None


def count_term(term: str, text: str, groups: list[list[str]]) -> int:
    """Occurrences of the term (any synonym form) in the text, word-bounded, non-overlapping."""
    alts = sorted(forms(term, groups), key=len, reverse=True)
    pat = r"(?<![a-z0-9+#])(?:" + "|".join(re.escape(f) for f in alts) + r")(?![a-z0-9+#])"
    return len(re.findall(pat, norm(text)))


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
           groups: list[list[str]] | None = None, vocab: dict[str, dict] | None = None) -> dict:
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
    thin: list[str] = []
    if decision == "as_is" and vocab and cfg["reword_enabled"] and priority >= cfg["reword_min_priority"]:
        # ATS rule: a must-have the candidate truly has should appear at least twice on the page
        grp = load_synonyms() if groups is None else groups
        thin = [r for r in must if have_info(r, vocab, grp) and count_term(r, text, grp) < MIN_TERM_COUNT]
        if thin:
            decision = "reword"
            implied = implied + thin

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


def keywords_report(job: dict, text: str, vocab: dict[str, dict], jd_text: str = "",
                    groups: list[list[str]] | None = None) -> dict:
    """Per key term: kind (must|nice|jd), counts, have/gap. JD terms are candidate terms the posting repeats."""
    groups = load_synonyms() if groups is None else groups
    rows: list[dict] = []
    seen: set[str] = set()

    def row(term: str, kind: str) -> None:
        key = norm(term)
        if key in seen:
            return
        seen.add(key)
        info = have_info(term, vocab, groups)
        n = count_term(term, text, groups)
        r = {"term": term, "kind": kind, "jd_count": count_term(term, jd_text, groups) if jd_text else 0,
             "resume_count": n, "status": "have" if info else "gap"}
        if info:
            r["skills"], r["bullets"] = info["skills"], info["bullets"]
            r["needs_more"] = n < MIN_TERM_COUNT
        rows.append(r)

    for t in job.get("must_haves") or []:
        row(t, "must")
    for t in job.get("nice_to_haves") or []:
        row(t, "nice")
    if jd_text:
        extra = [(count_term(t, jd_text, groups), t) for t in vocab if len(t) >= 3]
        for n, t in sorted(extra, key=lambda x: (-x[0], x[1])):
            if n >= 2 and len(rows) < 40 and not any(forms(t, groups) & {norm(r["term"])} for r in rows):
                row(t, "jd")
    return {
        "job_key": job.get("job_key"), "terms": rows,
        "gaps": [r["term"] for r in rows if r["status"] == "gap"],
        "needs_more": [r["term"] for r in rows if r.get("needs_more")],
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


def _keywords_cmd(args) -> int:
    from jobbot import candidate
    from scripts import render_resume as rr

    if args.job:
        job = json.loads(Path(args.job).read_text(encoding="utf-8"))
    elif args.job_key:
        rows = [json.loads(x) for x in Path(args.jsonl).read_text(encoding="utf-8").splitlines() if x.strip()]
        found = [r for r in rows if r.get("job_key") == args.job_key]
        if not found:
            raise SystemExit(f"{args.job_key!r} not found in {args.jsonl}")
        job = found[0]
    else:
        raise SystemExit("give --job or --job-key")
    master_data = candidate.load_master()
    if args.text_file or args.pdf:
        text = _text_from_args(args)
    else:
        plan_path = Path(args.plan) if args.plan else Path(str(job.get("plan_path") or ""))
        plan = {"variant": job.get("variant") or "ml"}
        if plan_path.is_file():
            plan = {**plan, **json.loads(plan_path.read_text(encoding="utf-8"))}
        variants = candidate.load_variants()
        master = rr.Master(master_data)
        res = rr.build_resume(master, variants, plan, [])
        text = rr.resume_text(master, res, variants[plan["variant"]])
    if args.jd_file:
        jd = Path(args.jd_file).read_text(encoding="utf-8")
    else:
        jd = str(job.get("description") or job.get("posting_excerpt") or "")
    print(json.dumps(keywords_report(job, text, candidate_vocab(master_data), jd), indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    kw = sub.add_parser("keywords")
    kw.add_argument("--job", help="job JSON (job_key, must_haves, nice_to_haves, description)")
    kw.add_argument("--job-key", help="row key in --jsonl (default work/to_tailor.jsonl)")
    kw.add_argument("--jsonl", default="work/to_tailor.jsonl")
    kw.add_argument("--plan", help="plan.json: count terms in the planned resume (default: the row's plan_path, "
                                   "else the variant's base resume)")
    kw.add_argument("--pdf")
    kw.add_argument("--text-file")
    kw.add_argument("--jd-file", help="posting text (default: description / posting_excerpt of the job)")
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
    if args.cmd == "keywords":
        return _keywords_cmd(args)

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
