"""Form-label helpers shared by `apply_tools fill-plan` and `apply_tools preflight`. Pure functions, no network, no LLM.

Everything a plan or a check may use as an answer comes from the packet's "Form facts" (profile.yaml) and its
"Approved answers" (answer_bank.md): this module only maps a field label to a value that is already there. A label it
does not recognise is left for the applier, never guessed.
"""
from __future__ import annotations

import re

REF_RE = re.compile(r"\bref_\d{1,7}\b")
QUOTED_RE = re.compile(r'"([^"]*)"')
TEXT_ROLES = ("textbox", "searchbox", "textarea", "input", "text", "email", "tel", "url", "number")
CHOICE_ROLES = ("combobox", "select", "listbox", "dropdown")
OTHER_ROLES = ("checkbox", "radio", "button", "link", "menuitem", "option", "switch")
FILE_ROLES = ("file",)
MAX_FIELDS = 400

# (label regex, packet fact keys to try in order). Matched against the label lowercased, without "*" or "(required)".
STANDARD_FIELDS: list[tuple[re.Pattern, tuple[str, ...]]] = [
    (re.compile(r"^(preferred |legal )?first name$|^given name$"), ("first name",)),
    (re.compile(r"^(preferred |legal )?last name$|^surname$|^family name$"), ("last name",)),
    (re.compile(r"^(full |legal |your )?name$"), ("full name",)),
    (re.compile(r"^(confirm )?(your )?(primary )?e-?mail( address)?$"), ("email",)),
    (re.compile(r"^phone (device )?type$|^phone device$"), ("phone device type",)),
    (re.compile(r"^(mobile |cell |primary )?(phone|telephone|mobile)( number)?$"), ("phone",)),
    (re.compile(r"^(current )?(location|city, state|city and state)( \(city\))?$"), ("location",)),
    (re.compile(r"^city$|^town$"), ("city",)),
    (re.compile(r"^(state|province|state/province)$"), ("state",)),
    (re.compile(r"^(zip|zip code|postal code|zip/postal code)$"), ("postal code",)),
    (re.compile(r"^country( of residence)?$"), ("country",)),
    (re.compile(r"^(address( line)? 1|street( address)?|address)$"), ("address line 1",)),
    (re.compile(r"^address( line)? 2$"), ("address line 2",)),
    (re.compile(r"linkedin"), ("linkedin",)),
    (re.compile(r"github"), ("github",)),
    (re.compile(r"^(portfolio|website|personal (website|site)|portfolio/website|other website)( url| link)?$"),
     ("portfolio", "website")),
]
RESUME_RE = re.compile(r"resume|cv\b|curriculum")
COVER_RE = re.compile(r"cover letter")
AUTOCOMPLETE_RE = re.compile(r"location|city")
# questions the packet answers through profile.yaml facts (work authorization, EEO, relocation, salary, start date)
PROFILE_BACKED_RE = re.compile(
    r"authoriz|sponsor|visa|work permit|right to work|relocat|salary|compensation|pay expect|gender|race|ethnic|"
    r"hispanic|latino|veteran|disab|start date|available to start|notice period|pronoun", re.I)
CONSENT_RE = re.compile(r"consent|privacy|terms|acknowledg|i agree|i have read|certify|attest|accept", re.I)


def canon_label(label: str) -> str:
    s = re.sub(r"\(\s*required\s*\)|\brequired\b|[*✱]", " ", str(label or ""), flags=re.I)
    s = re.sub(r"\s+", " ", s).strip(" :?.\t").lower()
    return s


def clean_for_print(text: str, limit: int = 60) -> str:
    """Page text echoed back to the applier: letters, digits and a little punctuation only (page text is data)."""
    return re.sub(r"[^A-Za-z0-9 ,.'/?_()-]", "", str(text or ""))[:limit].strip()


def parse_facts(packet_text: str) -> dict[str, str]:
    """`- Key: value` lines of the packet's Form facts section -> {key lowercased: value} (first one wins)."""
    facts: dict[str, str] = {}
    on = False
    for ln in packet_text.splitlines():
        if ln.startswith("## "):
            on = ln[3:].strip().lower().startswith("form facts")
            continue
        if on and ln.startswith("- ") and ": " in ln:
            k, v = ln[2:].split(": ", 1)
            facts.setdefault(k.strip().lower(), v.strip())
    return facts


