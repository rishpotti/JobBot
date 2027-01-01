"""
Glue for /learn-form: learn approved answers from an application form the user filled in by hand.

    python -m scripts.learn_tools facts                       (what JobBot already knows: form facts + answer bank)
    python -m scripts.learn_tools propose work/learn/X.json    (validate, drop sensitive items, write the review list)
    python -m scripts.learn_tools apply work/learn/X.json --approve all|1,3,4|all-except:2 [--dry-run]
    python -m scripts.learn_tools add-answer --question "<label>" --answer "<the user's words>" [--dry-run]
                                              (one answer the user typed in an apply session; sensitive fields refused)

Proposal file (written by the skill from the page it read):
    {"source": "<site or company>", "url": "...", "items": [
        {"question": "<field label as shown>", "answer": "<the user's value>", "kind": "new|differs|known",
         "current": "<what JobBot says now, for differs>", "note": "<optional, e.g. a form habit>"}]}

`apply` writes approved new/differs items to candidate/answer_bank.md (a differs item replaces the answer under the
same heading; a new item adds a heading). Nothing is written without --approve. No LLM calls.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parents[1]
KINDS = ("new", "differs", "known")
MAX_ITEMS = 200
MAX_ANSWER = 2000
# never learned: secrets, government ids, financial or birth data
SENSITIVE_RE = re.compile(
    r"pass(word|code|phrase)|\bpin\b|social security|\bssn\b|\bsin\b|tax id|\btin\b|passport|driver.?s? licen[cs]e|"
    r"national id|date of birth|birth ?date|\bdob\b|bank|routing|account number|iban|swift|credit card|card number|"
    r"\bcvv\b|security (question|answer)|mother.?s maiden|one.?time code|verification code|"
    r"\bein\b|employer identification|\bni number|national insurance|(permit|visa) (number|no\b)|aadhaa?r|\bpan\b",
    re.I)
# EEO / voluntary self-identification: never learned, whatever the user picked on a form. The user's standing choice
# (decided 2026-12-14) is "Decline to self-identify", kept in profile.yaml; learn-form must not ask about it again.
EEO_RE = re.compile(
    r"\beeo\b|self.?identif|voluntary disclosure|\bgender\b|\bsex\b|\brace\b|ethnicity|hispanic|latin[oax]|"
    r"veteran|disabilit|sexual orientation|transgender",
    re.I)
LONG_DIGITS_RE = re.compile(r"\d[\d\s-]{7,}\d")  # id-like numbers (phone numbers are allowed through the profile only)


class LearnError(Exception):
    pass


def _sensitive(item: dict) -> str | None:
    if EEO_RE.search(item["question"]):
        return "EEO question (standing choice: decline to self-identify)"
    if SENSITIVE_RE.search(item["question"]):
        return "sensitive field"
    if SENSITIVE_RE.search(item["answer"]):
        return "answer mentions a sensitive field"
    if LONG_DIGITS_RE.search(item["answer"]):
        return "looks like an id or account number"
    if item["question"].lstrip().startswith("#") or item["answer"].lstrip().startswith("#"):
        return "starts with # (would become a heading in the answer bank)"
    return None


def load_proposal(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LearnError(f"{path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise LearnError(f"{path}: needs an object with an items list")
    items = []
    for i, raw in enumerate(data["items"][:MAX_ITEMS], start=1):
        if not isinstance(raw, dict):
            raise LearnError(f"item {i}: not an object")
        q = re.sub(r"\s+", " ", str(raw.get("question", ""))).strip()
        a = re.sub(r"\s+", " ", str(raw.get("answer", ""))).strip()
        kind = str(raw.get("kind", "new")).strip().lower()
        if not q or not a:
            raise LearnError(f"item {i}: question and answer are required")
        if kind not in KINDS:
            raise LearnError(f"item {i}: kind must be one of {', '.join(KINDS)}")
        items.append({"question": q, "answer": a[:MAX_ANSWER], "kind": kind,
                      "current": re.sub(r"\s+", " ", str(raw.get("current", ""))).strip(),
                      "note": re.sub(r"\s+", " ", str(raw.get("note", ""))).strip()})
    return {"source": str(data.get("source", "")).strip(), "url": str(data.get("url", "")).strip(), "items": items}


def review(proposal: dict) -> tuple[list[dict], list[tuple[str, str]], str]:
    """(learnable items numbered from 1, dropped (question, why), review text)."""
    keep, dropped = [], []
    for it in proposal["items"]:
        why = _sensitive(it)
        if why:
            dropped.append((it["question"], why))
        elif it["kind"] != "known":
            keep.append(it)
    lines = [f"Learned from {proposal['source'] or 'a form'}: {len(keep)} to review"
             f" ({sum(i['kind'] == 'new' for i in keep)} new, {sum(i['kind'] == 'differs' for i in keep)} different)"]
    for n, it in enumerate(keep, start=1):
        tag = "NEW" if it["kind"] == "new" else "DIFFERS"
        line = f"{n}. [{tag}] {it['question']} -> {it['answer']}"
        if it["kind"] == "differs" and it["current"]:
            line += f"  (on file: {it['current']})"
        if it["note"]:
            line += f"  [{it['note']}]"
        lines.append(line)
    known = sum(i["kind"] == "known" for i in proposal["items"])
    lines.append(f"Already known: {known}. Not learned (sensitive): {len(dropped)}.")
    lines.append('Reply "ok" (all), "ok 1,3" (only those) or "ok except 2".')
    return keep, dropped, "\n".join(lines)


def parse_approve(spec: str, n: int) -> list[int]:
    spec = spec.strip().lower()
    if spec == "all":
        return list(range(1, n + 1))
    if spec.startswith("all-except:"):
        drop = parse_approve(spec.split(":", 1)[1], n)
        return [i for i in range(1, n + 1) if i not in drop]
    out = []
    for part in filter(None, (p.strip() for p in spec.split(","))):
        if not part.isdigit() or not 1 <= int(part) <= n:
            raise LearnError(f"--approve: {part!r} is not an item number from 1 to {n}")
        out.append(int(part))
    return sorted(set(out))


def _heading_re(question: str) -> re.Pattern:
    return re.compile(rf"^## {re.escape(question)}\s*$", re.M | re.I)


def merge_into_bank(bank_text: str, items: list[dict]) -> tuple[str, int, int]:
    """(new text, added, replaced). A differs item whose heading exists gets its answer replaced; else a new heading
    is appended under '## ...' with the answer (and the source note)."""
    text, added, replaced = bank_text.rstrip("\n") + "\n", 0, 0
    for it in items:
        if it["question"].lstrip().startswith("#") or it["answer"].lstrip().startswith("#"):
            raise LearnError(f"{it['question']!r}: a question or answer starting with # would corrupt the answer bank")
        m = _heading_re(it["question"]).search(text)
        if m:
            nxt = re.search(r"^## ", text[m.end():], re.M)
            end = m.end() + (nxt.start() if nxt else len(text) - m.end())
            text = text[:m.end()] + "\n" + it["answer"] + "\n\n" + text[end:].lstrip("\n")
            replaced += 1
        else:
            text = text.rstrip("\n") + f"\n\n## {it['question']}\n{it['answer']}\n"
            added += 1
    return text.rstrip("\n") + "\n", added, replaced


def bank_path() -> Path:
    from jobbot import candidate

    return Path(candidate.candidate_dir()) / "answer_bank.md"


def cmd_facts() -> str:
    from jobbot import candidate
    from scripts import apply_tools

    profile = candidate.load_profile()
    facts = apply_tools.form_facts(profile, [str(r) for r in (profile.get("work_authorization") or {})])
    skills = profile.get("form_skills") or []
    bank = candidate.load_text("answer_bank.md")
    return "\n".join(["## Form facts", *[f"- {f}" for f in facts],
                      "", "## Form skills", ", ".join(map(str, skills)), "", "## Answer bank", bank.strip()])


def main(argv: list[str] | None = None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    p = argparse.ArgumentParser(prog="learn_tools", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("facts")
    sp = sub.add_parser("propose")
    sp.add_argument("file", type=Path)
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("add-answer", help="save one answer the user typed (apply session) to the answer bank")
    sp.add_argument("--question", required=True)
    sp.add_argument("--answer", required=True)
    sp.add_argument("--dry-run", action="store_true")
    sp = sub.add_parser("apply")
    sp.add_argument("file", type=Path)
    sp.add_argument("--approve", required=True)
    sp.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    try:
        if args.cmd == "facts":
            print(cmd_facts())
            return 0
        if args.cmd == "add-answer":
            item = {"question": args.question.strip(), "answer": args.answer.strip(), "kind": "new"}
            if not item["question"] or not item["answer"]:
                raise LearnError("question and answer must not be empty")
            why = _sensitive(item)
            if why:
                raise LearnError(f"not saved: {why} (answer it in the form yourself)")
            bank = bank_path()
            old = bank.read_text(encoding="utf-8") if bank.is_file() else "# Approved screening answers\n"
            new, added, replaced = merge_into_bank(old, [item])
            if not args.dry_run:
                bank.write_text(new, encoding="utf-8")
            print(f"{'[dry-run] ' if args.dry_run else ''}answer bank: {added} added, {replaced} replaced")
            return 0
        proposal = load_proposal(args.file)
        keep, dropped, text = review(proposal)
        if args.cmd == "propose":
            if not args.dry_run:
                args.file.with_suffix(".review.md").write_text(text + "\n", encoding="utf-8")
            print(text)
            return 0
        chosen = [keep[i - 1] for i in parse_approve(args.approve, len(keep))] if keep else []
        bank = bank_path()
        old = bank.read_text(encoding="utf-8") if bank.is_file() else "# Approved screening answers\n"
        new, added, replaced = merge_into_bank(old, chosen)
        if not args.dry_run and chosen:
            bank.write_text(new, encoding="utf-8")
        tag = "[dry-run] " if args.dry_run else ""
        print(f"{tag}answer bank: {added} added, {replaced} replaced ({len(chosen)} approved of {len(keep)})")
        return 0
    except LearnError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
