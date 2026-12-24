"""Which waiting bills ask the founder the very same question, so one answer can settle them all.

Only questions with a ready answer count. A bill where something has to be typed, a dollar rate,
a bill Lemon could not read well and anything that was stopped or taken out stay on their own.
"""

from __future__ import annotations

import json
from collections.abc import Mapping

from src.schema import FounderInboxItem

# In this order: a restaurant bill that is also new to Lemon asks about food, not about its kind.
_QUESTIONS = (
    ("SEC_17_5_BLOCKED_CREDIT", "food_or_personal"),
    ("REVERSE_CHARGE_CHECK", "reverse_charge"),
    ("OTHER_STATE_CGST_SGST_INELIGIBLE", "other_state"),
    ("ITC_TIME_BARRED", "too_late"),
    ("BUYER_GSTIN_MISSING", "my_number_missing"),
    ("UNREGISTERED_VENDOR_NO_ITC", "supplier_without_gst"),
    ("TAX_CLASSIFICATION_NEEDS_REVIEW", "what_is_it"),
)
_ANSWERABLE = frozenset(code for code, _ in _QUESTIONS)
_CARDS = frozenset({"approve_bill", "acknowledge_blocked"})


def _codes(payload: Mapping[str, object]) -> set[str]:
    problems = payload.get("problems")
    if not isinstance(problems, list):
        return set()
    return {str(one.get("code", "")) for one in problems if isinstance(one, Mapping)}


def question_key(card: FounderInboxItem) -> str:
    """The same text for every bill with this question; empty when it has to be answered alone."""
    payload = card.action_payload
    codes = _codes(payload)
    if card.action_kind not in _CARDS or not codes or not codes <= _ANSWERABLE:
        return ""
    question = next(name for code, name in _QUESTIONS if code in codes)
    kind = str(payload.get("read_category", "")) if question == "what_is_it" else ""
    return json.dumps([question, kind, payload.get("choices")], sort_keys=True)


def answer_named(card: FounderInboxItem, label: str) -> dict[str, object] | None:
    """What the button with this label sends for this bill."""
    choices = card.action_payload.get("choices")
    if not isinstance(choices, list):
        return None
    for choice in choices:
        if isinstance(choice, Mapping) and choice.get("label") == label:
            body = choice.get("body")
            return dict(body) if isinstance(body, Mapping) else None
    return None
