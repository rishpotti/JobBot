"""
Deterministic glue for the /rate-jobs loop. No LLM calls; the model only judges.

    python -m scripts.rating_tools reset
    python -m scripts.rating_tools batches   [--size 10]
    python -m scripts.rating_tools merge     --pass 1|2
    python -m scripts.rating_tools top       [--n 20] [--size 10]
    python -m scripts.rating_tools finalize
    python -m scripts.rating_tools tailor-plan [--top N] [--only KEY ...] [--dry-run]
    python -m scripts.rating_tools decide    [--judgments work/judgments.json] [--dry-run]
    python -m scripts.rating_tools collect
    python -m scripts.rating_tools notes     --list | --in work/notes.json

Combined steps (they run the Sheet export/import commands in process and print one JSON report; the individual
commands above keep working):
    python -m scripts.rating_tools prepare      [--fresh] [--dry-run] [--max 60] [--allow-example]
        reset + sheet export-new + sheet export-tailor-backlog + batches (before the pass-1 scorers)
    python -m scripts.rating_tools rescore-prep [--n 20]
        merge --pass 1 + top (before the pass-2 scorers)
    python -m scripts.rating_tools finish       [--fresh] [--dry-run]
        merge --pass 2 (when rescore batches exist) + finalize + sheet import-ratings + tailor-plan
    python -m scripts.rating_tools publish      [--dry-run]
        collect + sheet import-ratings work/ready.jsonl (after the tailoring)

Files (all under work/ unless noted): to_rate.jsonl -> batches/batch_NN.jsonl + candidate_brief.md ->
scores/pass1_NN.json -> ratings_pass1.jsonl -> batches/rescore_NN.jsonl -> scores/pass2_NN.json ->
ratings_pass2.jsonl -> ratings_full.jsonl + ratings.jsonl (import-ratings format) -> leftovers.jsonl ->
judgments.json -> decisions.jsonl + to_tailor.jsonl -> ready.jsonl -> notes.jsonl.
`reset` (first step of a run) and `batches` delete the previous chunk's stage files so nothing stale carries over.

work/backlog.jsonl (`python -m scripts.sheet export-tailor-backlog`): rated rows that never got a resume. tailor-plan
adds them after this chunk's own rows (same top-N cap); decide, collect and notes read them too, so a chunk with
no new rows can still tailor the backlog.

judgments.json: {"<job_key>": {"<requirement>": "implied" | "supported:<ID>" | "unsupported"}} (a flat
{"<requirement>": judgment} map is also accepted and applied to every job).
Cover letters, when a posting requires one: work/covers/<safe job_key>.txt (the tailor-resume skill writes them).
--dry-run: tailor-plan renders base PDFs into work/base_dry instead of resumes/base, and decide does not copy
PDFs into resumes/. Everything else only ever writes inside work/.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jobbot import candidate  # noqa: E402
from jobbot import jobqueue as q  # noqa: E402

ROOT = q.ROOT
BRIEF_BULLET_CHARS = 400
NOTE_MAX = 600
PLAN_MAX = 300
COVER_RE = re.compile(r"cover letter", re.I)


class ToolError(Exception):
    """A validation problem the caller (the skill) should stop on."""


# ── small helpers ────────────────────────────────────────────────────────────

def read_jsonl(path: Path) -> list[dict]:
    path = Path(path)
    if not path.is_file():
        raise ToolError(f"{path} not found")
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ToolError(f"{path}:{n}: invalid JSON ({exc})") from exc
        if isinstance(obj, dict):
            out.append(obj)
    return out


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def safe_key(job_key: str) -> str:
    """Short filesystem-safe name: sanitized prefix (<= 40 chars) + "_" + 8 hex of sha1(job_key). Collision-free in
    practice ('workday:acme:R_1' and 'workday:acme:R1' differ). The one source of truth for per-job paths."""
    from scripts.render_resume import safe_part

    raw = str(job_key or "job")
    prefix = safe_part(raw, "-_.")[:40].strip(".") or "job"
    return f"{prefix}_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:8]}"


def chunks(items: list, size: int) -> list[list]:
    size = max(1, int(size))
    return [items[i : i + size] for i in range(0, len(items), size)]


# Per-chunk files a later stage reads; a stale one from the previous chunk would be merged into this chunk's results.
STAGE_FILES = ("ratings_pass1.jsonl", "ratings_pass2.jsonl", "ratings_full.jsonl", "ratings.jsonl", "ready.jsonl",
               "notes.jsonl", "notes_todo.jsonl", "notes.json", "decisions.jsonl", "tailor_plan.jsonl",
               "to_tailor.jsonl", "judgments.json", "leftovers.jsonl")
STAGE_DIRS = ("diffs", "plans")


def clear_stage_files(work: Path) -> None:
    """Deletes the previous chunk's stage files. Not to_rate.jsonl or backlog.jsonl (the export steps own those)."""
    for name in STAGE_FILES:
        (work / name).unlink(missing_ok=True)
    for d in STAGE_DIRS:
        if (work / d).is_dir():
            shutil.rmtree(work / d, ignore_errors=True)


TAILOR_SESSION_ENV = "JOBBOT_TAILOR_SESSION"
TAILOR_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def cmd_session_done(work: Path, dry_run: bool = False) -> dict:
    """End of a /retailor run in the dashboard's tailor window (scripts/tailor_session.ps1 sets JOBBOT_TAILOR_SESSION):
    writes work/tailor_sessions/session-<id>.done, and scripts/apply_session_watch.ps1 closes that window about 30 s
    later. Anywhere else (an apply session's re-tailor, a terminal) there is no id and nothing happens."""
    import os

    sid = os.environ.get(TAILOR_SESSION_ENV, "").strip()
    if not TAILOR_SESSION_RE.match(sid):
        return {"session_done": False, "note": "no tailor session window: nothing to close"}
    f = work / "tailor_sessions" / f"session-{sid}.done"
    if dry_run:
        return {"session_done": False, "dry_run": True, "note": f"would write {f}"}
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
    return {"session_done": True, "note": "the window closes in about 30 seconds"}


ROW_STATUS_FIELDS = ("company", "title", "variant", "best_variant", "tailor_decision", "fit", "priority", "explicit",
                     "backlog", "manual_pick", "coverage", "resume_file", "plan_path", "cover_path", "why")


