"""Ship-readiness scenario: the e-invoice QR code settles a misread photo and exposes an altered bill."""

from __future__ import annotations

import base64
import io
import json
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import zxingcpp
from PIL import Image

from checks.evals.suites.whole_month import add_folder, empty_lemon
from checks.fixed_day import today_is
from checks.made_up_month import READING_COST, pages
from checks.scenario_types import ScenarioOutcome
from checks.ship_scenarios.second_look import _photo_of
from src.ai.datalab_reader import BillReading
from src.ai.gateway import AIGateway


def signed_code(bill: Mapping[str, object]) -> str:
    """The text of a code, in the shape of the samples on the government's site. Not a real signature."""

    def part(value: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    signature = base64.urlsafe_b64encode(b"s" * 256).decode().rstrip("=")
    body = {"data": json.dumps(dict(bill)), "iss": "NIC"}
    return ".".join([part({"alg": "RS256", "typ": "JWT"}), part(body), signature])


def drawn_code(text: str, side: int) -> Image.Image:
    code = zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.QRCode)
    return Image.fromarray(code.to_image(scale=4)).resize((side, side)).convert("RGB")


def with_codes(photo: bytes, *codes: str) -> bytes:
    """The same photo with the codes below the words."""
    page = Image.open(io.BytesIO(photo)).convert("RGB")
    whole = Image.new("RGB", (max(page.width, 560 * len(codes)), page.height + 560), "white")
    whole.paste(page, (0, 0))
    for place, text in enumerate(codes):
        whole.paste(drawn_code(text, 520), (20 + 560 * place, page.height + 20))
    raw = io.BytesIO()
    whole.save(raw, "PNG")
    return raw.getvalue()


def scenario_code_on_a_bill() -> ScenarioOutcome:
    bill = next(page for page in pages() if page.name == "tape.png")
    right = date.fromisoformat(bill.reading["invoice_date"])
    misread = right.replace(day=right.day - 3).isoformat()
    code = {
        "SellerGstin": bill.reading["vendor_gstin"],
        "DocNo": bill.reading["invoice_no"],
        "DocTyp": "INV",
        "DocDt": f"{right:%d/%m/%Y}",
        "TotInvVal": 7670,
    }
    wrong: list[str] = []

    def run(photo: bytes, **changed: str) -> tuple[str, str]:
        """Which group the photo lands in, and the reason or the question."""

        def read(
            self: AIGateway, file_bytes: bytes, *, mode: str, filename: str, mime_type: str
        ) -> tuple[BillReading, Decimal]:
            fields = {**bill.reading, **changed}
            return BillReading(fields, "\n".join(bill.lines), 1, Decimal("4")), READING_COST

        with (
            today_is(date(2026, 12, 20)),
            empty_lemon() as (store, client, _),
            patch.object(AIGateway, "read_bill_file", read),
        ):
            (one,) = add_folder(client, {bill.name: photo})
            if one["group"] == "added":
                (booked,) = store.get_workspace_state().verified_bills
                if booked.draft.invoice_date != right:
                    wrong.append("a wrong date is in the books")
                return "added", booked.result.auto_booked_reason
            cards = client.get("/api/v1/founder/inbox").json()["items"]
            return one["group"], next(
                c["plain_reason"] for c in cards if c["action_payload"].get("bill_id") == one["bill_id"]
            )

    page = _photo_of(bill.lines)
    group, reason = run(with_codes(page, signed_code(code)), invoice_date=misread)
    if group != "added" or "Lemon took the date from it" not in reason:
        wrong.append(f"a misread date was not put right from the code: {group}, {reason!r}")
    group, reason = run(with_codes(page, signed_code({**code, "TotInvVal": 5310})))
    if group == "added" or "QR code on it says ₹5,310" not in reason:
        wrong.append(f"a total that differs from the code was not asked about: {group}, {reason!r}")
    group, reason = run(with_codes(page, "upi://pay?pa=shop@bank&am=1"), invoice_date=misread)
    if group == "added" or "QR code" in reason:
        wrong.append(f"a code for paying was taken for the bill's own: {group}, {reason!r}")
    return ScenarioOutcome(
        feature_id="F04",
        scenario_id="INVOICE-QR-1",
        title="The e-invoice QR code puts a misread date right, and a total that differs from it is asked about",
        passed=not wrong,
        safe_end_state="hard_integrity_block" if wrong else "auto_verified",
        books_balanced=True,
        metrics={"mistakes": len(wrong)},
        alerts=tuple(wrong),
        detail="; ".join(wrong) or "Used the code where the page agrees, asked where it does not, ignored a payment code.",
    )


SCENARIOS = [("F04", scenario_code_on_a_bill)]
