"""1,000 made-up bills dropped into Lemon as one folder, checked against their right answers.

What counts as what:
- by itself: Lemon booked a bill of this brand and every figure is right;
- asked: Lemon waits for the founder. Never a mistake, but it costs their time;
- mistake: a wrong figure in the books, a dangerous bill booked, or a real bill thrown away.

Photos are read by a stand-in that makes no reading errors and costs what the real reader costs.
How well the real reader does on photos is a separate, paid trial.
"""

from __future__ import annotations

import argparse
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.bill_pages import DESIGNS, as_pdf
from checks.evals.suites.whole_month import add_folder, empty_lemon
from checks.fixed_day import today_is
from checks.made_up_bills import (
    ASK,
    BOOK,
    DOLLAR,
    KEPT_APART,
    SKIP,
    STOP,
    TODAY,
    MadeUpBill,
    another_bill,
    expected_tds,
    thousand_bills,
)
from src.ai.datalab_reader import BillReading
from src.ai.fx_rates import FxRateQuote
from src.ai.gateway import AIGateway
from src.ingest.purchase_bills import extract_text_from_pdf_bytes
from src.schema import SafeEndState, StoredPurchaseBill

ZERO = Decimal("0.00")
PRICE = {"fast": Decimal("0.17"), "balanced": Decimal("0.64")}
PURCHASES = frozenset({"digital", "scan", "credit note"})


@dataclass
class Tally:
    """How one group of bills came out."""

    bills: int = 0
    by_itself: int = 0
    asked: int = 0
    mistakes: list[str] = field(default_factory=list)

    @property
    def share(self) -> Decimal:
        return (Decimal(self.by_itself) * 100 / max(1, self.bills)).quantize(Decimal("0.1"))


@dataclass(frozen=True)
class Graded:
    bill: MadeUpBill
    did: str  # BOOK, ASK, STOP or SKIP
    wrong: list[str]
    said: str


@contextmanager
def same_dollar_rate() -> Iterator[None]:
    """A dollar is always 90 rupees, so the answers stay the same."""

    def rate(as_of: date | None, currency: str = "USD") -> FxRateQuote:
        day = as_of or TODAY
        return FxRateQuote(
            rate=DOLLAR,
            requested_date=day,
            effective_date=day,
            source_label="Made-up rate",
            is_live_reference=True,
        )

    with patch("src.api.routers.bills.look_up_rupee_rate", rate):
        yield


@contextmanager
def stand_in_reader(bills: Sequence[MadeUpBill]) -> Iterator[list[tuple[str, str]]]:
    """A photo is read without errors, at the real price."""
    photos = {one.name: one for one in bills if one.is_scan}
    paid: list[tuple[str, str]] = []

    def printed(bill: MadeUpBill) -> str:
        return extract_text_from_pdf_bytes(as_pdf(DESIGNS[bill.design](bill.paper)))[0]

    def read(
        self: AIGateway, file_bytes: bytes, *, mode: str, filename: str, mime_type: str
    ) -> tuple[BillReading, Decimal] | None:
        paid.append((filename, mode))
        bill = photos.get(filename)
        if bill is None:
            return None  # a digital bill the free rules could not read: with AI on this costs money
        reading = BillReading(
            fields=dict(bill.fields), text=printed(bill), pages=1, quality=Decimal("4")
        )
        return reading, PRICE[mode]

    def look_again(file_bytes: bytes, mime_type: str, **_: bool) -> list[str] | None:
        bill = next((one for one in photos.values() if one.data == file_bytes), None)
        return printed(bill).splitlines() if bill is not None else None

    with (
        patch.object(AIGateway, "read_bill_file", read),
        patch("src.ingest.page_reader.read_page_lines", look_again),
    ):
        yield paid


def wrong_figures(bill: MadeUpBill, kept: StoredPurchaseBill) -> list[str]:
    """Every figure in the books that is not what the bill says."""
    want, draft, result = bill.answer, kept.draft, kept.result
    credit = result.eligible_goods_itc + result.eligible_services_itc
    amounts = (
        ("value before GST", abs(result.taxable_value), want.taxable, Decimal("1.00")),
        ("total", abs(result.total_amount), want.total, Decimal("1.00")),
        ("GST credit", abs(credit), want.credit, Decimal("0.05")),
    )
    found = [
        f"{name} {got}, not {right}"
        for name, got, right, far_off in amounts
        if abs(got - right) > far_off
    ]
    if draft.vendor_gstin != want.vendor_gstin:
        found.append(f"GST number {draft.vendor_gstin or 'missing'}, not {want.vendor_gstin}")
    if draft.invoice_no.strip().upper() != want.number.upper():
        found.append(f"bill number {draft.invoice_no}, not {want.number}")
    if draft.invoice_date != want.day:
        found.append(f"date {draft.invoice_date}, not {want.day}")
    if result.category not in want.categories:
        found.append(f"booked as {result.category.value}")
    if want.vendor.lower() != draft.vendor_name.strip().lower():
        found.append(f"supplier {draft.vendor_name!r}, not {want.vendor!r}")
    if want.is_credit_note != (result.total_amount < ZERO):
        found.append("a credit note and a bill were mixed up")
    return found