def cmd_row_status(work: Path, job_key: str, dry_run: bool = False) -> dict:
    """Where one job_key stands in this run's work files (tailor plan, to-tailor list, decisions, ready list) and
    which of its output files exist. Short fields only, never the posting text: the orchestrator uses this instead
    of reading or grepping work/ files. Read-only (`dry_run` changes nothing)."""
    key = str(job_key or "").strip()
    if not key:
        raise ToolError("row-status needs --job-key")

    def find(name: str) -> dict | None:
        for r in read_jsonl_opt(work / name):
            if str(r.get("job_key", "")) == key:
                return {k: r[k] for k in ROW_STATUS_FIELDS if k in r}
        return None

    sk = safe_key(key)
    files = {"diff": work / "diffs" / f"{sk}.txt", "cover_letter": work / "covers" / f"{sk}.txt"}
    out: dict = {"job_key": key, "dry_run": dry_run}
    for label, name in (("tailor_plan", "tailor_plan.jsonl"), ("to_tailor", "to_tailor.jsonl"),
                        ("decision", "decisions.jsonl"), ("ready", "ready.jsonl")):
        out[label] = find(name)
    plans = sorted((work / "plans").glob(f"{sk}*")) if (work / "plans").is_dir() else []
    out["files"] = {k: f.is_file() for k, f in files.items()} | {"plan": bool(plans)}
    dec = out["decision"] or {}
    if dec.get("resume_file"):
        out["files"]["resume"] = (work.parent / str(dec["resume_file"])).is_file()
    seen = [k for k in ("tailor_plan", "to_tailor", "decision", "ready") if out[k]]
    out["summary"] = ("not in this run's work files" if not seen
                      else "in " + ", ".join(seen) + ("" if out["ready"] else "; not in ready.jsonl yet"))
    return out


def cmd_reset(work: Path) -> dict:
    """Start of a run: clear every stage file plus the export outputs, so a failed export cannot leave old rows."""
    clear_stage_files(work)
    for name in ("to_rate.jsonl", "backlog.jsonl"):
        (work / name).unlink(missing_ok=True)
    clear(work / "batches", "*.jsonl")
    clear(work / "scores", "*.json")
    return {"reset": True}


def read_jsonl_opt(path: Path) -> list[dict]:
    """Like read_jsonl, but a missing file is an empty list (a chunk with no new rows has no to_rate.jsonl rows)."""
    return read_jsonl(path) if Path(path).is_file() else []


def load_jobs(work: Path) -> dict[str, dict]:
    """job_key -> posting fields: this chunk's to_rate rows, then the tailor backlog's."""
    jobs = {j["job_key"]: j for j in read_jsonl_opt(work / "backlog.jsonl")}
    jobs.update({j["job_key"]: j for j in read_jsonl_opt(work / "to_rate.jsonl")})
    return jobs


def load_full(work: Path) -> dict[str, dict]:
    """job_key -> rating record: ratings_full.jsonl (this chunk), then backlog rows not rated in this chunk."""
    full = {r["job_key"]: r for r in read_jsonl_opt(work / "ratings_full.jsonl")}
    for b in read_jsonl_opt(work / "backlog.jsonl"):
        if b["job_key"] in full:
            continue
        full[b["job_key"]] = {
            "job_key": b["job_key"], "fit": float(b.get("fit") or 0), "must_haves": list(b.get("must_haves") or []),
            "nice_to_haves": list(b.get("nice_to_haves") or []), "missing": list(b.get("missing") or []),
            "best_variant": b.get("best_variant") or candidate.default_variant(), "reason": b.get("reason", ""),
            "disqualifiers_confirmed": [], "disqualified": False, "priority": float(b.get("priority") or 0),
            "company": b.get("company", ""), "title": b.get("title", ""), "backlog": True,
            "explicit": bool(b.get("explicit")), "manual_pick": bool(b.get("manual_pick")),
        }
    return full


def clear(directory: Path, pattern: str) -> None:
    for f in Path(directory).glob(pattern):
        f.unlink()


def posix_rel(path: Path, root: Path = ROOT) -> str:
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()


def targets_or_defaults() -> dict:
    from jobbot import candidate

    return {**q.DEFAULTS, **candidate.load_targets()}


# ── batches / brief ──────────────────────────────────────────────────────────

def build_brief(profile: dict, master: dict, variants: dict, targets: dict) -> str:
    """Compact scoring brief: no phone, email, street address or links."""
    L: list[str] = ["# Candidate brief (scoring only)", ""]
    L.append(f"Name: {profile.get('name', '')}")
    L.append(f"Start: {profile.get('start_date', '')}")
    reloc = profile.get("relocation") or {}
    L.append(f"Relocation: {'willing' if reloc.get('willing') else 'not stated'}. {reloc.get('note', '')}".strip())
    L.append(f"Remote preference: {profile.get('remote_preference', '')}")
    L += ["", "## Education"]
    for e in profile.get("education", []):
        L.append(f"- {e.get('degree', '')} {e.get('field', '')}, {e.get('school', '')} "
                 f"({e.get('start', '')} to {e.get('end', '')})")
    wa = profile.get("work_authorization", {}) or {}
    L += ["", "## Work authorization"]
    for region, entry in wa.items():
        entry = entry or {}
        parts = [f"authorized={entry.get('authorized')}"]
        for k, label in (("needs_sponsorship_now", "needs sponsorship now"),
                         ("needs_sponsorship_later", "later"), ("needs_sponsorship", "needs sponsorship")):
            if k in entry:
                parts.append(f"{label}={entry.get(k)}")
        if entry.get("citizenship"):
            parts.append(f"citizenship={entry['citizenship']}")
        L.append(f"- {str(region).upper() if len(str(region)) <= 3 else str(region).title()}: {', '.join(parts)}."
                 + (f" {entry['note']}" if entry.get("note") else ""))
    # per region: "needs sponsorship in Europe" must not disqualify a US posting that offers none
    need = [str(r) for r in wa if candidate.needs_sponsorship(profile, r)]
    free = [str(r) for r in wa if r not in need]
    if not need:
        L.append("- Needs visa sponsorship: no. \"No sponsorship\" in a posting is NOT a disqualifier.")
    else:
        L.append(f"- Needs visa sponsorship ONLY for jobs located in: {', '.join(need)}. There, postings that rule it "
                 "out (no sponsorship, citizens only) are disqualifiers."
                 + (f" For jobs in {', '.join(free)}, \"no sponsorship\" is NOT a disqualifier." if free else ""))
    facts = profile.get("scoring_facts") or []
    if facts:
        L += ["", "## Experience level and limits (scoring facts)"] + [f"- {f}" for f in facts]
    L += ["", "## Targets",
          f"- Pay floor USD {targets.get('pay_floor_usd')}, stretch USD {targets.get('pay_stretch_usd')}",
          f"- Regions: {', '.join(targets.get('regions', []))}", "",
          "## Variants (best_variant must be one of these keys; the first is the default)"]
    for key, v in variants.items():
        v = v or {}
        L.append(f"- {key}: {v.get('title', '')}. {v.get('summary', '')}")
    L += ["", "## Skills (id: name [category])"]
    for sk in master.get("skills", []):
        L.append(f"- {sk['id']}: {sk['name']}" + (f" [{sk['category']}]" if sk.get("category") else ""))
    L += ["", "## Experience and projects (bullet id [tags]: text)"]
    for kind in ("roles", "projects"):
        for item in master.get(kind, []):
            head = item.get("company") or item.get("name") or ""
            L.append(f"### {item['id']}: {head} {item.get('title', '')}".rstrip())
            for b in item.get("bullets", []):
                tags = ",".join(b.get("tags", []))
                L.append(f"- {b['id']} [{tags}]: {str(b['text'])[:BRIEF_BULLET_CHARS]}")
    return "\n".join(L) + "\n"


