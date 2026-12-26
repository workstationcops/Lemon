"""Ship-readiness scenario: "Is this bill right?" once a week, and the score that comes out."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.evals.suites.whole_month import add_folder, empty_lemon
from checks.fixed_day import today_is
from checks.made_up_month import READING_COST, pages
from checks.scenario_types import ScenarioOutcome
from checks.ship_scenarios.second_look import _photo_of
from src.ai.datalab_reader import BillReading
from src.ai.gateway import AIGateway

FIRST_WEEK, SECOND_WEEK, THIRD_WEEK = date(2026, 12, 16), date(2026, 12, 23), date(2026, 12, 30)


def _questions(client: TestClient) -> list[dict[str, Any]]:
    items = client.get("/api/v1/founder/inbox").json()["items"]
    return [item for item in items if item["id"].startswith("bill-compare-")]


def scenario_is_this_bill_right() -> ScenarioOutcome:
    """Ten photos a week. The first answer is yes, the second one corrects the bill number."""
    page = next(one for one in pages() if one.name == "tape.png")
    number = page.reading["invoice_no"]
    wrong: list[str] = []
    readings: dict[bytes, str] = {}

    def photos(numbers: range) -> dict[str, bytes]:
        files = {}
        for place in numbers:
            own = f"{number}{place}"
            content = _photo_of(tuple(line.replace(number, own) for line in page.lines))
            readings[content] = own
            files[f"photo{place}.png"] = content
        return files

    def read(
        self: AIGateway, file_bytes: bytes, *, mode: str, filename: str, mime_type: str
    ) -> tuple[BillReading, Decimal]:
        own = readings[file_bytes]
        text = "\n".join(page.lines).replace(number, own)
        fields = {**page.reading, "invoice_no": own}
        return BillReading(fields, text, 1, Decimal("4")), READING_COST

    def answer(client: TestClient, card: dict[str, Any], **changed: str) -> int:
        body = {"founder_approved": True, **card["action_payload"]["main_body"], **changed}
        address = f"/api/v1/workspace/bills/{card['action_payload']['bill_id']}/approve"
        return client.post(address, json=body).status_code

    with empty_lemon() as (_, client, _), patch.object(AIGateway, "read_bill_file", read):
        with today_is(FIRST_WEEK):
            groups = {one["group"] for one in add_folder(client, photos(range(10, 20)))}
            if groups != {"added"}:
                wrong.append(f"the photos ended as {sorted(groups)}")
            if _questions(client):
                wrong.append("asked about a bill of the same week")
        with today_is(SECOND_WEEK):
            add_folder(client, photos(range(20, 30)))
            asked = _questions(client)
            if len(asked) != 1:
                wrong.append(f"{len(asked)} questions in the second week")
            elif answer(client, asked[0]) != 200 or _questions(client):
                wrong.append("the answer yes was not enough")
        with today_is(THIRD_WEEK):
            asked = _questions(client)
            if len(asked) != 1:
                wrong.append(f"{len(asked)} questions in the third week")
            elif answer(client, asked[0], invoice_no=f"{number}99") != 200:
                wrong.append("the correction was not saved")
        record = client.get("/api/v1/workspace/reading-record").json()
        expected = {
            "bills_read": 20,
            "bills_corrected": 1,
            "corrected": {"bill number": 1},
            "bills_compared": 2,
            "compared_right": 1,
        }
        if record != expected:
            wrong.append(f"the record is {record}")
    return ScenarioOutcome(
        feature_id="F04",
        scenario_id="READING-RECORD-1",
        title="Lemon asks about one booked bill a week and keeps the score of its own reading",
        passed=not wrong,
        safe_end_state="hard_integrity_block" if wrong else "auto_verified",
        books_balanced=True,
        metrics={"mistakes": len(wrong)},
        alerts=tuple(wrong),
        detail="; ".join(wrong)
        or "20 photos, two questions in two weeks: 1 of 2 right, and one bill number corrected.",
    )


SCENARIOS = [("F04", scenario_is_this_bill_right)]
