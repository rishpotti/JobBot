"""Regex tagging of job-description requirements (clearance, citizenship, sponsorship, PhD)."""

from __future__ import annotations

import re

_I = re.IGNORECASE

_CLEARANCE_TERM = r"(?:clearance|ts\s*[/-]\s*sci|top\s+secret)"

_ACTIVE_RES = [
    re.compile(rf"\b(?:active|current|currently\s+(?:hold|possess|have))\b[^.\n]{{0,40}}?{_CLEARANCE_TERM}", _I),
    re.compile(
        r"\bmust\s+(?:possess|hold|have|maintain)\b"
        r"(?:(?!\bability\b|\bable\b|\bobtain|\beligib)[^.\n]){0,60}?\bclearance\b", _I),
]
_CLEARANCE_RE = re.compile(
    r"\b(?:(?:top\s+secret|secret|security|dod|government|federal)\s+clearance"
    r"|ts\s*[/-]\s*sci|top\s+secret|polygraph"
    r"|clearance\s+(?:eligib\w+|required)"
    r"|(?:obtain|eligib\w+\s+for|qualify\s+for)\b[^.\n]{0,40}?clearance)", _I)

_CITIZENSHIP_RE = re.compile(
    r"\b(?:u\.?\s?s\.?|united\s+states|american)\s+citizen(?:s|ship)?\b(?!\s+status)"
    r"|\bmust\s+be\s+a\s+(?:u\.?\s?s\.?\s+)?citizen\b", _I)

_SPONSOR_RES = [
    re.compile(
        r"\b(?:will\s+not|won't|cannot|can\s?not|can't|unable\s+to|not\s+able\s+to|"
        r"does\s+not|doesn't|do\s+not|don't|is\s+not\s+(?:able|willing)\s+to|not\s+(?:offer|provide))\s+"
        r"(?:(?!require|need)[\w-]+[\s,]+){0,4}?sponsor", _I),
    re.compile(r"\bno\s+(?:visa\s+|immigration\s+|employment\s+)?sponsorship", _I),
    re.compile(
        r"\bwithout\s+(?:the\s+need\s+(?:for|of)\s+)?"
        r"(?:(?:visa|immigration|employer|employment|current\s+or\s+future)\s+)*sponsorship", _I),
    re.compile(r"\bsponsorship\s+(?:is|are)\s+not\s+(?:available|offered|provided)", _I),
]

_PHD = r"ph\.?\s?d\b\.?"
_PHD_RES = [
    re.compile(
        rf"(?<!\bor\s)(?<!/)\b{_PHD}(?:\s+(?:degree|candidate))?"
        r"(?:\s+in\s+(?:(?!preferred|or\b|plus|desired|ideal|master|\bms\b)[\w/&-]+[\s,]+){1,6}?|\s+)"
        r"(?:is\s+|are\s+)?(?:required|mandatory)\b", _I),
    re.compile(
        rf"\b(?:requires?|must\s+have|must\s+hold|need)\s+(?:an?\s+)?(?:current\s+)?{_PHD}(?!\s*(?:/|or\b))", _I),
]


def tag(text: str) -> list[str]:
    t = text or ""
    out = []
    if any(r.search(t) for r in _ACTIVE_RES):
        out.append("clearance_active")
    elif _CLEARANCE_RE.search(t):
        out.append("clearance")
    if _CITIZENSHIP_RE.search(t):
        out.append("citizenship")
    if any(r.search(t) for r in _SPONSOR_RES):
        out.append("no_sponsorship")
    if any(r.search(t) for r in _PHD_RES):
        out.append("phd_required")
    return out