EXAMPLE_NAME = "Alex Example"


def cmd_batches(work: Path, size: int, loaders=None, allow_example: bool = False, guide_text=None) -> dict:
    jobs = read_jsonl_opt(work / "to_rate.jsonl")
    bdir, sdir = work / "batches", work / "scores"
    bdir.mkdir(parents=True, exist_ok=True)
    sdir.mkdir(parents=True, exist_ok=True)
    clear(bdir, "*.jsonl")
    clear(sdir, "*.json")
    clear_stage_files(work)
    keep = ("job_key", "company", "title", "location", "ats", "posted_at", "salary_min", "salary_max",
            "salary_currency", "flags", "apply_channel", "visa", "experience_reqs", "description")
    parts = chunks(jobs, size)
    for i, part in enumerate(parts, 1):
        write_jsonl(bdir / f"batch_{i:02d}.jsonl", [{k: j.get(k) for k in keep if k in j} for j in part])
    if loaders is None:
        from jobbot import candidate

        loaders = (candidate.load_profile, candidate.load_master, candidate.load_variants, targets_or_defaults)
    profile, master, variants, targets = (f() for f in loaders)
    name = str((profile or {}).get("name", "")).strip()
    if name == EXAMPLE_NAME and not allow_example:
        raise SystemExit("ERROR: candidate files are the committed example (Alex Example). Create candidate/ with "
                         "your own files, or pass --allow-example (dry runs only).")
    if guide_text is None:
        from jobbot import candidate

        guide_text = candidate.load_text("resume_guide.md")
    (work / "resume_guide.md").write_text(guide_text, encoding="utf-8")
    (work / "candidate_brief.md").write_text(build_brief(profile, master, variants, targets), encoding="utf-8")
    return {"jobs": len(jobs), "batches": len(parts), "rate_max_per_day": targets.get("rate_max_per_day"),
            "tailor_top_n": targets.get("tailor_top_n"), "brief": "work/candidate_brief.md",
            "guide": "work/resume_guide.md"}


# ── merge / top / finalize ───────────────────────────────────────────────────

def extract_json_array(text: str):
    """Parses a reply that should be a JSON array; tolerates a code fence or stray prose around it."""
    s = text.strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    m = re.search(r"\[.*\]", s, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass
    raise ValueError("not valid JSON")


def _str_list(value, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, (str, int, float)) for x in value):
        raise ValueError(f"{field} must be a list of strings")
    return [re.sub(r"\s+", " ", str(x)).strip()[:200] for x in value if str(x).strip()]


def normalize_score(rec) -> dict:
    """Validates one job-scorer object and returns the normalized record; raises ValueError."""
    if not isinstance(rec, dict):
        raise ValueError("not an object")
    key = rec.get("job_key")
    if not isinstance(key, str) or not key.strip():
        raise ValueError("missing job_key")
    fit = rec.get("fit")
    if isinstance(fit, bool) or not isinstance(fit, (int, float)) or not 0 <= fit <= 10:
        raise ValueError("fit must be a number 0-10")
    variant = str(rec.get("best_variant", "")).strip().lower()
    allowed = candidate.variant_keys()
    if variant not in allowed:
        raise ValueError(f"best_variant must be one of {'/'.join(allowed)}")
    pay = rec.get("pay_estimate_usd")
    if pay is not None and (isinstance(pay, bool) or not isinstance(pay, (int, float)) or pay < 0):
        raise ValueError("pay_estimate_usd must be null or a number")
    return {
        "job_key": key.strip(), "fit": round(float(fit), 1),
        "must_haves": _str_list(rec.get("must_haves"), "must_haves"),
        "nice_to_haves": _str_list(rec.get("nice_to_haves"), "nice_to_haves"),
        "disqualifiers_confirmed": _str_list(rec.get("disqualifiers_confirmed"), "disqualifiers_confirmed"),
        "missing": _str_list(rec.get("missing"), "missing"),
        "best_variant": variant, "reason": re.sub(r"\s+", " ", str(rec.get("reason") or "")).strip()[:300],
        "pay_estimate_usd": pay,
    }


def _expected_keys(work: Path, pass_no: int) -> list[str]:
    if pass_no == 1:
        return [j["job_key"] for j in read_jsonl(work / "to_rate.jsonl")]
    keys = []
    for f in sorted((work / "batches").glob("rescore_*.jsonl")):
        keys += [j["job_key"] for j in read_jsonl(f)]
    return keys


