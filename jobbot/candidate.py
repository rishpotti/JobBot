"""Loaders and validators for the candidate files (profile, master resume, variants, targets).

The directory comes from env JOBBOT_CANDIDATE_DIR (default <repo>/candidate, git-ignored).
Tests point it at candidate.example/. Every loader raises CandidateError with a clear message.
"""

from __future__ import annotations

import copy
import os
import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
ENV_VAR = "JOBBOT_CANDIDATE_DIR"
# Variant names are the user's own (keys of candidate/variants.yaml; the first is the default). These four are only
# the fallback when variants.yaml cannot be read (the shipped example uses them).
VARIANT_KEYS = ("ml", "as", "swe", "ds")
_VARIANT_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
# Default display labels of the skills lines, in resume order. resume_master.yaml may set its own list under
# `skill_categories:` (any non-empty strings); a skill's `category` must be one of the configured labels (or empty).
SKILL_CATEGORIES = ("Languages", "GenAI & Agents", "Machine Learning", "Data & Systems", "Cloud & Tools")

TARGET_DEFAULTS: dict[str, Any] = {
    "rate_max_per_day": 60,
    "tailor_top_n": 25,
    "apply_max_per_day": 25,
    "per_company_per_30d": 2,
    "max_age_days": 21,
    "coverage_nice_threshold": 0.7,
    "reword_min_priority": 0.75,
    "outreach_min_priority": 0.7,
    "reword_enabled": False,
    "pay_floor_usd": 110000,
    "pay_stretch_usd": 200000,
    "pay_floor_by_currency": {},
    "regions": ["us"],
    "manual_top_n": 5,
    "manual_companies": [],
    "consulting_penalty": 0.15,
    "auto_submit_ats": [],
    "blocklist": [],
    "company_tiers": {},
    "min_fit_ready": 6,
    "min_fit_tailor": 8,
    "prescore_min": 0.15,
    "prescore_terms": [],
    "fresh_max_per_run": 10,
    "hot_min_fit": 7,
    "hot_max_age_hours": 48,
    "top_fit_min": 9,
    "weights": {"fit": 0.50, "tier": 0.25, "pay": 0.15, "recency": 0.10},
    "hunter": {"min_confidence": 80, "max_lookups_per_day": 25},
    "action_cap": {"default": 40, "workday": 70},
    "audit_rate": 0.1,
    "timezone": "",   # "" = the search.yaml local_tz
    "visa_filter": "auto",   # auto = on when the profile needs sponsorship in the job's region; on; off
    "sponsor_boost": 0.1,    # added to priority for postings that sponsor or employers with H-1B filings
}
_NUMERIC = (
    "rate_max_per_day", "tailor_top_n", "apply_max_per_day", "per_company_per_30d", "max_age_days",
    "coverage_nice_threshold", "reword_min_priority", "outreach_min_priority", "pay_floor_usd",
    "pay_stretch_usd", "manual_top_n", "audit_rate", "consulting_penalty", "min_fit_ready", "min_fit_tailor",
    "prescore_min", "fresh_max_per_run", "hot_min_fit", "hot_max_age_hours", "top_fit_min", "sponsor_boost",
)
_LISTS = ("regions", "auto_submit_ats", "blocklist", "manual_companies", "prescore_terms")
_OPTIONAL_TERM_LISTS = ("consulting_name_terms", "consulting_desc_terms", "prescore_ignore_terms")
_DICTS = ("pay_floor_by_currency", "company_tiers", "weights", "hunter", "action_cap")


class CandidateError(Exception):
    """A candidate file is missing or invalid."""


def candidate_dir() -> Path:
    raw = os.environ.get(ENV_VAR, "").strip()
    return Path(raw).expanduser() if raw else ROOT / "candidate"


def _path(name: str) -> Path:
    return candidate_dir() / name


def load_text(name: str) -> str:
    """Contents of a Markdown file (e.g. 'resume_guide.md') in the candidate dir."""
    path = _path(name)
    if not path.is_file():
        raise CandidateError(f"{path} not found")
    return path.read_text(encoding="utf-8")


