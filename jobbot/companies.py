"""Company allow-list (data/companies.csv) and whole-word company matching."""

from __future__ import annotations

import csv
import re
from functools import lru_cache
from pathlib import Path

from . import config
from .text import word_regex


def normalize_company(name: str) -> str:
    name = re.sub(r"\.com\b", "", (name or "").lower())          # "Amazon.com" → "amazon"
    return re.sub(r"\s+", " ", name.replace(".", "").replace(",", "")).strip()


def load_companies(path: Path = config.COMPANIES_FILE) -> list[dict]:
    """Rows of companies.csv: name, category, priority (bool)."""
    with open(path, encoding="utf-8", newline="") as f:
        rows = [r for r in csv.DictReader(f) if (r.get("name") or "").strip()]
    return [{
        "name": r["name"].strip(),
        "category": (r.get("category") or "").strip(),
        "priority": (r.get("priority") or "").strip().lower() in ("1", "true", "yes"),
    } for r in rows]


class CompanyMatcher:
    """
    Whole-word company matching against the master list, built once.

    A job's company matches if either:
      - a master name appears as whole words inside it
        ("Walmart Global Tech" ⊇ "Walmart"), or
      - it is a leading word-prefix of a master name
        ("Capital One" ⊆ "Capital One Financial").
    """

    def __init__(self, rows: list[dict]):
        self._category: dict[str, str] = {}
        priority = []
        for r in rows:
            n = normalize_company(r["name"])
            if not n:
                continue
            self._category.setdefault(n, r.get("category", ""))
            if r.get("priority"):
                priority.append(n)
        normalized = set(self._category)
        self._contains_re = word_regex(normalized)
        self._priority_re = word_regex(priority) if priority else None
        # Shortest-first so canonical() picks the parent name ("amazon", not "amazon science").
        body = "|".join(re.escape(n) for n in sorted(normalized, key=len))
        self._canonical_re = re.compile(rf"(?<!\w)(?:{body})(?!\w)")
        self._prefixes = set()
        for n in normalized:
            words = n.split()
            for i in range(1, len(words) + 1):
                self._prefixes.add(" ".join(words[:i]))
        self.size = len(normalized)

    def matches(self, company) -> bool:
        if not isinstance(company, str):
            return False
        norm = normalize_company(company)
        return bool(norm) and (norm in self._prefixes or bool(self._contains_re.search(norm)))

    def canonical(self, company: str) -> str:
        """
        The listed name a company matches, so variants dedup together
        ("Amazon Science", "Amazon.com", "Amazon Web Services" → "amazon").
        Unlisted companies → their normalized name.
        """
        norm = normalize_company(company or "")
        m = self._canonical_re.search(norm)
        return m.group(0) if m else norm

    def category(self, company: str) -> str:
        return self._category.get(self.canonical(company), "")

    def is_priority(self, company: str) -> bool:
        return bool(self._priority_re and self._priority_re.search(normalize_company(company or "")))


@lru_cache(maxsize=1)
def get_matcher() -> CompanyMatcher:
    m = CompanyMatcher(load_companies())
    print(f"✅ Company list ready: {m.size} companies.", flush=True)
    return m