def cmd_merge(work: Path, pass_no: int) -> dict:
    files = sorted((work / "scores").glob(f"pass{pass_no}_*.json"))
    if not files:
        raise ToolError(f"no work/scores/pass{pass_no}_*.json files")
    expected = _expected_keys(work, pass_no)
    known = set(expected)
    good: dict[str, dict] = {}
    rejected: list[dict] = []
    for f in files:
        try:
            arr = extract_json_array(f.read_text(encoding="utf-8"))
        except ValueError as exc:
            rejected.append({"file": f.name, "error": str(exc)})
            continue
        if not isinstance(arr, list):
            rejected.append({"file": f.name, "error": "top level is not an array"})
            continue
        for i, rec in enumerate(arr):
            try:
                norm = normalize_score(rec)
                if norm["job_key"] not in known:
                    raise ValueError("unknown job_key (not in this run)")
                good[norm["job_key"]] = norm
            except ValueError as exc:
                who = rec.get("job_key") if isinstance(rec, dict) else None
                rejected.append({"file": f.name, "index": i, "job_key": who, "error": str(exc)})
    missing = [k for k in expected if k not in good]
    rows = [good[k] for k in expected if k in good]
    write_jsonl(work / f"ratings_pass{pass_no}.jsonl", rows)
    return {"pass": pass_no, "valid": len(rows), "rejected": rejected, "missing": missing,
            "out": f"work/ratings_pass{pass_no}.jsonl"}


def cmd_top(work: Path, n: int, size: int) -> dict:
    ratings = read_jsonl(work / "ratings_pass1.jsonl")
    order = {j["job_key"]: i for i, j in enumerate(read_jsonl(work / "to_rate.jsonl"))}
    jobs = {j["job_key"]: j for j in read_jsonl(work / "to_rate.jsonl")}
    eligible = [r for r in ratings if not r["disqualifiers_confirmed"] and r["job_key"] in jobs]
    eligible.sort(key=lambda r: (-r["fit"], order[r["job_key"]]))
    picked = eligible[: max(0, n)]
    bdir = work / "batches"
    bdir.mkdir(parents=True, exist_ok=True)
    clear(bdir, "rescore_*.jsonl")
    clear(work / "scores", "pass2_*.json")
    (work / "ratings_pass2.jsonl").unlink(missing_ok=True)
    keep = ("job_key", "company", "title", "location", "ats", "posted_at", "salary_min", "salary_max",
            "salary_currency", "flags", "apply_channel", "visa", "experience_reqs", "description")
    parts = chunks(picked, size)
    for i, part in enumerate(parts, 1):
        write_jsonl(bdir / f"rescore_{i:02d}.jsonl",
                    [{k: jobs[r["job_key"]].get(k) for k in keep if k in jobs[r["job_key"]]} for r in part])
    return {"selected": len(picked), "batches": len(parts), "job_keys": [r["job_key"] for r in picked]}


def fit_notes(rec: dict) -> str:
    parts = [rec["reason"]] if rec["reason"] else []
    if rec["disqualifiers_confirmed"]:
        parts.append("DQ: " + "; ".join(rec["disqualifiers_confirmed"]))
    parts.append(f"variant={rec['best_variant']}")
    if rec.get("pay_estimate_usd"):
        parts.append(f"pay_est=${int(rec['pay_estimate_usd'])}")
    if rec.get("pass") == 2:
        parts.append("pass2")
    return " | ".join(parts)


AUDIT_KEEP_DAYS = 30
AUDIT_TEXT_CHARS = 2500


def archive_for_audit(work: Path, full: list[dict], jobs: dict[str, dict], now: datetime | None = None) -> None:
    """Copies this chunk's ratings plus the posting text (trimmed) into work/audit/history/<stamp>.jsonl for the
    weekly audit, and prunes files older than AUDIT_KEEP_DAYS. Never raises: the audit is optional."""
    try:
        now = now or datetime.now()
        hist = work / "audit" / "history"
        hist.mkdir(parents=True, exist_ok=True)
        rows = [{**r, "text": str(jobs.get(r["job_key"], {}).get("description", ""))[:AUDIT_TEXT_CHARS]}
                for r in full]
        write_jsonl(hist / f"{now:%Y-%m-%d_%H%M%S}.jsonl", rows)
        cutoff = now.timestamp() - AUDIT_KEEP_DAYS * 86400
        for f in hist.glob("*.jsonl"):
            try:
                if datetime.strptime(f.stem, "%Y-%m-%d_%H%M%S").timestamp() < cutoff:
                    f.unlink()
            except (ValueError, OSError):
                continue
    except Exception:  # noqa: BLE001
        pass


def cmd_finalize(work: Path, targets: dict | None = None) -> dict:
    jobs = {j["job_key"]: j for j in read_jsonl(work / "to_rate.jsonl")}
    p1 = {r["job_key"]: {**r, "pass": 1} for r in read_jsonl(work / "ratings_pass1.jsonl")}
    p2_path = work / "ratings_pass2.jsonl"
    p2 = {r["job_key"]: {**r, "pass": 2} for r in read_jsonl(p2_path)} if p2_path.is_file() else {}
    merged = {**p1, **p2}
    if not merged:
        raise ToolError("no pass 1 ratings to finalize")
    targets = targets or targets_or_defaults()
    full, out = [], []
    for key, rec in merged.items():
        job = jobs.get(key, {})
        dq = bool(rec["disqualifiers_confirmed"])
        row = {"company": job.get("company", ""), "title": job.get("title", ""), **job}
        pri = q.priority(0 if dq else rec["fit"], row, targets)
        full.append({**rec, "company": job.get("company", ""), "title": job.get("title", ""),
                     "disqualified": dq, "priority": pri})
        item = {"job_key": key, "fit_score": rec["fit"], "must_haves": rec["must_haves"],
                "nice_to_haves": rec["nice_to_haves"], "missing_reqs": rec["missing"],
                "fit_notes": fit_notes(rec), "status": "rated"}
        if dq:
            item["disqualified"] = True
        out.append(item)
    # rows sent to the scorer that came back unusable: record the attempt so a row the scorer keeps mangling
    # is skipped after MAX_RATE_ATTEMPTS instead of being rescored forever
    failed = [k for k in jobs if k not in merged]
    out += [{"job_key": k, "rate_attempt": True} for k in failed]
    write_jsonl(work / "ratings_full.jsonl", full)
    write_jsonl(work / "ratings.jsonl", out)
    archive_for_audit(work, full, jobs)
    return {"rated": len(merged), "from_pass2": len(p2), "disqualified": sum(1 for r in full if r["disqualified"]),
            "failed_attempts": len(failed)}


