"""`apply_tools session-start`: the supervisor's per-job housekeeping in one command (one JSON line).

It runs, in this order, exactly what the apply-batch skill used to run as separate commands:
  once per session (skipped with --next): notify ack-poll, sheet bank-sync (+ requeue), reclaim, expire --limit 150
  then, until one job is ready: sheet claim, sheet alive (closed -> expired, next job), sheet resume-check (outdated
  and live -> release, report "retailor"), the account check (no account -> release, next job), apply_tools prepare
  (error -> needs_human, next job) and, for Greenhouse/Lever/Ashby, the browser-free preflight. Required questions the
  preflight cannot match word for word are NOT gaps here: they come back in `preflight.unmatched` and the supervisor
  decides (apply_tools derived-answers: answers derived from the packet, or real gaps -> add-question + needs_human).
Every per-step command (`sheet claim`, `alive`, `resume-check`, `prepare`, ...) still works on its own.

It never dispatches an applier and never touches the Submit gate: one job per call, each with its own claim, its own
packet and its own approval later. Output (one JSON line): status ready | retailor | none, plus the job, the packet,
warnings and what was skipped and why.
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

from jobbot import jobqueue as q
from scripts import apply_tools as at
from scripts.apply_preflight import FETCH_ATS, run_preflight
from scripts.guard_helpers import session_path
from scripts.rating_tools import ToolError, posix_rel

MAX_SKIPS = 12  # jobs skipped (closed, no account, gaps, ...) before one call gives up
EXPIRE_LIMIT = 150


@dataclass
class Opts:
    ats: str | None = None
    job_keys: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    dry: bool = False
    allow_example: bool = False
    housekeeping: bool = True
    preflight: bool = True


def housekeeping(sh, work: Path, dry: bool) -> dict:
    """ack-poll, bank-sync (+ requeue of rows whose questions are answered), reclaim, expire. A failing step is
    reported, never fatal."""
    out: dict = {}

    def step(name, fn):
        try:
            out[name] = fn()
        except Exception as exc:  # noqa: BLE001 - one broken housekeeping step must not stop the session
            out[name] = f"error: {type(exc).__name__}: {str(exc)[:100]}"

    def ack():
        from jobbot import config
        from scripts import notify

        config.load_env()
        topic = config.env("NTFY_TOPIC")
        return len(notify.ack_poll(topic, dry).get("recorded", [])) if topic else "no topic"

    def bank():
        from jobbot import candidate

        done = q.bank_sync(sh, Path(candidate.candidate_dir()) / "answer_bank.md", dry)
        back = q.requeue_answered(sh, dry, work / "apply")
        return {"answers_copied": len(done), "back_to_ready": len(back)}

    step("ack_poll", ack)
    step("bank_sync", bank)
    step("reclaim", lambda: len(q.reclaim(sh, dry)))
    step("expire", lambda: len(q.expire(sh, dry, limit=EXPIRE_LIMIT)))
    return out


def _row(sh, key: str) -> dict:
    return next((r for r in q.need_tab(sh, "Jobs").rows if r["job_key"] == key), {})


def _gap_result(claim: dict, report: dict, resume: str, source: str = "preflight") -> dict:
    n = len(report["gaps"])
    return {"job_key": claim["job_key"], "status": "needs_human", "company": claim.get("company", ""),
            "title": claim.get("title", ""), "url": claim.get("url", ""), "ats": claim.get("ats", ""),
            "resume": resume, "reason": f"{source}: {n} required question{'s' if n != 1 else ''} not answered",
            "questions_added": [g["label"] for g in report["gaps"]], "actions": 0}


def _finish_needs_human(sh, claim: dict, reason: str, record_file: str, dry: bool) -> None:
    try:
        q.finish(sh, claim["job_key"], "needs_human", reason, "", record_file, "", dry)
    except (LookupError, ValueError):
        pass  # the row moved on (someone else changed it): nothing more to do for this job


def finish_with_gaps(sh, claim: dict, gaps: list[dict], resume: str, work: Path, root: Path, dry: bool,
                     source: str = "supervisor") -> dict:
    """Real gaps: add each to the Questions tab, write result.json, record it and finish the row needs_human (the
    result's questions_added is what requeue_answered reads). Writes nothing when dry."""
    k = claim["job_key"]
    res = _gap_result(claim, {"gaps": gaps}, resume, source)
    if dry:
        return res
    for g in gaps:
        q.add_question(sh, k, g["label"], g.get("type", "text"), " | ".join(g.get("options") or []), False)
    res_file = at.apply_dir(work, k) / "result.json"
    res_file.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    rec = posix_rel(at.cmd_record(res_file, work, root / "applications", False, False, root), root)
    _finish_needs_human(sh, claim, res["reason"], rec, False)
    return res


def session_start(sh, work: Path, root: Path, o: Opts, loaders=None, fetch=None) -> dict:
    """One call = one job (or the reason there is none). See the module docstring."""
    out: dict = {"skipped": []}
    if o.housekeeping:
        out["housekeeping"] = housekeeping(sh, work, o.dry)
    excl = list(o.exclude)
    pending = list(o.job_keys)
    skipped: list[list[str]] = out["skipped"]
    for _ in range(MAX_SKIPS):
        if o.job_keys and not pending:
            break
        key = pending.pop(0) if o.job_keys else None
        claim = q.claim(sh, o.ats, o.dry, job_key=key, exclude=excl, skip_without_account=key is None, work=work)
        if claim is None:
            if key:
                try:
                    why = q.claim_refusal(sh, key, o.dry)
                except Exception as exc:  # noqa: BLE001 - the reason is a courtesy; never fail the session on it
                    why = f"reason unknown ({str(exc)[:80]})"
                skipped.append([key, f"not claimed: {why}"])
                continue
            break
        k = claim["job_key"]
        excl.append(k)
        label = f"{claim.get('company', '')} - {claim.get('title', '')}".strip(" -")
        try:
            alive = q.check_alive(sh, k, o.dry)
        except LookupError:
            alive = {"alive": True}
        if not alive.get("alive", True):
            skipped.append([k, f"posting closed: {label}"])
            continue
        stale = False
        try:
            stale = q.resume_is_stale(_row(sh, k), q.resume_sources_mtime())
        except Exception:  # noqa: BLE001 - unknown is not stale
            stale = False
        notes = ["resume is outdated; a live run re-tailors it first"] if stale else []
        if stale and not o.dry:
            q.release(sh, k, "re-tailor", False)
            return {**out, "status": "retailor", "job_key": k, "company": claim.get("company", ""),
                    "title": claim.get("title", ""),
                    "next": f"run the retailor skill for {k}, then session-start --next --job {k}"}
        ats = str(claim.get("ats", "")).strip().lower()
        site = at.resolve_site(str(claim.get("url", "")), ats, at.account_walls(work))
        account = "not needed"
        if site:
            account = "exists" if at.account_exists(work, site) else "none"
        if account == "none":
            q.release(sh, k, f"account needed: {site}", o.dry)
            skipped.append([k, f"account needed: {site}"])
            continue
        claim_file = session_path(work / "apply" / "claim.json")
        claim_file.parent.mkdir(parents=True, exist_ok=True)
        claim_file.write_text(json.dumps(claim, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            rep = at.cmd_prepare(claim_file, work, root, o.dry, o.allow_example, None, loaders)
        except ToolError as exc:
            why = "indeed link" if str(exc).startswith("indeed link:") else str(exc)[:200]
            _finish_needs_human(sh, claim, why, "", o.dry)
            skipped.append([k, f"prepare failed: {why}"])
            continue
        except Exception:
            q.release(sh, k, "session-start error", o.dry)  # an unexpected failure must not leave the row applying
            raise
        pre = {"status": "skipped"}
        packet_path = root / rep["packet"]
        if o.preflight and ats in FETCH_ATS:
            pre = run_preflight(claim, packet_path.read_text(encoding="utf-8"), "", fetch)
        return {**out, "status": "ready", "job_key": k, "company": claim.get("company", ""),
                "title": claim.get("title", ""), "ats": ats, "packet": rep["packet"], "dir": rep["dir"],
                "resume": rep["resume"], "auto_submit": rep["auto_submit"], "action_cap": rep["action_cap"],
                "account": account, "warnings": notes + rep.get("warnings", []),
                "resumed_pages": rep.get("progress", []),
                "preflight": {"status": "unmatched" if pre["status"] == "gaps" else pre["status"],
                              "required": pre.get("required", 0), "warnings": pre.get("warnings", []),
                              "note": pre.get("note", ""),
                              "unmatched": [{"question": g["label"], "type": g["type"], "options": g["options"],
                                             "required": True} for g in pre.get("gaps", [])]}}
    return {**out, "status": "none"}


def run_session_start(args, work: Path) -> int:
    from jobbot import config
    from jobbot.sinks.sheet import ensure_tabs, open_sheet

    config.load_env()
    sh = open_sheet()
    if not args.dry_run:
        ensure_tabs(sh)
    keys = [k.strip() for raw in (args.job or []) for k in raw.split(",") if k.strip()]
    o = Opts(ats=args.ats, job_keys=keys, exclude=list(args.exclude or []), dry=args.dry_run,
             allow_example=args.allow_example, housekeeping=not args.next, preflight=not args.no_preflight)
    res = session_start(sh, work, work.parent, o)
    from scripts.guard_helpers import approval_channel

    res["approval_channel"] = approval_channel()
    print(f"approval channel: {res['approval_channel']}", file=sys.stderr)
    print(json.dumps(res, ensure_ascii=False))
    return 3 if res["status"] == "none" else 0


if __name__ == "__main__":
    sys.exit("run it as: python -m scripts.apply_tools session-start ...")
