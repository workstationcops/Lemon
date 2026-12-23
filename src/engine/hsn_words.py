"""Match the words a founder types to catalogue entries, and spot when the rate is unclear.

Several headings split by product (notebooks are nil, diaries 18%), so a word that could mean
more than one rate produces a question instead of a guess.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal
from functools import lru_cache

from src.schema import HSNEntry, HSNRateCheck

_HUNDRED = Decimal("100")
_MAX_OPTIONS = 4


def _normalize(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


@lru_cache(maxsize=2048)
def _pattern(phrase: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(_normalize(phrase))}(?:s|es)?(?![a-z0-9])")


def _spans(text: str, phrases: Sequence[str]) -> list[tuple[int, int]]:
    return [m.span() for phrase in phrases for m in _pattern(phrase).finditer(text)]


def keyword_hit(query: str, entry: HSNEntry) -> bool:
    text = _normalize(query)
    return bool(text) and (
        bool(_spans(text, entry.keywords)) or any(text == _normalize(k) for k in entry.keywords)
    )


def triggered_rate_check(description: str, entry: HSNEntry) -> HSNRateCheck | None:
    """Return the first rate check whose words appear in the product description."""
    text = _normalize(description)
    for check in entry.rate_checks:
        if _spans(text, check.words) and not _spans(text, check.unless_words):
            return check
    return None


def rate_label(entry: HSNEntry) -> str:
    """Plain-English current rate for one entry."""

    def pct(rate: Decimal) -> str:
        return f"{format((rate * _HUNDRED).normalize(), 'f')}%"

    if entry.rate_rule.startswith("value_threshold"):
        return (
            f"{pct(entry.low_rate)} up to ₹{int(entry.threshold_pretax):,} a piece, "
            f"{pct(entry.high_rate)} above"
        )
    return pct(entry.flat_rate)


def ask_which_product(entries: Sequence[HSNEntry]) -> str:
    """Return a question when the entries do not all share one rate, else an empty string."""
    by_label: dict[str, str] = {}
    for entry in entries:
        by_label.setdefault(rate_label(entry), entry.description)
    if len(by_label) < 2:
        return ""
    options = "; ".join(f"{desc}: {label}" for label, desc in list(by_label.items())[:_MAX_OPTIONS])
    return f"The GST rate depends on exactly what you sell. {options}. Which one is yours?"


def match_hsn_products(query: str, entries: Sequence[HSNEntry]) -> tuple[list[HSNEntry], str]:
    """Return (entries whose words appear in the query, question to ask or "").

    A longer phrase beats a shorter one inside it ("account book" is not a "book").
    """
    text = _normalize(query)
    hits = [(entry, span) for entry in entries for span in _spans(text, entry.keywords)]
    kept = [
        (entry, span)
        for entry, span in hits
        if not any(
            other[0] <= span[0] and span[1] <= other[1] and other != span for _e, other in hits
        )
    ]
    matches = list({entry.code: entry for entry, _span in kept}.values())
    if not matches:
        # Words that only appear in a rate warning, such as "body wash".
        for entry in entries:
            check = triggered_rate_check(text, entry)
            if check is not None:
                return [entry], check.question
        return [], ""
    for entry in matches:
        check = triggered_rate_check(text, entry)
        if check is not None and not any(
            other.rate_rule == "flat" and other.flat_rate == check.rate for other in matches
        ):
            return matches, check.question
    return matches, ask_which_product(matches)