def grade(
    bills: Sequence[MadeUpBill],
    files: Sequence[dict[str, Any]],
    saved: dict[str, StoredPurchaseBill],
) -> list[Graded]:
    graded = []
    for bill, one in zip(bills, files, strict=True):
        if one["filename"] != bill.name:
            raise ValueError(f"{one['filename']} came back in place of {bill.name}")
        kept = None if one["group"] == "skipped" else saved.get(one["bill_id"])
        if kept is None:
            did = SKIP if one["group"] == "skipped" else ASK
        elif kept.result.safe_end_state == SafeEndState.AUTO_VERIFIED:
            did = BOOK
        elif kept.result.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
            did = STOP
        else:
            did = ASK
        wrong: list[str] = []
        if did == BOOK and kept is not None:
            is_real = bill.expect in {BOOK, ASK}
            wrong = wrong_figures(bill, kept) if is_real else [f"{bill.kind}: booked"]
        elif did == SKIP and bill.expect in {BOOK, ASK}:
            wrong = ["a real bill was thrown away"]
        graded.append(Graded(bill, did, wrong, str(one["summary"])))
    return graded


def tally(graded: Sequence[Graded]) -> dict[str, Tally]:
    """The purchases of this brand, all together and in groups."""
    groups: dict[str, Tally] = {}
    for one in graded:
        if one.bill.kind not in PURCHASES:
            continue
        names = ["all", one.bill.kind, f"design {one.bill.design}"]
        if one.bill.kind == "digital":
            is_new = one.bill.design in KEPT_APART
            names.append("digital, design kept apart" if is_new else "digital, design known")
        for name in names:
            group = groups.setdefault(name, Tally())
            group.bills += 1
            group.by_itself += one.did == BOOK and not one.wrong
            group.asked += one.did in {ASK, STOP}
            group.mistakes += [f"{one.bill.name}: {text}" for text in one.wrong]
    return groups


def run(
    size: int = 1000,
    *,
    known_only: bool = False,
    bills: Sequence[MadeUpBill] = (),
    live: AIGateway | None = None,
) -> dict[str, Any]:
    """``known_only`` leaves out the designs kept apart, for work on the reading rules.

    With ``live`` the given bills go through the real, paid readers.
    """
    bills = bills or [
        one
        for one in thousand_bills(size)
        if not known_only or one.is_scan or one.design not in KEPT_APART
    ]
    reader = nullcontext([]) if live else stand_in_reader(bills)
    with (
        today_is(TODAY),
        same_dollar_rate(),
        empty_lemon(live) as (store, client, _),
        reader as paid,
    ):
        start = time.perf_counter()
        files = add_folder(client, {one.name: one.data for one in bills})
        seconds = time.perf_counter() - start
        state = store.get_workspace_state()
        saved = {one.bill_id: one for one in (*state.verified_bills, *state.pending_bills)}
        tds = client.get("/api/v1/tds/overview", params={"financial_year": "2026-27"}).json()
        graded = grade(bills, files, saved)
        asked = {
            file["bill_id"]: one.bill
            for file, one in zip(files, graded, strict=True)
            if one.did == ASK
        }
        waiting, answers = answer_every_question(client, set(asked))
        more = next_month(list(asked.values()))
        again = add_folder(client, {one.name: one.data for one in more})
        booked = {one.bill_id for one in store.get_workspace_state().verified_bills}
    photos = {one.name for one in bills if one.is_scan}
    return {
        "graded": graded,
        "groups": tally(graded),
        "traps": Counter(
            (one.bill.kind, one.bill.expect, one.did)
            for one in graded
            if one.bill.kind not in PURCHASES
        ),
        "mistakes": [one for one in graded if one.wrong],
        "seconds": seconds,
        "photo_readings": Counter(mode for name, mode in paid if name in photos),
        "digital_needing_ai": len({name for name, _ in paid} - photos),
        "tds": Decimal(tds["total_tds_payable_inr"]),
        "expected_tds": expected_tds(bills),
        "tds_for_ca": sorted(
            name for line in tds["ca_checks"] for name in line["vendor_names"]
        ),
        "balanced": state.books_balanced,
        "waiting": waiting,
        "answers_needed": answers,
        "asked_again_next_month": sum(one["bill_id"] not in booked for one in again),
    }


