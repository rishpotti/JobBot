"""
Render a tailored one-page resume from a plan JSON.

    python -m scripts.render_resume plan.json [--out-dir resumes] [--work-dir work] [--engine tectonic] [--dry-run]

plan.json: {"job_key": "...", "company": "Acme", "variant": "ml|as|swe|ds",
            "swaps": [{"remove": "<bullet id>", "add": "<bullet id>"}],
            "rewords": [{"id": "<bullet id>", "text": "..."}],
            "skills_order": ["<skill id or name>", ...],      (job-keyword skills first within their category)
            "skills_add": ["<skill id>", ...],                (must exist in resume_master.yaml or supplement.yaml)
            "skills_drop": ["<skill id>", ...],
            "removes": ["<bullet id>", ...],                 (bullets dropped; an emptied role/project goes)
            "adds": ["<bullet id>", ...],                    (extra bullets, nothing removed)
            "drop_summary": true,                            (leave the Summary section out)
            "must_haves": [...], "nice_to_haves": [...]}        (the last two drive cutting and coverage)

Steps: build from variants + master + supplement, truth-check rewords (revert on any new number or tool), render
Jinja -> LaTeX -> PDF, enforce one page (drop the least relevant bullet and rebuild), check the text layer
(name/email/phone, keyword coverage vs the base variant), write work/diffs/<job_key>.txt and
resumes/<Company>_<Title>_<hash>/<Name>_Resume_<Company>.pdf. If no LaTeX engine is installed, only the .tex is written.
Skill operations (skills_add / skills_drop) take skill ids only; an unknown id, an added skill without a category, or a
drop that would empty one of the skills-line categories is a validation error (exit 1). If the page overflows, added
skills are reverted before any bullet is cut; if the base variant ships instead, every skill operation is reverted too.
The report lists supplement ("sup-") bullets and skills used under "supplement_used".
Prints a JSON report. No LLM calls.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import jinja2

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.coverage import forms, load_synonyms, match_requirements, norm, pdf_text  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_DIR = ROOT / "templates"
MAX_CUTS = 40

_TEX_MAP = {
    "\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_", "{": r"\{", "}": r"\}",
    "~": r"\textasciitilde{}", "^": r"\textasciicircum{}", "<": r"\textless{}", ">": r"\textgreater{}",
    "|": "$|$", "\u2013": "--", "\u2014": "---", "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u00a0": " ",
}


def tex_escape(text: object) -> str:
    return "".join(_TEX_MAP.get(c, c) for c in str(text if text is not None else ""))


class Raw(str):
    """Pre-built LaTeX that must not be escaped again."""


def _finalize(value):
    if value is None:
        return ""
    return value if isinstance(value, Raw) else tex_escape(value)


def make_env(template_dir: Path = TEMPLATE_DIR) -> jinja2.Environment:
    return jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(template_dir)),
        block_start_string="<%", block_end_string="%>", variable_start_string="<<", variable_end_string=">>",
        comment_start_string="<#", comment_end_string="#>", trim_blocks=True, lstrip_blocks=True,
        finalize=_finalize, autoescape=False, undefined=jinja2.StrictUndefined,
    )


# --------------------------------------------------------------------------- data model

def _as_dict(obj) -> dict:
    if isinstance(obj, dict):
        return obj
    return dict(vars(obj))


class Master:
    """Index over roles, projects and skills (master and supplement already merged)."""

    def __init__(self, data: dict):
        data = _as_dict(data)
        self.entries: dict[str, dict] = {}
        self.entry_kind: dict[str, str] = {}
        self.bullets: dict[str, dict] = {}
        self.bullet_entry: dict[str, str] = {}
        self.entry_order: dict[str, int] = {}
        for kind, key in (("experience", "roles"), ("projects", "projects")):
            canon: dict[tuple, str] = {}
            for ent in data.get(key) or []:
                # roles/projects repeated in the supplement (same company+title, or same name) share one block
                who = str(ent.get("company") or ent.get("name") or "")
                ident = (kind, norm(who), norm(str(ent.get("title") or "")))
                eid = canon.setdefault(ident, ent["id"])
                if eid == ent["id"]:
                    self.entries[eid] = ent
                    self.entry_kind[eid] = kind
                    self.entry_order[eid] = len(self.entry_order)
                for b in ent.get("bullets") or []:
                    self.bullets[b["id"]] = b
                    self.bullet_entry[b["id"]] = eid
        self.skills = {s["id"]: s for s in data.get("skills") or []}
        self.extras: list[dict] = list(data.get("extras") or [])
        self.skill_categories: tuple[str, ...] | None = (
            tuple(data["skill_categories"]) if data.get("skill_categories") else None)
        # resume_master.yaml `experience_heading:` (e.g. "Work Experience"); default "Experience"
        self.experience_heading: str = str(data.get("experience_heading") or "Experience").strip() or "Experience"

    def skill_terms(self) -> set[str]:
        out: set[str] = set()
        for s in self.skills.values():
            out.add(norm(s["name"]))
            out.update(norm(a) for a in s.get("aliases") or [])
        return out


def build_resume(master: Master, variants: dict, plan: dict, log: list[str]) -> dict:
    """Return {"experience": {entry_id: [bullet ids]}, "projects": {...}, "skills": [ids], "texts": {id: text}}."""
    variants = variants.get("variants", variants)
    v = variants.get(plan["variant"])
    if v is None:
        raise ValueError(f"unknown variant {plan['variant']!r}")
    secs = v.get("sections", {})
    res: dict = {"experience": {}, "projects": {}, "skills": list(secs.get("skills") or []), "texts": {}}
    for kind in ("experience", "projects"):
        for bid in secs.get(kind) or []:
            if bid not in master.bullets:
                log.append(f"variant references unknown bullet {bid}; skipped")
                continue
            res[kind].setdefault(master.bullet_entry[bid], []).append(bid)

    for sw in plan.get("swaps") or []:
        rem, add = sw.get("remove"), sw.get("add")
        if add not in master.bullets:
            log.append(f"swap add {add} not in master/supplement; swap skipped")
            continue
        spot = None
        for kind in ("experience", "projects"):
            for eid, ids in res[kind].items():
                if rem in ids:
                    spot = (eid, ids, ids.index(rem))
                    ids.remove(rem)
        if spot is None:
            log.append(f"swap remove {rem} is not on the resume; swap skipped")
            continue
        if master.bullet_entry[add] == spot[0]:
            spot[1].insert(spot[2], add)  # same role block: the new bullet takes the removed one's position
        else:
            _add_bullet(master, res, add)
        log.append(f"swap: {rem} -> {add}")
    for rem in plan.get("removes") or []:  # bullets taken off with nothing in their place
        hit = [ids for kind in ("experience", "projects") for ids in res[kind].values() if rem in ids]
        for ids in hit:
            ids.remove(rem)
        log.append(f"remove: {rem}" if hit else f"remove {rem} is not on the resume; skipped")
    on_page = {b for kind in ("experience", "projects") for ids in res[kind].values() for b in ids}
    for add in plan.get("adds") or []:  # extra bullets, nothing removed (the one-page cut still applies)
        if add not in master.bullets:
            log.append(f"add {add} not in master/supplement; skipped")
        elif add not in on_page:
            _add_bullet(master, res, add)
            on_page.add(add)
            log.append(f"add: {add}")
    for kind in ("experience", "projects"):
        res[kind] = {eid: ids for eid, ids in res[kind].items() if ids}

    res["skills"] = [s for s in res["skills"] if s in master.skills]
    res["skills_added"] = _skill_ops(master, res, plan, log)

    order = plan.get("skills_order") or []
    if order:
        by_name = {norm(s["name"]): sid for sid, s in master.skills.items()}
        front = [by_name.get(norm(o), o) for o in order]
        front = [s for s in front if s in master.skills]
        res["skills"] = front + [s for s in res["skills"] if s not in front]
    res["skills"] = [s for s in res["skills"] if s in master.skills]

    for bid, b in master.bullets.items():
        res["texts"][bid] = b["text"]
    for rw in plan.get("rewords") or []:
        ok, why = truth_check(master, rw["id"], rw["text"])
        if ok:
            res["texts"][rw["id"]] = rw["text"]
        else:
            log.append(f"reword of {rw['id']} reverted: {why}")
    return res


def _id_list(plan: dict, key: str) -> list[str]:
    raw = plan.get(key) or []
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ValueError(f"{key} must be a list of skill ids")
    return [x.strip() for x in raw]


def _skill_ops(master: Master, res: dict, plan: dict, log: list[str]) -> list[str]:
    """Applies plan skills_drop then skills_add to res["skills"]; returns the ids actually added.
    Any id that is not a skill in the master/supplement, an added skill with no category, or a drop that empties a
    category of the skills line raises ValueError (the caller exits non-zero)."""
    drops, adds = _id_list(plan, "skills_drop"), _id_list(plan, "skills_add")
    for sid in [*drops, *adds]:
        if sid not in master.skills:
            raise ValueError(f"skill id {sid!r} is not in resume_master.yaml or supplement.yaml")
    cats_before = {master.skills[x].get("category") for x in res["skills"]}
    for sid in drops:
        if sid in res["skills"]:
            res["skills"].remove(sid)
            log.append(f"skill dropped: {sid}")
        else:
            log.append(f"skill drop {sid} is not on the resume; skipped")
    added = []
    for sid in adds:
        if not master.skills[sid].get("category"):
            raise ValueError(f"skill {sid!r} has no category; it cannot go on the skills line")
        if sid in res["skills"]:
            log.append(f"skill add {sid} is already on the resume; skipped")
            continue
        res["skills"].append(sid)
        added.append(sid)
        log.append(f"skill added: {sid}")
    emptied = cats_before - {master.skills[x].get("category") for x in res["skills"]}
    if emptied:
        raise ValueError(f"skills_drop would empty the skills-line categor{'ies' if len(emptied) > 1 else 'y'} "
                         f"{', '.join(sorted(map(str, emptied)))}")
    return added


def _add_bullet(master: Master, res: dict, bid: str) -> None:
    eid = master.bullet_entry[bid]
    kind = master.entry_kind[eid]
    res[kind].setdefault(eid, []).append(bid)


# --------------------------------------------------------------------------- truth check

_NUM = re.compile(r"(?<![A-Za-z0-9.,])\d[\d,]*(?:\.\d+)?")
_TECH = re.compile(r"[A-Za-z][A-Za-z0-9+#./-]*")


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "").rstrip(".") for n in _NUM.findall(text)}


def _allowed_terms(master: Master, bullet: dict, groups: list[list[str]]) -> set[str]:
    """Normalized terms a reword of this bullet may use beyond its own text: its tags (and their synonyms) plus
    the names and aliases of every skill that one of those tags (or the bullet text) points at."""
    seeds = {norm(t) for t in bullet.get("tags") or []}
    src_norm = norm(bullet["text"])
    out: set[str] = set()
    for t in seeds:
        out.update(forms(t, groups))
    for s in master.skills.values():
        names = {norm(s["name"]), *(norm(a) for a in s.get("aliases") or [])}
        expanded: set[str] = set()
        for n in names:
            expanded.update(forms(n, groups))
        if expanded & out or any(re.search(r"(?<![a-z0-9+#])" + re.escape(n) + r"(?![a-z0-9+#])", src_norm)
                                 for n in names):
            out.update(expanded)
    return out


def truth_check(master: Master, bullet_id: str, new_text: str,
                groups: list[list[str]] | None = None) -> tuple[bool, str]:
    """Numbers must be a subset of the source bullet's; any new tool/skill word must be one of the bullet's tags
    (or the name/alias of a skill those tags point at)."""
    groups = load_synonyms() if groups is None else groups
    b = master.bullets.get(bullet_id)
    if b is None:
        return False, "unknown bullet id"
    source = " ".join([b["text"], *map(str, b.get("metrics") or [])])
    extra_nums = _numbers(new_text) - _numbers(source)
    if extra_nums:
        return False, f"new number(s) {sorted(extra_nums)}"

    skills = master.skill_terms()
    tag_terms = _allowed_terms(master, b, groups)
    src_norm = norm(source)
    allowed: set[str] = set(tag_terms)
    for t in {src_norm}:
        allowed.update(forms(t, groups))
    allowed_tokens = {norm(t) for t in _TECH.findall(source)}
    for t in tag_terms:
        allowed_tokens.update(norm(x) for x in _TECH.findall(t))
    for tok in list(allowed_tokens):
        for f in forms(tok, groups):
            allowed_tokens.update(norm(x) for x in _TECH.findall(f))

    new_norm = norm(new_text)
    # known vocabulary (synonym groups and the candidate's own skills): a term in the reword that has no
    # counterpart in the source or the bullet's tags is a new tool
    vocab = {f for g in groups for f in g if " " in f or len(f) > 3} | skills
    src_forms = set()
    for term in vocab | {f for g in groups for f in g}:
        if re.search(r"(?<![a-z0-9+#])" + re.escape(term) + r"(?![a-z0-9+#])", src_norm):
            src_forms.update(forms(term, groups))
    for term in sorted(vocab):
        if re.search(r"(?<![a-z0-9+#])" + re.escape(term) + r"(?![a-z0-9+#])", new_norm):
            if term in src_forms or term in tag_terms or (forms(term, groups) & (src_forms | tag_terms)):
                continue
            return False, f"new tool/skill {term!r} (not in this bullet's tags)"

    sentences_start = {m.start() for m in re.finditer(r"(?:^|[.!?]\s+)([A-Za-z])", new_text)}
    for m in _TECH.finditer(new_text):
        tok = m.group(0).strip(".-/")
        if not tok or norm(tok) in allowed_tokens or norm(tok) in allowed:
            continue
        looks_technical = (
            any(c.isdigit() for c in tok) or any(c in tok for c in "+#.") and len(tok) > 2
            or (tok[0].isupper() and any(c.isupper() for c in tok[1:]))
            or (tok.isupper() and len(tok) >= 2)
            or (tok[0].isupper() and m.start() not in sentences_start and m.start() != 0)
        )
        if looks_technical:
            return False, f"new tool/skill {tok!r}"
    return True, ""


# --------------------------------------------------------------------------- relevance and cutting

def relevance(master: Master, bid: str, must: list[str], groups: list[list[str]]) -> float:
    b = master.bullets[bid]
    tags = {norm(t) for t in b.get("tags") or []}
    text = norm(b["text"])
    score = 0.0
    for req in must:
        fs = forms(req, groups)
        if fs & tags:
            score += 1.0
        elif any(re.search(r"(?<![a-z0-9+#])" + re.escape(f) + r"(?![a-z0-9+#])", text) for f in fs):
            score += 0.5
    return score


def cut_lowest(master: Master, res: dict, must: list[str], groups: list[list[str]], log: list[str]) -> bool:
    """Drop the lowest-relevance bullet (ties: the latest on the page). Keeps one bullet per entry when possible."""
    cands: list[tuple[float, int, str, str, str]] = []
    pos = 0
    for kind in ("experience", "projects"):
        for eid, ids in res[kind].items():
            for bid in ids:
                pos += 1
                cands.append((relevance(master, bid, must, groups), -pos, bid, kind, eid))
    multi = [c for c in cands if len(res[c[3]][c[4]]) > 1]
    pool = multi or cands
    if not pool:
        return False
    score, _, bid, kind, eid = min(pool)
    res[kind][eid].remove(bid)
    if not res[kind][eid]:
        del res[kind][eid]
    log.append(f"one-page cut: dropped {bid} (relevance {score:g})")
    return True


# --------------------------------------------------------------------------- context, tex, pdf

def _dates(start, end) -> str:
    s, e = str(start or ""), str(end or "")
    return f"{s} -- {e}".strip(" -") if s or e else ""


def _link(url: str, label: str, underline: bool = True) -> Raw:
    safe = re.sub(r"([%#&])", r"\\\1", str(url))
    text = tex_escape(label)
    return Raw(f"\\href{{{safe}}}{{\\underline{{{text}}}}}" if underline else f"\\href{{{safe}}}{{{text}}}")


def header_items(profile: dict) -> list[Raw]:
    """Header line pieces in order: phone, email, links, extra. Falls back to the plain contact fields."""
    hdr = profile.get("resume_header")
    if isinstance(hdr, dict) and hdr:
        items: list[Raw] = []
        ul = hdr.get("underline_links", True) is not False  # resume_header.underline_links: false = plain links
        if hdr.get("phone"):
            items.append(Raw(tex_escape(hdr["phone"])))
        if hdr.get("email"):
            items.append(_link(f"mailto:{hdr['email']}", hdr["email"], ul))
        items += [_link(lk["url"], lk["label"], ul) for lk in hdr.get("links") or []]
        if hdr.get("extra"):
            items.append(Raw(tex_escape(hdr["extra"])))
        return items
    links = profile.get("links") or {}
    plain = [profile.get("phone"), profile.get("email"), profile.get("location")]
    plain += [links.get(k) for k in ("linkedin", "github", "website")]
    return [Raw(tex_escape(c)) for c in plain if c]


def education_rows(profile: dict) -> list[dict]:
    rows = []
    for e in profile.get("education") or []:
        deg = e.get("degree_line") or ", ".join(str(x) for x in (e.get("degree"), e.get("field")) if x)
        gpa = e.get("gpa_display") or (f"GPA: {e['gpa']}" if e.get("gpa") else "")
        rows.append({"school": e.get("school"), "location": e.get("location") or "", "degree_line": deg,
                     "gpa_display": gpa, "dates": e.get("dates") or _dates(e.get("start"), e.get("end"))})
    return rows


def skill_lines(master: Master, skill_ids: list[str]) -> list[dict]:
    """Skills grouped by category in the configured display order (resume_master.yaml `skill_categories`, else the
    default five); names keep their order within a category."""
    from jobbot.candidate import SKILL_CATEGORIES

    configured = master.skill_categories or SKILL_CATEGORIES

    cats: dict[str, list[str]] = {}
    for sid in skill_ids:
        s = master.skills[sid]
        cats.setdefault(s.get("category") or "Skills", []).append(s["name"])
    order = [c for c in configured if c in cats] + [c for c in cats if c not in configured]
    return [{"category": c, "names": ", ".join(cats[c])} for c in order]


def build_context(profile: dict, master: Master, res: dict, variant: dict) -> dict:
    profile = _as_dict(profile)

    def entries(kind: str) -> list[dict]:
        out = []
        for eid, ids in sorted(res[kind].items(), key=lambda kv: master.entry_order[kv[0]]):
            ent = master.entries[eid]
            d = {"bullets": [res["texts"][b] for b in ids],
                 "dates": ent.get("dates") or _dates(ent.get("start"), ent.get("end"))}
            if kind == "experience":
                d.update(company=ent.get("company"), title=ent.get("title"), location=ent.get("location") or "")
            else:
                d.update(name=ent.get("name"), stack=ent.get("stack") or "", link=ent.get("link") or "")
            out.append(d)
        return out

    extras = [{"label": x["label"], "text": x["text"]} for x in master.extras]
    return {
        "name": profile.get("name", ""),
        "header_items": header_items(profile),
        "summary": variant.get("summary") or "",
        "education": education_rows(profile),
        "experience": entries("experience"),
        "experience_heading": master.experience_heading,
        "projects": entries("projects"),
        "skills": skill_lines(master, res["skills"]),
        "extras": extras,
    }


def resume_text(master: Master, res: dict, variant: dict) -> str:
    """Plain text of the planned resume (summary, skills lines, bullets) for keyword counting."""
    ctx = build_context({}, master, res, variant)
    parts = [ctx["summary"]]
    parts += [f"{s['category']}: {s['names']}" for s in ctx["skills"]]
    for kind in ("experience", "projects"):
        for ent in ctx[kind]:
            parts.append(str(ent.get("title") or ent.get("name") or ""))
            parts.append(str(ent.get("stack") or ""))
            parts += ent["bullets"]
    return "\n".join(p for p in parts if p)


def render_tex(ctx: dict, env: jinja2.Environment | None = None) -> str:
    return (env or make_env()).get_template("resume.tex.j2").render(**ctx)


def _jobbot_bin() -> Path:
    return Path.home() / ".jobbot" / "bin"


def find_engine(preferred: str = "tectonic") -> str | None:
    """An engine name on PATH, else tectonic from ~/.jobbot/bin (where the user guide installs it): returned as a
    full path, which compile_pdf runs as is."""
    for eng in (preferred, "tectonic", "lualatex"):
        if eng and shutil.which(eng):
            return eng
    for name in ("tectonic.exe", "tectonic"):
        local = _jobbot_bin() / name
        if local.is_file():
            return str(local)
    return None


def compile_pdf(tex_path: Path, engine: str) -> Path:
    """Compile tex_path with the engine; returns the PDF path. Raises RuntimeError on failure."""
    outdir = tex_path.parent
    if Path(engine).stem.lower() == "tectonic":
        cmd = [engine, "--outdir", str(outdir), str(tex_path)]
    else:
        cmd = [engine, "-interaction=nonstopmode", "-halt-on-error", f"-output-directory={outdir}", str(tex_path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    pdf = tex_path.with_suffix(".pdf")
    if proc.returncode != 0 or not pdf.exists():
        raise RuntimeError(f"{engine} failed: {(proc.stderr or proc.stdout)[-500:]}")
    return pdf


def page_count(pdf: Path) -> int:
    from pypdf import PdfReader

    return len(PdfReader(str(pdf)).pages)


def text_layer_problems(profile: dict, text: str) -> list[str]:
    profile = _as_dict(profile)
    hdr = profile.get("resume_header") if isinstance(profile.get("resume_header"), dict) else {}
    profile = {**profile, "email": hdr.get("email") or profile.get("email"),
               "phone": hdr.get("phone") or profile.get("phone")}
    problems = []
    flat = re.sub(r"\s+", " ", text)
    pos = {}
    name = str(profile.get("name", ""))
    if name and name.lower() in flat.lower():
        pos["name"] = flat.lower().index(name.lower())
    else:
        problems.append("name not extractable")
    email = str(profile.get("email", ""))
    if email and email.lower() in flat.lower().replace(" ", ""):
        pos["email"] = flat.lower().replace(" ", "").index(email.lower())
    else:
        problems.append("email not extractable")
    phone = re.sub(r"\D", "", str(profile.get("phone", "")))
    if phone and phone in re.sub(r"\D", "", flat):
        pass
    else:
        problems.append("phone not extractable")
    if "name" in pos and pos["name"] > 200:
        problems.append("name is not at the top of the text layer")
    return problems


def keyword_score(text: str, must: list[str], nice: list[str]) -> tuple[int, int]:
    m = match_requirements(must, nice, text)
    return len(m["must_matched"]), len(m["nice_matched"])


def plan_lines(master: Master, res: dict) -> list[str]:
    lines = []
    for kind in ("experience", "projects"):
        for eid, ids in res[kind].items():
            lines.append(f"## {kind}: {eid}")
            lines += [f"[{b}] {res['texts'][b]}" for b in ids]
    lines.append("## skills: " + ", ".join(master.skills[s]["name"] for s in res["skills"]))
    return lines


def safe_part(s: str, keep: str = "") -> str:
    return re.sub(rf"[^A-Za-z0-9{re.escape(keep)}]", "", s)


def job_subdir(job_key: str) -> str:
    """Per-job folder under resumes/, so two jobs at one company never overwrite each other."""
    from scripts.rating_tools import safe_key

    return safe_key(job_key)


def _slug(text: str, limit: int) -> str:
    """Words of `text` as A-z0-9 runs joined by "-", cut at a word boundary to at most `limit` characters."""
    import unicodedata

    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()  # Société -> Societe
    out = ""
    for w in re.findall(r"[A-Za-z0-9]+", text):
        nxt = f"{out}-{w}" if out else w
        if len(nxt) > limit:
            break
        out = nxt
    return out or re.sub(r"[^A-Za-z0-9]", "", str(text or ""))[:limit]


def resume_dir(job_key: str, company: str = "", title: str = "") -> str:
    """Per-job folder under resumes/, readable by a person: <Company>_<Title>_<8 hex of the job key>
    (e.g. Tacit-Labs_Research-Engineer-Scientific-Environments_49dfd91a). The hash is the one safe_key uses, so
    two jobs with the same company and title never share a folder."""
    from scripts.rating_tools import safe_key

    tail = safe_key(job_key).rsplit("_", 1)[-1]
    return "_".join(x for x in (_slug(company, 30) or "Company", _slug(title, 50), tail) if x)


def pdf_filename(profile: dict, company: str) -> str:
    name = re.sub(r"\s+", "_", str(_as_dict(profile).get("name", "")).strip())
    name = re.sub(r"[^A-Za-z0-9_-]", "", name) or "Resume"
    return f"{name}_Resume_{safe_part(company, '-') or 'Company'}.pdf"


# --------------------------------------------------------------------------- main flow

def render(plan: dict, profile: dict, master_data: dict, variants: dict, *, out_dir: Path, work_dir: Path,
           engine: str | None = None, dry_run: bool = False, compiler=compile_pdf) -> dict:
    master = Master(master_data)
    groups = load_synonyms()
    log: list[str] = []
    must = list(plan.get("must_haves") or [])
    nice = list(plan.get("nice_to_haves") or [])
    vdef = variants.get("variants", variants)[plan["variant"]]
    if plan.get("drop_summary"):
        vdef = {**vdef, "summary": ""}  # the template leaves the Summary section out when it is empty
    raw_key = str(plan.get("job_key") or "job")
    job_key = job_subdir(raw_key)  # same name rating_tools.safe_key gives work/diffs and work/plans files
    report: dict = {"job_key": plan.get("job_key"), "variant": plan["variant"], "log": log, "pdf": None, "tex": None,
                    "pages": None, "shipped": None, "skipped_pdf": False}

    base_plan = {"variant": plan["variant"], "skills_order": []}
    base = build_resume(master, variants, base_plan, [])
    res = build_resume(master, variants, plan, log)
    if dry_run:
        report["lines"] = plan_lines(master, res)
        report["supplement_used"] = supplement_used(master, res)
        return report

    env = make_env()
    tex_dir = work_dir / "tex"
    tex_dir.mkdir(parents=True, exist_ok=True)

    def build_pdf(r: dict, tag: str) -> tuple[Path | None, int | None, Path]:
        tex_path = tex_dir / f"{job_key}{tag}.tex"
        tex_path.write_text(render_tex(build_context(profile, master, r, vdef), env), encoding="utf-8")
        if engine is None:
            return None, None, tex_path
        pdf = compiler(tex_path, engine)
        return pdf, page_count(pdf), tex_path

    pdf, pages, tex_path = build_pdf(res, "")
    report["tex"] = str(tex_path)
    if pdf is None:
        report["skipped_pdf"] = True
        log.append("no LaTeX engine (tectonic/lualatex) found: wrote .tex only; PDF steps skipped")
        _write_diff(work_dir, job_key, master, base, res)
        report["supplement_used"] = supplement_used(master, res)
        return report

    if pages and pages > 1 and res["skills_added"]:
        log.append(f"page overflow: skill additions reverted ({', '.join(res['skills_added'])})")
        res["skills"] = [x for x in res["skills"] if x not in res["skills_added"]]
        res["skills_added"] = []
        pdf, pages, tex_path = build_pdf(res, "")
    cuts = 0
    while pages and pages > 1 and cuts < MAX_CUTS:
        if not cut_lowest(master, res, must, groups, log):
            break
        cuts += 1
        pdf, pages, tex_path = build_pdf(res, "")
    report["pages"] = pages
    if pages != 1:
        report["error"] = f"could not fit on one page (pages={pages})"
        return report

    text = pdf_text(pdf)
    problems = text_layer_problems(profile, text)
    shipped = "tailored"
    edited = plan_lines(master, res) != plan_lines(master, base)
    if edited:
        base_pdf, base_pages, _ = build_pdf(base, "_base")
        base_text = pdf_text(base_pdf)
        mine, theirs = keyword_score(text, must, nice), keyword_score(base_text, must, nice)
        report["coverage"] = {"tailored": list(mine), "base": list(theirs)}
        if mine < theirs and base_pages == 1:
            log.append(f"tailored coverage {mine} below base {theirs}: shipping base variant")
            pdf, res, text, shipped = base_pdf, base, base_text, "base"
            problems = text_layer_problems(profile, text)
    if problems:
        report["error"] = "text-layer check failed: " + "; ".join(problems)
        return report

    company = str(plan.get("company") or "")
    dest = out_dir / resume_dir(raw_key, company, str(plan.get("title") or "")) / pdf_filename(profile, company)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pdf, dest)
    _write_diff(work_dir, job_key, master, base, res)
    report.update(pdf=str(dest), shipped=shipped, pages=1, supplement_used=supplement_used(master, res))
    return report


def supplement_used(master: Master, res: dict) -> dict:
    """Supplement ("sup-") bullets and skills on the final resume, so you can see what is not from the master."""
    bullets = [b for kind in ("experience", "projects") for ids in res[kind].values() for b in ids
               if b.startswith("sup-")]
    return {"bullets": bullets, "skills": [s for s in res["skills"] if s.startswith("sup-")]}


def _write_diff(work_dir: Path, job_key: str, master: Master, base: dict, res: dict) -> None:
    d = work_dir / "diffs"
    d.mkdir(parents=True, exist_ok=True)
    diff = difflib.unified_diff(plan_lines(master, base), plan_lines(master, res), "base", "tailored", lineterm="")
    body = "\n".join(diff) or "(no changes from base variant)"
    (d / f"{job_key}.txt").write_text(body + "\n", encoding="utf-8")


def _load_candidate() -> tuple[dict, dict, dict, dict]:
    from jobbot import candidate

    return (_as_dict(candidate.load_profile()), _as_dict(candidate.load_master()),
            _as_dict(candidate.load_variants()), _as_dict(candidate.load_targets()))


def _fill_from_queue(plan: dict, queue: Path) -> None:
    """Plans written by the tailor skill carry job_key and company; the title (for the folder name) comes from the
    job's row in work/to_tailor.jsonl."""
    if plan.get("title") or not queue.is_file():
        return
    for line in queue.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("job_key") == plan.get("job_key"):
            plan["title"] = row.get("title") or ""
            plan.setdefault("company", row.get("company") or "")
            return


def main(argv: list[str] | None = None) -> int:
    from jobbot.config import utf8_stdio

    utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("plan")
    ap.add_argument("--out-dir", default=str(ROOT / "resumes"))
    ap.add_argument("--work-dir", default=str(ROOT / "work"))
    ap.add_argument("--engine", help="override latex_engine from targets.yaml")
    ap.add_argument("--dry-run", action="store_true", help="build and truth-check only; print the bullet lines")
    args = ap.parse_args(argv)
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    _fill_from_queue(plan, Path(args.work_dir) / "to_tailor.jsonl")
    profile, master, variants, targets = _load_candidate()
    engine = find_engine(args.engine or targets.get("latex_engine") or "tectonic")
    try:
        report = render(copy.deepcopy(plan), profile, master, variants, out_dir=Path(args.out_dir),
                        work_dir=Path(args.work_dir), engine=engine, dry_run=args.dry_run)
    except ValueError as exc:  # bad plan (unknown variant or skill id): one line, non-zero exit
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    if report.get("skipped_pdf"):
        print("NOTE: PDF steps skipped (no LaTeX engine installed); .tex written.", file=sys.stderr)
    return 1 if report.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
