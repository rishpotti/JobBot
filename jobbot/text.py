"""Small text helpers shared across modules."""

from __future__ import annotations

import html
import re


def word_regex(terms, suffix_boundary: bool = True) -> re.Pattern:
    """
    Compiles terms into one case-insensitive whole-word alternation.
    Lookarounds (not \\b) so terms starting/ending in punctuation still match.
    """
    body = "|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{body})" + (r"(?!\w)" if suffix_boundary else ""), re.IGNORECASE)


_BLOCK_TAGS_RE = re.compile(r"(?i)<\s*(?:br|/p|/div|/li|/h\d|/tr)\s*/?>")


def html_to_text(raw: str) -> str:
    """Reduces (possibly entity-escaped) HTML to plain text, one line per block."""
    text = html.unescape(raw or "")
    text = _BLOCK_TAGS_RE.sub("\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v\xa0]+", " ", text)
    return re.sub(r"\s*\n\s*", "\n", text).strip()