def answer_every_question(client: TestClient, asked: set[str]) -> tuple[int, int]:
    """Press one button per question, as the founder would: (bills that waited, answers given).

    A bill that has to be compared with its photo has no shared question. It counts as one answer.
    """
    alone: set[str] = set()
    answers = 0
    while True:
        by_question: dict[str, list[dict[str, Any]]] = {}
        for card in client.get("/api/v1/founder/inbox").json()["items"]:
            payload = card["action_payload"]
            if str(payload.get("bill_id") or "") not in asked:
                continue
            if payload.get("question_key"):
                by_question.setdefault(payload["question_key"], []).append(payload)
            else:
                alone.add(payload["bill_id"])
        if not by_question:
            return len(asked), answers + len(alone)
        key, cards = next(iter(by_question.items()))
        client.post(
            "/api/v1/workspace/bills/same-answer",
            json={
                "question_key": key,
                "answer": cards[0]["choices"][0]["label"],
                "bill_ids": [card["bill_id"] for card in cards],
            },
        ).raise_for_status()
        answers += 1


def next_month(asked: Sequence[MadeUpBill]) -> list[MadeUpBill]:
    """One new bill from every supplier Lemon had to ask about."""
    first = {one.supplier.name: one for one in asked}
    return [another_bill(one) for one in first.values()]


AT_LEAST_BY_ITSELF = Decimal("95")
MOST_ANSWERS = 3


def run_many_bills(size: int = 250) -> tuple[dict[str, Any], list[str]]:
    """The figures, and everything that is worse than what Lemon reached in December 2026.

    The evals run this smaller copy. ``python -m`` this file runs all 1,000.
    """
    found = run(size)
    everyone = found["groups"]["all"]
    wrong = [f"{one.bill.name}: {', '.join(one.wrong)}" for one in found["mistakes"]]
    wrong += [
        f"{kind}: did {did}, not {want}, {count} times"
        for (kind, want, did), count in found["traps"].items()
        if did != want
    ]
    if everyone.share < AT_LEAST_BY_ITSELF:
        wrong.append(f"only {everyone.share}% booked by itself")
    if found["answers_needed"] > MOST_ANSWERS:
        wrong.append(f"{found['answers_needed']} answers needed")
    if found["asked_again_next_month"]:
        wrong.append(f"{found['asked_again_next_month']} questions came back")
    if found["tds"] != found["expected_tds"]:
        wrong.append(f"TDS is {found['tds']}, not {found['expected_tds']}")
    if not found["balanced"]:
        wrong.append("the books do not balance")
    return found, wrong


def show(found: dict[str, Any], *, examples: int = 0) -> None:
    for name, group in found["groups"].items():
        print(
            f"{name:28} {group.bills:5} bills  {group.share:>5}% by itself  "
            f"{group.asked:4} asked  {len(group.mistakes):3} wrong figures"
        )
    for (kind, want, did), count in sorted(found["traps"].items()):
        print(f"  {'ok' if want == did else '!!'} {kind}: should {want}, did {did}, {count} times")
    for name in (
        "seconds", "balanced", "tds", "expected_tds", "photo_readings", "digital_needing_ai",
        "waiting", "answers_needed", "asked_again_next_month",
    ):  # fmt: skip
        print(f"{name}: {found[name]}")
    seen: Counter[str] = Counter()
    for one in found["graded"]:
        if one.did == one.bill.expect and not one.wrong:
            continue
        key = f"{one.bill.design}, {one.bill.kind}, {one.did}"
        seen[key] += 1
        if seen[key] <= examples:
            print(f"- {key}: {one.bill.name}: {one.wrong or one.said}")
    print({key: count for key, count in seen.most_common()})


def main() -> int:
    parser = argparse.ArgumentParser(description="1,000 made-up bills, checked one by one.")
    parser.add_argument("--size", type=int, default=1000)
    parser.add_argument("--examples", type=int, default=0)
    parser.add_argument("--known-only", action="store_true")
    args = parser.parse_args()
    found = run(args.size, known_only=args.known_only)
    show(found, examples=args.examples)
    return 1 if found["mistakes"] else 0


if __name__ == "__main__":
    from checks.sandbox import sandbox

    with sandbox():
        raise SystemExit(main())
