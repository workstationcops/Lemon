"""Ship-readiness scenario: a wrong date on a photo is noticed before the bill is in the books."""

from __future__ import annotations

import io
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

from checks.evals.suites.whole_month import add_folder, empty_lemon
from checks.fixed_day import today_is
from checks.made_up_month import READING_COST, pages
from checks.scenario_types import ScenarioOutcome
from src.ai.datalab_reader import BillReading
from src.ai.gateway import AIGateway


def _photo_of(lines: tuple[str, ...]) -> bytes:
    page = Image.new("RGB", (1240, 120 + 70 * len(lines)), "white")
    pen = ImageDraw.Draw(page)
    for number, line in enumerate(lines):
        pen.text((70, 60 + 70 * number), line, fill="black", font=ImageFont.load_default(size=34))
    raw = io.BytesIO()
    page.save(raw, "PNG")
    return raw.getvalue()


def scenario_wrong_date_on_a_photo() -> ScenarioOutcome:
    """The paid reader misreads the day and says so nowhere. The free reader sees the real page."""
    bill = next(page for page in pages() if page.name == "tape.png")
    right = date.fromisoformat(bill.reading["invoice_date"])
    misread = right.replace(day=right.day - 3)
    wrong: list[str] = []

    def run(fields: Mapping[str, str]) -> tuple[str, str]:
        def read(
            self: AIGateway, file_bytes: bytes, *, mode: str, filename: str, mime_type: str
        ) -> tuple[BillReading, Decimal]:
            text = "\n".join(bill.lines).replace(right.isoformat(), fields["invoice_date"])
            return BillReading(dict(fields), text, 1, Decimal("4")), READING_COST

        with (
            today_is(date(2026, 12, 20)),
            empty_lemon() as (store, client, _),
            patch.object(AIGateway, "read_bill_file", read),
        ):
            (one,) = add_folder(client, {bill.name: _photo_of(bill.lines)})
            if one["group"] == "added":
                return "added", ""
            cards = client.get("/api/v1/founder/inbox").json()["items"]
            title = next(
                c["title"] for c in cards if c["action_payload"].get("bill_id") == one["bill_id"]
            )
            client.post(
                f"/api/v1/workspace/bills/{one['bill_id']}/approve",
                json={"founder_approved": True, "invoice_date": right.isoformat()},
            )
            booked = store.get_workspace_state().verified_bills
            if [kept.draft.invoice_date for kept in booked] != [right]:
                wrong.append("the corrected date is not in the books")
            return one["group"], title

    if run(bill.reading)[0] != "added":
        wrong.append("a photo that was read right was not booked by itself")
    group, title = run({**bill.reading, "invoice_date": misread.isoformat()})
    if group == "added":
        wrong.append("a photo with a wrong date was booked without a question")
    elif not title.startswith("Check the date"):
        wrong.append(f"the question was {title!r}")
    return ScenarioOutcome(
        feature_id="F04",
        scenario_id="SECOND-LOOK-1",
        title="A date misread on a photo is asked about, and a right one is booked without a question",
        passed=not wrong,
        safe_end_state="hard_integrity_block" if wrong else "auto_verified",
        books_balanced=True,
        metrics={"mistakes": len(wrong)},
        alerts=tuple(wrong),
        detail="; ".join(wrong) or "Asked only about the misread date, then booked on the right one.",
    )


SCENARIOS = [("F04", scenario_wrong_date_on_a_photo)]