def _load_yaml(name: str, optional: bool = False) -> dict:
    path = _path(name)
    if not path.is_file():
        if optional:
            return {}
        raise CandidateError(f"{path} not found (set {ENV_VAR} or create candidate/)")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise CandidateError(f"{name}: invalid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise CandidateError(f"{name}: top level must be a mapping")
    return data


def _require(data: dict, keys: tuple[str, ...], where: str) -> None:
    missing = [k for k in keys if data.get(k) in (None, "")]
    if missing:
        raise CandidateError(f"{where}: missing {', '.join(missing)}")


def _check_str_fields(data: dict, keys: tuple[str, ...], where: str) -> None:
    for key in keys:
        if data.get(key) is not None and not isinstance(data[key], str):
            raise CandidateError(f"{where}: {key} must be a string")


# ── profile ──────────────────────────────────────────────────────────────────
def _check_profile_extras(data: dict) -> None:
    for key in ("notice_period", "how_heard"):
        _check_str_fields(data, (key,), "profile.yaml")
    for key in ("over_18", "background_check"):
        if data.get(key) is not None and not isinstance(data[key], bool):
            raise CandidateError(f"profile.yaml: {key} must be true or false")
    addr = data.get("address")
    if addr is not None:
        if not isinstance(addr, dict):
            raise CandidateError("profile.yaml: address must be a mapping")
        _check_str_fields(addr, ("street", "city", "state", "zip", "country"), "profile.yaml address")
    hdr = data.get("resume_header")
    if hdr is not None:
        if not isinstance(hdr, dict):
            raise CandidateError("profile.yaml: resume_header must be a mapping")
        _check_str_fields(hdr, ("phone", "email", "extra"), "profile.yaml resume_header")
        links = hdr.setdefault("links", [])
        if links is None:
            links = hdr["links"] = []
        if not isinstance(links, list):
            raise CandidateError("profile.yaml: resume_header.links must be a list")
        for i, link in enumerate(links):
            if not isinstance(link, dict):
                raise CandidateError(f"profile.yaml resume_header.links[{i}]: must be a mapping")
            _require(link, ("label", "url"), f"profile.yaml resume_header.links[{i}]")


def load_profile() -> dict:
    data = _load_yaml("profile.yaml")
    _require(data, ("name", "email", "location", "education", "work_authorization"), "profile.yaml")
    if not isinstance(data["education"], list) or not data["education"]:
        raise CandidateError("profile.yaml: education must be a non-empty list")
    for i, edu in enumerate(data["education"]):
        _require(edu, ("school", "degree"), f"profile.yaml education[{i}]")
        _check_str_fields(edu, ("location", "dates", "gpa_display", "degree_line"), f"profile.yaml education[{i}]")
    wa = data["work_authorization"]
    if not isinstance(wa, dict):
        raise CandidateError("profile.yaml: work_authorization must be a mapping")
    if not wa:
        raise CandidateError("profile.yaml: work_authorization needs at least one region (e.g. us)")
    for region, entry in wa.items():
        if not isinstance(region, str) or not isinstance(entry, dict):
            raise CandidateError(f"profile.yaml: work_authorization.{region} must be a mapping "
                                 "(authorized, needs_sponsorship_now, needs_sponsorship_later, ...)")
    _check_profile_extras(data)
    data.setdefault("links", {})
    eeo = data.setdefault("eeo", {})
    for key in ("gender", "race", "veteran", "disability"):
        eeo.setdefault(key, "decline")
    sal = data.setdefault("salary_answer", {"text": ""})
    if not isinstance(sal, dict) or "text" not in sal:
        raise CandidateError("profile.yaml: salary_answer needs a text field")
    return data


def needs_sponsorship(profile: dict, region: str | None = None) -> bool:
    """True when the candidate needs (now or later) visa sponsorship to work in `region` (any region when None).
    A region missing from work_authorization counts as needing sponsorship only when it is asked about by name."""
    wa = profile.get("work_authorization") or {}
    entries = [wa.get(region)] if region else list(wa.values())
    if region and not isinstance(wa.get(region), dict):
        return True
    return any(bool(e.get(k)) for e in entries if isinstance(e, dict)
               for k in ("needs_sponsorship", "needs_sponsorship_now", "needs_sponsorship_later"))


# ── master resume ────────────────────────────────────────────────────────────
def _check_bullets(owner: dict, where: str, prefix: str, index: dict, source: str) -> None:
    bullets = owner.get("bullets") or []
    if not isinstance(bullets, list):
        raise CandidateError(f"{where}: bullets must be a list")
    for b in bullets:
        _require(b, ("id", "text"), f"{where} bullet")
        bid = b["id"]
        _register(index, bid, {"kind": "bullet", "parent": owner["id"], "source": source, **b}, prefix)
        b.setdefault("tags", [])
        b.setdefault("metrics", [])
        for m in b["metrics"]:
            if m not in b["text"]:
                raise CandidateError(f"{bid}: metric {m!r} is not an exact substring of the bullet text")


def _register(index: dict, item_id: str, entry: dict, prefix: str) -> None:
    if item_id in index:
        raise CandidateError(f"duplicate id {item_id!r}")
    if prefix and not str(item_id).startswith(prefix):
        raise CandidateError(f"id {item_id!r} must start with {prefix!r}")
    index[item_id] = entry


def _check_extras(data: dict, name: str) -> list[dict]:
    extras = data.get("extras") or []
    if not isinstance(extras, list):
        raise CandidateError(f"{name}: extras must be a list")
    for ex in extras:
        if not isinstance(ex, dict):
            raise CandidateError(f"{name}: each extras entry must be a mapping")
        _require(ex, ("label", "text"), f"{name} extras")
    return extras


def skill_categories_of(data: dict, name: str = "resume_master.yaml") -> tuple[str, ...]:
    """The skill-line labels in resume order: `skill_categories:` of the master file, else SKILL_CATEGORIES."""
    raw = data.get("skill_categories")
    if raw is None:
        return SKILL_CATEGORIES
    if not isinstance(raw, list) or not raw:
        raise CandidateError(f"{name}: skill_categories must be a non-empty list of names")
    bad = [c for c in raw if not isinstance(c, str) or not c.strip()]
    if bad:
        raise CandidateError(f"{name}: skill_categories must contain only non-empty text, found {bad[0]!r}")
    cats = tuple(c.strip() for c in raw)
    if len(set(cats)) != len(cats):
        raise CandidateError(f"{name}: skill_categories has a duplicate name")
    return cats


def _validate_resume_file(data: dict, name: str, prefix: str, index: dict,
                          categories: tuple[str, ...] = SKILL_CATEGORIES) -> dict:
    source = "supplement" if prefix else "master"
    out = {"roles": [], "projects": [], "skills": [], "education": data.get("education", []),
           "extras": _check_extras(data, name)}
    for section, fields in (("roles", ("id", "company", "title")), ("projects", ("id", "name"))):
        items = data.get(section) or []
        if not isinstance(items, list):
            raise CandidateError(f"{name}: {section} must be a list")
        for item in items:
            _require(item, fields, f"{name} {section}")
            _check_str_fields(item, ("dates", "location", "stack") if section == "projects" else ("dates", "location"),
                              f"{name} {item['id']}")
            _register(index, item["id"], {"kind": section[:-1], "source": source, **item}, prefix)
            _check_bullets(item, f"{name} {item['id']}", prefix, index, source)
            out[section].append(item)
    skills = data.get("skills") or []
    if not isinstance(skills, list):
        raise CandidateError(f"{name}: skills must be a list")
    for sk in skills:
        _require(sk, ("id", "name"), f"{name} skills")
        sk.setdefault("aliases", [])
        sk["category"] = sk.get("category") or ""
        if sk["category"] and sk["category"] not in categories:
            raise CandidateError(
                f"{name} skill {sk['id']}: category {sk['category']!r} must be one of {', '.join(categories)} "
                "(the skill_categories list in resume_master.yaml)"
            )
        _register(index, sk["id"], {"kind": "skill", "source": source, **sk}, prefix)
        out["skills"].append(sk)
    return out


def load_master() -> dict:
    """Master + supplement merged: {roles, projects, skills, education, extras, index}.

    index maps every id (role, project, bullet, skill) to its record; bullet records carry
    kind="bullet", parent, source ("master"|"supplement"). Supplement ids must start with "sup-".
    """
    index: dict[str, dict] = {}
    master_data = _load_yaml("resume_master.yaml")
    categories = skill_categories_of(master_data)
    master = _validate_resume_file(master_data, "resume_master.yaml", "", index, categories)
    if not (master["roles"] or master["projects"]):
        raise CandidateError("resume_master.yaml: needs at least one role or project")
    sup_data = _load_yaml("supplement.yaml", optional=True)
    sup = _validate_resume_file(sup_data, "supplement.yaml", "sup-", index, categories)
    merged = {
        "roles": master["roles"] + sup["roles"],
        "projects": master["projects"] + sup["projects"],
        "skills": master["skills"] + sup["skills"],
        "education": master["education"],
        "extras": master["extras"],
        "skill_categories": list(categories),
        "experience_heading": str(master_data.get("experience_heading") or "").strip(),
        "index": index,
    }
    return copy.deepcopy(merged)


def variant_keys() -> tuple[str, ...]:
    """The user's variant names in file order (first = default). The legacy VARIANT_KEYS apply only when
    variants.yaml does not exist (GitHub Actions, scraper); an unreadable or malformed file raises CandidateError
    so rating and tailoring never run against the wrong variant set."""
    if not _path("variants.yaml").is_file():
        return VARIANT_KEYS
    variants = _load_yaml("variants.yaml").get("variants")
    if not isinstance(variants, dict) or not variants:
        raise CandidateError("variants.yaml: needs a 'variants' mapping")
    bad = [k for k in variants if not isinstance(k, str)]
    if bad:
        raise CandidateError(
            f"variants.yaml: variant name {bad[0]!r} is not text (YAML reads no/yes/on/off/true/false as booleans; "
            "quote the name or pick another)")
    return tuple(k.strip().lower() for k in variants)


def default_variant() -> str:
    return variant_keys()[0]


def load_variants() -> dict:
    """{name: {title, summary, sections: {experience, projects, skills}}} (any lowercase names; the first is the
    default); ids checked against master."""
    data = _load_yaml("variants.yaml")
    variants = data.get("variants")
    if not isinstance(variants, dict) or not variants:
        raise CandidateError("variants.yaml: needs a 'variants' mapping")
    index = load_master()["index"]
    for key in variants:
        if not isinstance(key, str) or not _VARIANT_KEY_RE.match(key):
            raise CandidateError(
                f"variants.yaml: variant name {key!r} must be lowercase letters, digits or _ and start with a letter")
    for key, v in variants.items():
        _require(v, ("title",), f"variants.yaml {key}")
        v.setdefault("summary", "")
        sections = v.setdefault("sections", {})
        for sec, kind in (("experience", "bullet"), ("projects", "bullet"), ("skills", "skill")):
            ids = sections.setdefault(sec, [])
            if not isinstance(ids, list):
                raise CandidateError(f"variants.yaml {key}.{sec}: must be a list of ids")
            for item_id in ids:
                entry = index.get(item_id)
                if entry is None:
                    raise CandidateError(f"variants.yaml {key}.{sec}: unknown id {item_id!r}")
                if entry["kind"] != kind:
                    raise CandidateError(
                        f"variants.yaml {key}.{sec}: {item_id!r} is a {entry['kind']}, expected {kind}"
                    )
            if len(set(ids)) != len(ids):
                raise CandidateError(f"variants.yaml {key}.{sec}: duplicate ids")
    return variants


def configured_regions() -> tuple[str, ...]:
    """Region names targets.yaml `regions` may use: the search.yaml target_regions, plus "countries" if any are set."""
    from jobbot import config

    return (*config.TARGET_REGIONS, *(("countries",) if config.COUNTRIES else ()))


def load_targets() -> dict:
    """targets.yaml over TARGET_DEFAULTS (nested dicts merged one level), validated."""
    data = _load_yaml("targets.yaml", optional=True)
    out = copy.deepcopy(TARGET_DEFAULTS)
    for key, value in data.items():
        if isinstance(out.get(key), dict) and isinstance(value, dict):
            out[key].update(value)
        else:
            out[key] = value
    for key in _NUMERIC:
        if isinstance(out[key], bool) or not isinstance(out[key], (int, float)):
            raise CandidateError(f"targets.yaml: {key} must be a number")
        if out[key] < 0:
            raise CandidateError(f"targets.yaml: {key} must not be negative")
    for key in _LISTS:
        if out[key] is None:
            out[key] = []
        if not isinstance(out[key], list):
            raise CandidateError(f"targets.yaml: {key} must be a list")
    for key in _DICTS:
        if out[key] is None:
            out[key] = {}
        if not isinstance(out[key], dict):
            raise CandidateError(f"targets.yaml: {key} must be a mapping")
    if not isinstance(out["reword_enabled"], bool):
        raise CandidateError("targets.yaml: reword_enabled must be true or false")
    for key in _OPTIONAL_TERM_LISTS:  # optional: absent means the built-in default, [] switches the feature part off
        value = out.get(key)
        if value is not None and (not isinstance(value, list) or any(not isinstance(v, str) for v in value)):
            raise CandidateError(f"targets.yaml: {key} must be a list of text")
    configured = configured_regions()
    if "regions" not in data:
        out["regions"] = list(configured)
    out["regions"] = [str(r).strip().lower() for r in out["regions"]]
    bad = [r for r in out["regions"] if r not in configured]
    if bad:
        raise CandidateError(
            f"targets.yaml: regions {bad} are not enabled in config/search.yaml (enabled: {', '.join(configured)}). "
            "Change target_regions / countries there, or remove them here")
    if out["pay_stretch_usd"] < out["pay_floor_usd"]:
        raise CandidateError("targets.yaml: pay_stretch_usd must be >= pay_floor_usd")
    if out["timezone"] is None:
        out["timezone"] = ""
    if out["timezone"]:
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(str(out["timezone"]))
        except Exception as exc:  # noqa: BLE001 - unknown name, or no tz database installed
            raise CandidateError(
                f"targets.yaml: timezone {out['timezone']!r} is not a valid IANA zone ({exc})") from exc
    mode = out["visa_filter"]
    mode = {True: "on", False: "off"}.get(mode, str(mode).strip().lower())  # YAML reads bare on/off as booleans
    if mode not in ("auto", "on", "off"):
        raise CandidateError("targets.yaml: visa_filter must be auto, on or off")
    out["visa_filter"] = mode
    if not 0 <= out["sponsor_boost"] <= 0.3:
        raise CandidateError("targets.yaml: sponsor_boost must be between 0 and 0.3")
    if not 0 <= out["min_fit_ready"] <= 10:
        raise CandidateError("targets.yaml: min_fit_ready must be between 0 and 10")
    if not 0 <= out["min_fit_tailor"] <= 10:
        raise CandidateError("targets.yaml: min_fit_tailor must be between 0 and 10")
    if not 0 <= out["prescore_min"] <= 1:
        raise CandidateError("targets.yaml: prescore_min must be between 0 and 1")
    if abs(sum(out["weights"].values()) - 1.0) > 0.01:
        raise CandidateError("targets.yaml: weights must sum to 1.0")
    return out