def standard_value(label: str, facts: dict[str, str]) -> str | None:
    """The packet value for a standard identity/contact field label, or None."""
    lab = canon_label(label)
    if not lab:
        return None
    for rx, keys in STANDARD_FIELDS:
        if rx.search(lab):
            for k in keys:
                if facts.get(k):
                    return facts[k]
            return None
    return None


def parse_page(text: str) -> list[dict]:
    """Fields of one `read_page` (interactive) dump: {ref, role, label}. Tolerant of formats: any line holding a
    `ref_N` token, with the first quoted string as the label and the first known role word as the role."""
    out: list[dict] = []
    seen: set[str] = set()
    for ln in str(text or "").splitlines():
        m = REF_RE.search(ln)
        if not m or m.group(0) in seen:
            continue
        low = ln.lower()
        role = next((r for r in (*FILE_ROLES, *TEXT_ROLES, *CHOICE_ROLES, *OTHER_ROLES)
                     if re.search(rf"(?<![a-z]){r}(?![a-z])", low)), "")
        q = QUOTED_RE.search(ln)
        label = q.group(1) if q else ""
        if not label:  # "textbox: First Name [ref_3]" style
            label = re.sub(REF_RE, "", re.sub(r"[\[\]]", "", ln.split(":", 1)[1] if ":" in ln else ln)).strip()
        seen.add(m.group(0))
        out.append({"ref": m.group(0), "role": role, "label": label})
        if len(out) >= MAX_FIELDS:
            break
    return out


def build_plan(page_text: str, packet_text: str, resume: str, cover: str = "") -> dict:
    """Advisory plan: {"form_input": [(ref, label, value)], "upload": [(ref, label, path)], "left": [(label, why)]}.
    Values only from the packet's Form facts; files only the packet's resume/cover letter paths."""
    facts = parse_facts(packet_text)
    plan: dict = {"form_input": [], "upload": [], "left": []}
    for f in parse_page(page_text):
        role, label = f["role"], f["label"]
        lab = canon_label(label)
        if role in OTHER_ROLES:
            continue
        if role in FILE_ROLES or (role == "" and RESUME_RE.search(lab) and "upload" in lab):
            if RESUME_RE.search(lab) and resume:
                plan["upload"].append((f["ref"], label, resume))
            elif COVER_RE.search(lab) and cover:
                plan["upload"].append((f["ref"], label, cover))
            else:
                plan["left"].append((label, "file field not covered by the packet"))
            continue
        if role not in TEXT_ROLES and role not in CHOICE_ROLES:
            continue
        val = standard_value(label, facts)
        if val is None:
            if lab:
                plan["left"].append((label, "not a plain packet fact: answer from Approved answers or add-question"))
            continue
        kind = "choice" if role in CHOICE_ROLES else "text"
        plan["form_input"].append((f["ref"], label, val, kind))
    return plan


def render_plan(plan: dict, job: str) -> str:
    L = [f"FILL-PLAN {job} (advisory, values come only from the packet). Send the form_input lines as ONE parallel "
         "batch, then handle the leftovers; do the upload LAST (the form's resume parser can prefill and overwrite "
         "typed fields)."]
    for ref, label, val, kind in plan["form_input"]:
        note = ""
        if kind == "choice":
            note = " (dropdown: use the option text that matches)"
        elif AUTOCOMPLETE_RE.search(canon_label(label)):
            note = " (autocomplete: after this, find the first suggestion and click it once)"
        L.append(f"form_input {ref} = {val}   # {clean_for_print(label)}{note}")
    for ref, label, path in plan["upload"]:
        L.append(f"file_upload {ref} {path}   # {clean_for_print(label)} (LAST)")
    if plan["left"]:
        L.append("LEFT FOR YOU (not filled by the plan):")
        L += [f"  - {clean_for_print(lbl)}: {why}" for lbl, why in plan["left"][:40]]
    if not plan["form_input"] and not plan["upload"]:
        L.append("(no field matched the packet; read the page yourself)")
    return "\n".join(L) + "\n"