# ── tailor-plan ──────────────────────────────────────────────────────────────

def _render_base(variant: str, out_dir: Path, work_dir: Path) -> Path:
    """Renders one base variant (no edits) and returns the PDF path. Replaced by a fake in tests."""
    import copy

    from jobbot import candidate
    from scripts import render_resume as rr

    profile = rr._as_dict(candidate.load_profile())
    master = rr._as_dict(candidate.load_master())
    variants = rr._as_dict(candidate.load_variants())
    targets = rr._as_dict(candidate.load_targets())
    engine = rr.find_engine(targets.get("latex_engine") or "tectonic")
    if engine is None:
        raise ToolError("no LaTeX engine (tectonic or lualatex) on PATH; cannot render base resumes")
    plan = {"job_key": f"base-{variant}", "company": variant, "variant": variant, "skills_order": []}
    out_dir.mkdir(parents=True, exist_ok=True)
    report = rr.render(copy.deepcopy(plan), profile, master, variants, out_dir=out_dir, work_dir=work_dir,
                       engine=engine)
    if report.get("error") or not report.get("pdf"):
        raise ToolError(f"base resume {variant} failed: {report.get('error') or 'no PDF produced'}")
    final = out_dir / f"{variant}.pdf"
    shutil.move(report["pdf"], final)
    return final


def _is_today(path: Path, today: datetime | None = None) -> bool:
    day = (today or datetime.now()).date()
    return path.is_file() and datetime.fromtimestamp(path.stat().st_mtime).date() == day


def ensure_base_pdfs(variants_needed: set[str], base_dir: Path, work: Path, renderer=None,
                     sources_mtime: float | None = None) -> dict[str, Path]:
    """Base PDFs are re-rendered once a day, and at once when resume_master / supplement / variants changed since."""
    renderer = renderer or _render_base
    mtime = q.resume_sources_mtime() if sources_mtime is None else sources_mtime
    out = {}
    for v in sorted(variants_needed):
        pdf = base_dir / f"{v}.pdf"
        if not _is_today(pdf) or (mtime > 0 and pdf.stat().st_mtime < mtime):
            pdf = renderer(v, base_dir, work / "base_render")
        out[v] = Path(pdf)
    return out


def _pdf_text(path: Path) -> str:
    from scripts.coverage import pdf_text

    return pdf_text(path)


def cmd_tailor_plan(work: Path, top: int | None, dry_run: bool, targets: dict | None = None,
                    base_root: Path | None = None, renderer=None, text_fn=None,
                    only: list[str] | None = None) -> dict:
    from scripts.coverage import load_synonyms, match_requirements

    targets = targets or targets_or_defaults()
    top = int(top if top is not None else targets.get("tailor_top_n", 25))
    jobs = load_jobs(work)
    floor = q.tailor_floor(targets)
    all_full = load_full(work)
    # below min_fit_tailor: stays rated, never tailored automatically. Rows asked for by key (`explicit`: /retailor,
    # the dashboard's Tailor button) skip that floor and the top cap.
    full = [r for r in all_full.values()
            if not r.get("disqualified") and (r["fit"] >= floor or r.get("explicit"))]
    if only is not None:  # fresh run: tailor just these job_keys (the hot rows)
        full = [r for r in full if r["job_key"] in set(only)]
    # this chunk's rows first (by priority), then the backlog of earlier rated rows (by priority); `top` is only a
    # per-chunk limit: rows left over stay rated and the next chunk's backlog export picks them up
    full.sort(key=lambda r: (1 if r.get("backlog") else 0, -r["priority"]))
    explicit = [r for r in full if r.get("explicit")]
    auto = [r for r in full if not r.get("explicit")]
    picked = explicit + auto[: max(0, top)]
    left_over = max(0, len(auto) - max(0, top))
    base_dir = work / "base_dry" if dry_run else (base_root or ROOT) / "resumes" / "base"
    pdfs = ensure_base_pdfs({r["best_variant"] for r in picked}, base_dir, work, renderer)
    text_fn = text_fn or _pdf_text
    texts = {v: text_fn(p) for v, p in pdfs.items()}
    groups = load_synonyms()
    leftovers, plan = [], []
    for r in picked:
        v = r["best_variant"]
        m = match_requirements(r["must_haves"], r["nice_to_haves"], texts[v], groups)
        leftovers += [{"job_key": r["job_key"], "kind": "must", "requirement": x} for x in m["must_left"]]
        leftovers += [{"job_key": r["job_key"], "kind": "nice", "requirement": x} for x in m["nice_left"]]
        plan.append({"job_key": r["job_key"], "variant": v, "priority": r["priority"],
                     "base_pdf": posix_rel(pdfs[v], work.parent) if not dry_run else str(pdfs[v]),
                     "company": r.get("company") or jobs.get(r["job_key"], {}).get("company", ""),
                     "explicit": bool(r.get("explicit")), "manual_pick": bool(r.get("manual_pick"))})
    write_jsonl(work / "leftovers.jsonl", leftovers)
    write_jsonl(work / "tailor_plan.jsonl", plan)
    return {"rows": len(plan), "from_backlog": sum(1 for r in picked if r.get("backlog")),
            "min_fit_tailor": floor, "left_over": left_over, "leftovers": len(leftovers),
            "base_pdfs": {v: str(p) for v, p in pdfs.items()}, "dry_run": dry_run}


# ── decide ───────────────────────────────────────────────────────────────────

