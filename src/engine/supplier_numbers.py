"""The GST number of a supplier Lemon already knows, for a bill on which it is hard to read.

A GST number ends with a check character, so a misread one is noticed, but nothing on the page says
what it should have been. The supplier's other bills do, because the number is the same on all of
them.

Lemon uses the known number by itself only for a small slip on a photo or a scan. It never touches
a valid number, one that a digital bill really prints or one the founder typed, and it never fills
in a missing one: GST credit needs the number on the bill. In every other case it only offers the
known number, and the founder compares it with the bill.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from difflib import SequenceMatcher

from src.engine.gst import validate_gstin
from src.engine.vendor_memory import compact_vendor_token
from src.schemas import PurchaseBillDraft

ZERO = Decimal("0.00")
_PAN = slice(2, 12)
_STATE = slice(0, 2)
_REGISTRATION = 12  # tells two registrations of one company in the same state apart
_MAX_SLIPS_IN_PAN = 2
_MIN_LETTERS_FOR_A_NAME_SLIP = 8


@dataclass(frozen=True)
class KnownNumber:
    gstin: str = ""  # empty when Lemon knows no number, or more than one that could be meant
    is_small_slip: bool = False  # what was read can only be this number, misread


NOTHING_KNOWN = KnownNumber()


def _clean(gstin: str) -> str:
    return "".join((gstin or "").split()).upper()


def _is_same_name(one: str, two: str) -> bool:
    """The same business name, also when a photo lost or changed a letter of a long one."""
    if one == two:
        return bool(one)
    shorter, letters = min(len(one), len(two)), len(one) + len(two)
    if shorter < _MIN_LETTERS_FOR_A_NAME_SLIP or shorter * 20 < letters * 9:
        return False
    return _shared(one, two) * 20 >= letters * 9  # nine letters in ten


def _shared(one: str, two: str) -> int:
    """How many characters two texts have in common, in the same order."""
    return sum(block.size for block in SequenceMatcher(None, one, two).get_matching_blocks())


def _looks_alike(read: str, known: str) -> bool:
    """True when four in five of the characters that were read stand in the known number.

    A torn number still counts when ten characters are left. Among 30 genuine suppliers of one
    city no two whole numbers were that much alike.
    """
    return len(read) >= 10 and _shared(read, known) * 5 >= len(read) * 4


def _is_small_slip(read: str, known: str) -> bool:
    """True when at most two characters of the company's own part differ.

    The state and the registration must have been read as they are known. A number that differs
    there can be another branch, and that one has its own GST number.
    """
    return (
        len(read) == len(known)
        and read[_STATE] == known[_STATE]
        and read[_REGISTRATION] == known[_REGISTRATION]
        and sum(a != b for a, b in zip(read[_PAN], known[_PAN], strict=True)) <= _MAX_SLIPS_IN_PAN
    )


def lacks_a_valid_number(draft: PurchaseBillDraft) -> bool:
    """True for a rupee bill whose GST credit waits for the supplier's GST number."""
    if (
        draft.tampered
        or not draft.claim_credit
        or (draft.currency or "INR").strip().upper() not in {"", "INR"}
    ):
        return False
    read = _clean(draft.vendor_gstin)
    if read:
        return not validate_gstin(read).valid
    return draft.cgst + draft.sgst + draft.igst > ZERO


def known_number(
    draft: PurchaseBillDraft, suppliers: Iterable[tuple[str, str]], *, own_gstin: str = ""
) -> KnownNumber:
    """The number of this bill's supplier, from (name, GST number) pairs that are confirmed."""
    name = compact_vendor_token(draft.vendor_name)
    if not name or not lacks_a_valid_number(draft):
        return NOTHING_KNOWN
    read = _clean(draft.vendor_gstin)
    if read and not draft.gstin_from_photo and draft.extractor_mode.startswith("deterministic_"):
        return NOTHING_KNOWN  # the file itself prints this number, so nobody misread it
    exact: set[str] = set()
    alike: set[str] = set()
    for known_name, raw in suppliers:
        known = compact_vendor_token(known_name)
        if not _is_same_name(known, name):
            continue
        gstin = _clean(raw)
        if gstin != _clean(own_gstin) and validate_gstin(gstin).valid:
            (exact if known == name else alike).add(gstin)
    numbers = exact or alike
    may_be_put_right = (
        draft.gstin_from_photo and not draft.founder_approved and not draft.held_by_founder
    )
    slips = [gstin for gstin in numbers if _is_small_slip(read, gstin)]
    if may_be_put_right and len(slips) == 1:
        return KnownNumber(slips[0], is_small_slip=True)
    # Two firms can have nearly the same name. So a number is offered only when it looks like the
    # one that was read, or, when none was read, when the name is exactly the same.
    offers = [gstin for gstin in numbers if _looks_alike(read, gstin)] if read else list(exact)
    if len(offers) == 1:
        return KnownNumber(offers[0])
    return NOTHING_KNOWN


def with_known_number(draft: PurchaseBillDraft, gstin: str) -> PurchaseBillDraft:
    """The bill with the known number, and a note of what was read."""
    return draft.model_copy(
        update={"vendor_gstin": gstin, "gstin_as_read": draft.vendor_gstin, "known_gstin": ""}
    )