def load_judgments(path: Path, job_keys: list[str]) -> dict[str, dict]:
    if not Path(path).is_file():
        return {k: {} for k in job_keys}  # nothing judged: every leftover counts as unsupported
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ToolError(f"{path}: invalid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise ToolError(f"{path}: must be a JSON object")
    if data and all(isinstance(v, str) for v in data.values()):
        return {k: dict(data) for k in job_keys}
    return {k: (data.get(k) if isinstance(data.get(k), dict) else {}) for k in job_keys}


def _candidate_vocab() -> dict | None:
    from jobbot import candidate
    from scripts.coverage import candidate_vocab

    try:
        return candidate_vocab(candidate.load_master())
    except candidate.CandidateError:
        return None


def cmd_decide(work: Path, judgments_path: Path, dry_run: bool, targets: dict | None = None,
               resumes_dir: Path | None = None, profile: dict | None = None, variants: dict | None = None,
               text_fn=None) -> dict:
    from scripts.coverage import decide
    from scripts.render_resume import pdf_filename, resume_dir

    targets = targets or targets_or_defaults()
    if profile is None or variants is None:
        from jobbot import candidate

        profile = profile or candidate.load_profile()
        variants = variants or candidate.load_variants()
    resumes_dir = resumes_dir or ROOT / "resumes"
    text_fn = text_fn or _pdf_text
    vocab = _candidate_vocab()
    plan = read_jsonl(work / "tailor_plan.jsonl")
    full = load_full(work)
    jobs = load_jobs(work)
    floor = q.tailor_floor(targets)
    unknown = [p["job_key"] for p in plan if p["job_key"] not in full]
    if unknown:
        raise ToolError(f"tailor_plan.jsonl has job_key(s) with no rating in ratings_full.jsonl or backlog.jsonl "
                        f"(stale plan? rerun tailor-plan): {', '.join(unknown[:5])}")
    # a stale plan row below min_fit_tailor is dropped (unless it was asked for by key)
    plan = [p for p in plan if p.get("explicit") or full[p["job_key"]]["fit"] >= floor]
    judg = load_judgments(judgments_path, [p["job_key"] for p in plan])
    texts: dict[str, str] = {}
    decisions, to_tailor = [], []
    for p in plan:
        key, v = p["job_key"], p["variant"]
        r, job = full[key], jobs.get(key, {})
        if v not in texts:
            texts[v] = text_fn(Path(p["base_pdf"]) if Path(p["base_pdf"]).is_absolute()
                               else work.parent / p["base_pdf"])
        on_page = set(variants[v]["sections"]["experience"]) | set(variants[v]["sections"]["projects"]) \
            | set(variants[v]["sections"]["skills"])
        res = decide({"job_key": key, "must_haves": r["must_haves"], "nice_to_haves": r["nice_to_haves"],
                      "priority": r["priority"]}, texts[v], judg.get(key, {}), targets, on_page, vocab=vocab)
        company = r.get("company") or job.get("company", "")
        title = r.get("title") or job.get("title", "")
        dest = resumes_dir / resume_dir(key, company, title) / pdf_filename(profile, company)
        row = {"job_key": key, "company": company, "variant": v, "tailor_decision": res["tailor_decision"],
               "coverage": res["coverage"], "missing_reqs": res["missing_reqs"], "swap_ids": res["swap_ids"],
               "reword_requirements": res["reword_requirements"], "base_pdf": p["base_pdf"],
               "resume_file": posix_rel(dest, work.parent)}
        if p.get("manual_pick"):
            row["manual_pick"] = True
        decisions.append(row)
        if res["tailor_decision"] in ("as_is", "gap"):
            if not dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                src = Path(p["base_pdf"]) if Path(p["base_pdf"]).is_absolute() else work.parent / p["base_pdf"]
                shutil.copyfile(src, dest)
        else:
            desc = str(job.get("description", ""))
            to_tailor.append({
                "job_key": key, "company": company, "title": title, "variant": v,
                "tailor_decision": res["tailor_decision"], "swap_ids": res["swap_ids"],
                "reword_requirements": res["reword_requirements"], "missing_reqs": res["missing_reqs"],
                "must_haves": r["must_haves"], "nice_to_haves": r["nice_to_haves"],
                "plan_path": f"work/plans/{safe_key(key)}.json",
                "cover_path": f"work/covers/{safe_key(key)}.txt",
                "cover_letter_required": bool(COVER_RE.search(desc)), "posting_excerpt": desc[:1500],
            })
    write_jsonl(work / "decisions.jsonl", decisions)
    write_jsonl(work / "to_tailor.jsonl", to_tailor)
    counts: dict[str, int] = {}
    for d in decisions:
        counts[d["tailor_decision"]] = counts.get(d["tailor_decision"], 0) + 1
    return {"decided": len(decisions), "counts": counts, "to_tailor": len(to_tailor),
            "to_tailor_keys": [t["job_key"] for t in to_tailor], "dry_run": dry_run}


# ── collect ──────────────────────────────────────────────────────────────────

def find_cover_letter(work: Path, job_key: str) -> str:
    p = work / "covers" / f"{safe_key(job_key)}.txt"
    return posix_rel(p, work.parent) if p.is_file() else ""


def cmd_collect(work: Path) -> dict:
    decisions = read_jsonl(work / "decisions.jsonl")
    root = work.parent
    ready, not_ready = [], []
    for d in decisions:
        resume = root / d["resume_file"]
        if not resume.is_file():
            not_ready.append({"job_key": d["job_key"], "why": f"{d['resume_file']} missing"})
            continue
        diff = work / "diffs" / f"{safe_key(d['job_key'])}.txt"
        if d["tailor_decision"] in ("swap", "reword") and not diff.is_file():
            not_ready.append({"job_key": d["job_key"], "why": "tailored resume has no diff file (render failed?)"})
            continue
        ready.append({"job_key": d["job_key"], "status": "ready", "tailor_decision": d["tailor_decision"],
                      "coverage": d["coverage"], "missing_reqs": d["missing_reqs"],
                      "resume_file": d["resume_file"],
                      "cover_letter_file": find_cover_letter(work, d["job_key"])})
        if d.get("manual_pick"):
            ready[-1]["manual_pick"] = True  # import-ratings ends such a row `manual`, whatever its fit
    write_jsonl(work / "ready.jsonl", ready)
    return {"ready": len(ready), "not_ready": not_ready}


# ── notes ────────────────────────────────────────────────────────────────────

def cmd_notes_list(work: Path, targets: dict | None = None) -> dict:
    targets = targets or targets_or_defaults()
    jobs = load_jobs(work)
    ready = {r["job_key"] for r in read_jsonl(work / "ready.jsonl")}
    full = load_full(work)
    founder, outreach = [], []
    for key in ready:
        job, r = jobs.get(key, {}), full.get(key, {})
        item = {"job_key": key, "company": job.get("company", ""), "title": job.get("title", ""),
                "url": job.get("url", ""), "priority": r.get("priority")}
        if job.get("apply_channel") == "waas":
            founder.append(item)
        if (r.get("priority") or 0) >= targets["outreach_min_priority"]:
            outreach.append(item)
    write_jsonl(work / "notes_todo.jsonl", [{**i, "needs": "apply_notes"} for i in founder]
                + [{**i, "needs": "contact_plan"} for i in outreach])
    return {"founder_notes": len(founder), "contact_plans": len(outreach), "file": "work/notes_todo.jsonl"}


def cmd_notes_import(work: Path, src: Path) -> dict:
    """work/notes.json {job_key: {"apply_notes": "...", "contact_plan": "..."}} -> work/notes.jsonl."""
    try:
        data = json.loads(Path(src).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ToolError(f"{src}: {exc}") from exc
    if not isinstance(data, dict):
        raise ToolError(f"{src}: must be a JSON object keyed by job_key")
    ready = {r["job_key"] for r in read_jsonl(work / "ready.jsonl")}
    rows, rejected = [], []
    for key, val in data.items():
        if key not in ready:
            rejected.append({"job_key": key, "error": "not a ready row"})
            continue
        if not isinstance(val, dict):
            rejected.append({"job_key": key, "error": "value must be an object"})
            continue
        note = re.sub(r"\s+", " ", str(val.get("apply_notes") or "")).strip()
        plan = re.sub(r"\s+", " ", str(val.get("contact_plan") or "")).strip()
        if len(note) > NOTE_MAX:
            rejected.append({"job_key": key, "error": f"apply_notes is {len(note)} chars (max {NOTE_MAX})"})
            continue
        if len(plan) > PLAN_MAX:
            plan = plan[:PLAN_MAX]
        rec = {"job_key": key, "status": "ready"}
        if note:
            rec["apply_notes"] = note
        if plan:
            rec["contact_plan"] = plan
        if len(rec) > 2:
            rows.append(rec)
    write_jsonl(work / "notes.jsonl", rows)
    return {"notes": len(rows), "rejected": rejected, "file": "work/notes.jsonl"}


# ── combined steps (one command instead of several model turns) ──────────────

class SheetRunner:
    """Runs `scripts.sheet` subcommands in process on one Sheet connection and returns their printed text. A non-zero
    exit raises ToolError, so a failing step stops the combined command (the skill then logs the error)."""

    def __init__(self, sh=None, ensure=None) -> None:
        self.sh = sh
        self.ensure = ensure

    def sheet(self):
        if self.sh is None:
            from jobbot import config
            from jobbot.sinks.sheet import open_sheet

            config.load_env()
            self.sh = open_sheet()
        return self.sh

    def call(self, argv: list[str]) -> str:
        import contextlib
        import io

        from scripts import sheet as cli

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv, sh=self.sheet(), ensure=self.ensure)
        if rc != 0:
            raise ToolError(f"sheet {argv[0]} exited {rc}: {(err.getvalue() or out.getvalue()).strip()[:300]}")
        return out.getvalue().strip()


def _brief_merge(report: dict) -> dict:
    """A merge report without the long rejected list (first 5 kept), so the model's context stays small."""
    rej = report.get("rejected", [])
    return {**report, "rejected": rej[:5], "rejected_count": len(rej), "missing": report.get("missing", [])[:10],
            "missing_count": len(report.get("missing", []))}


def cmd_prepare(work: Path, fresh: bool, dry_run: bool, size: int, max_new: int, allow_example: bool,
                runner: SheetRunner, targets: dict | None = None) -> dict:
    """reset + export-new + export-tailor-backlog + batches. status is `nothing_to_rate` when both exports are empty."""
    targets = targets or targets_or_defaults()
    top_n = int(targets.get("tailor_top_n", 25))
    dry = ["--dry-run"] if dry_run else []
    cmd_reset(work)
    new_args = ["export-new", "--max", str(max_new), "--out", str(work / "to_rate.jsonl")]
    if fresh:
        new_args += ["--fresh-hours", "24"]
    export_line = runner.call(new_args + dry).splitlines()[0:1]
    back_args = ["export-tailor-backlog", "--max", str(top_n), "--out", str(work / "backlog.jsonl")]
    if fresh:
        back_args.append("--hot-only")
    backlog_line = runner.call(back_args + dry).splitlines()[0:1]
    n_new = len(read_jsonl_opt(work / "to_rate.jsonl"))
    n_back = len(read_jsonl_opt(work / "backlog.jsonl"))
    report = {"to_rate": n_new, "backlog": n_back, "tailor_top_n": top_n, "export_new": export_line,
              "export_backlog": backlog_line, "fresh": fresh, "dry_run": dry_run}
    if not n_new and not n_back:
        return {**report, "status": "nothing_to_rate", "batches": []}
    # always (even with no new rows): the tailoring reads work/candidate_brief.md and work/resume_guide.md
    made = cmd_batches(work, size, allow_example=allow_example)
    files = sorted(posix_rel(f, work.parent) for f in (work / "batches").glob("batch_*.jsonl"))
    return {**report, "status": "ok", "batches": files, "batch_count": made["batches"]}


def cmd_rescore_prep(work: Path, n: int, size: int) -> dict:
    """merge --pass 1 + top. Raises when no rating at all was valid."""
    merged = cmd_merge(work, 1)
    if not merged["valid"]:
        raise ToolError("no valid pass-1 ratings")
    top = cmd_top(work, n, size)
    files = sorted(posix_rel(f, work.parent) for f in (work / "batches").glob("rescore_*.jsonl"))
    return {"merge_pass1": _brief_merge(merged), "rescore_selected": top["selected"], "rescore_batches": files}


def cmd_finish(work: Path, fresh: bool, dry_run: bool, runner: SheetRunner, targets: dict | None = None,
               top: int | None = None, base_root: Path | None = None, renderer=None, text_fn=None) -> dict:
    """merge --pass 2 (if rescore batches exist) + finalize + import-ratings + tailor-plan. With no new rows (only the
    backlog) it goes straight to tailor-plan. Fresh runs tailor only the hot rows."""
    targets = targets or targets_or_defaults()
    dry = ["--dry-run"] if dry_run else []
    report: dict = {}
    if read_jsonl_opt(work / "to_rate.jsonl"):
        if list((work / "batches").glob("rescore_*.jsonl")):
            merged = cmd_merge(work, 2)
            if not merged["valid"]:
                raise ToolError("no valid pass-2 ratings")
            report["merge_pass2"] = _brief_merge(merged)
        report["finalize"] = cmd_finalize(work, targets)
        report["import_ratings"] = runner.call(["import-ratings", str(work / "ratings.jsonl")] + dry)
    only = None
    if fresh:
        only = [r["job_key"] for r in q.hot_rows(runner.sheet(), include_rated=True)]
        report["hot_keys"] = len(only)
    report["tailor_plan"] = cmd_tailor_plan(work, top, dry_run, targets, base_root, renderer, text_fn, only=only)
    return report


def cmd_publish(work: Path, dry_run: bool, runner: SheetRunner) -> dict:
    """collect + import-ratings work/ready.jsonl."""
    report = cmd_collect(work)
    if read_jsonl_opt(work / "ready.jsonl"):
        report["import_ratings"] = runner.call(["import-ratings", str(work / "ready.jsonl")]
                                               + (["--dry-run"] if dry_run else []))
    return report


# ── CLI ──────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="rating_tools", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--work-dir", type=Path, default=ROOT / "work")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("batches")
    sp.add_argument("--size", type=int, default=10)
    sp.add_argument("--allow-example", action="store_true", help="allow the example candidate (dry runs only)")
    sp = sub.add_parser("prepare", help="reset + export-new + export-tailor-backlog + batches")
    sp.add_argument("--fresh", action="store_true", help="fresh run: rows posted in the last 24h, hot backlog only")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--max", type=int, default=60, help="rows to export for rating")
    sp.add_argument("--size", type=int, default=10)
    sp.add_argument("--allow-example", action="store_true", help="allow the example candidate (dry runs only)")
    sp = sub.add_parser("rescore-prep", help="merge --pass 1 + top")
    sp.add_argument("--n", type=int, default=20)
    sp.add_argument("--size", type=int, default=10)
    sp = sub.add_parser("finish", help="merge --pass 2 + finalize + import-ratings + tailor-plan")
    sp.add_argument("--fresh", action="store_true", help="tailor only the hot rows")
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("publish", help="collect + import-ratings work/ready.jsonl")
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("merge")
    sp.add_argument("--pass", dest="pass_no", type=int, choices=[1, 2], required=True)
    sp = sub.add_parser("top")
    sp.add_argument("--n", type=int, default=20)
    sp.add_argument("--size", type=int, default=10)
    sub.add_parser("finalize")
    sub.add_parser("reset")
    sp = sub.add_parser("session-done", help="end of /retailor: the dashboard's tailor window closes about 30 s later")
    sp.add_argument("--dry-run", action="store_true", help="say what would happen; write no marker")
    sp = sub.add_parser("row-status", help="where one job stands in this run's work files (instead of grepping them)")
    sp.add_argument("--job-key", required=True)
    sp.add_argument("--dry-run", action="store_true", help="read-only either way")
    sp = sub.add_parser("tailor-plan")
    sp.add_argument("--top", type=int, help="default: tailor_top_n from targets.yaml")
    sp.add_argument("--only", nargs="*", default=None, metavar="JOB_KEY",
                    help="tailor only these job_keys (fresh runs pass the hot ones; none given = tailor none)")
    sp.add_argument("--dry-run", action="store_true", help="render base PDFs under work/base_dry only")
    sp = sub.add_parser("decide")
    sp.add_argument("--judgments", type=Path)
    sp.add_argument("--dry-run", action="store_true", help="do not copy PDFs into resumes/")
    sub.add_parser("collect")
    sp = sub.add_parser("notes")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--list", action="store_true", help="write work/notes_todo.jsonl: rows needing a note or plan")
    g.add_argument("--in", dest="src", type=Path, help="notes JSON to validate into work/notes.jsonl")
    return p


def run(args, runner: SheetRunner | None = None) -> dict:
    work: Path = args.work_dir
    cmd = args.cmd
    if cmd in ("prepare", "finish", "publish"):
        runner = runner or SheetRunner()
    if cmd == "prepare":
        return cmd_prepare(work, args.fresh, args.dry_run, args.size, args.max, args.allow_example, runner)
    if cmd == "rescore-prep":
        return cmd_rescore_prep(work, args.n, args.size)
    if cmd == "finish":
        return cmd_finish(work, args.fresh, args.dry_run, runner)
    if cmd == "publish":
        return cmd_publish(work, args.dry_run, runner)
    if cmd == "reset":
        return cmd_reset(work)
    if cmd == "session-done":
        return cmd_session_done(work, args.dry_run)
    if cmd == "row-status":
        return cmd_row_status(work, args.job_key, args.dry_run)
    if cmd == "batches":
        return cmd_batches(work, args.size, allow_example=args.allow_example)
    if cmd == "merge":
        return cmd_merge(work, args.pass_no)
    if cmd == "top":
        return cmd_top(work, args.n, args.size)
    if cmd == "finalize":
        return cmd_finalize(work)
    if cmd == "tailor-plan":
        return cmd_tailor_plan(work, args.top, args.dry_run, only=args.only)
    if cmd == "decide":
        return cmd_decide(work, args.judgments or work / "judgments.json", args.dry_run)
    if cmd == "collect":
        return cmd_collect(work)
    if args.list:
        return cmd_notes_list(work)
    return cmd_notes_import(work, args.src)


def main(argv: list[str] | None = None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    args = build_parser().parse_args(argv)
    try:
        report = run(args)
    except Exception as exc:  # noqa: BLE001 - validation, candidate and IO errors become one line for the skill
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.cmd == "merge" and not report["valid"]:
        print("ERROR: no valid ratings", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
