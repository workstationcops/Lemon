"""Whole months through the real addresses: one messy folder, and 18 emails two months running.

The right answers are worked out by hand in checks/made_up_month.py. Every number here is a count
or a sum of rupees that must match them exactly.
"""

from __future__ import annotations

import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from checks.made_up_month import (
    ANSWERS,
    BRAND,
    BRAND_GSTIN,
    MARKETPLACE_NET,
    SAFE_CREDIT,
    TwoInboxes,
    messy_folder,
    pages,
    recorded_answers,
)
from src.ai.gateway import AIGateway
from src.ai.gmail_connector import ComposioGmailClient
from src.api.deps import set_gmail_client, set_workspace_store
from src.api.main import app
from src.db.store import WorkspaceStore
from src.schema import BrandProfileUpdateRequest

RED_WORDS = ("could not read", "damaged", "error", "Error", "invalid", "Invalid")


@contextmanager
def empty_lemon(
    live: AIGateway | None = None,
) -> Iterator[tuple[WorkspaceStore, TestClient, AIGateway]]:
    """A brand that has just been set up. Every paid service is off, unless ``live`` is given."""
    with tempfile.TemporaryDirectory() as folder:
        store = WorkspaceStore(Path(folder) / "month.db")
        store.update_brand_profile(
            BrandProfileUpdateRequest(brand_name=BRAND, brand_gstin=BRAND_GSTIN, brand_state="MH")
        )
        gateway = live or AIGateway(
            offline_mode=True,
            ledger_path=Path(folder) / "cost.jsonl",
            env_path=Path(folder) / ".env.none",
        )
        set_workspace_store(store)
        try:
            with (
                patch("src.api.routers.bills.AIGateway", return_value=gateway),
                patch("src.ai.bill_extractor.AIGateway", return_value=gateway),
            ):
                yield store, TestClient(app), gateway
        finally:
            set_gmail_client(None)
            set_workspace_store(None)


def add_folder(client: TestClient, files: dict[str, bytes]) -> list[dict[str, Any]]:
    """Drop files into Lemon the way the window does, and wait until it is done."""
    batch = client.post("/api/v1/intake/batches").json()["batch_id"]
    names = list(files)
    for start in range(0, len(names), 10):
        sent = client.post(
            f"/api/v1/intake/batches/{batch}/files",
            files=[("files", (name, files[name])) for name in names[start : start + 10]],
        )
        if sent.status_code != 200:
            raise RuntimeError(sent.text)
    client.post(f"/api/v1/intake/batches/{batch}/run")
    while True:
        state = client.get(f"/api/v1/intake/batches/{batch}").json()
        if state["status"] == "done":
            return list(state["files"])
        time.sleep(0.02)


def _money(store: WorkspaceStore, client: TestClient, period: str) -> dict[str, Any]:
    ws = store.get_workspace_state()
    tds = client.get("/api/v1/tds/overview", params={"return_period": period}).json()
    return {
        "booked": len(ws.verified_bills),
        "stopped": ws.hard_blocked_bills_count,
        "questions": sum(
            1 for bill in ws.pending_bills if bill.result.safe_end_state.value == "needs_review"
        ),
        "goods_credit": ws.verified_goods_itc,
        "services_credit": ws.verified_services_itc,
        "tds": Decimal(tds["total_tds_payable_inr"]),
        "balanced": ws.books_balanced,
    }


def _marketplace_net(store: WorkspaceStore) -> dict[str, Decimal]:
    net: dict[str, Decimal] = {}
    for run in store.list_marketplace_sales_runs():
        for line in run.outward_lines:
            minus = "credit_note" in line.supply_kind or "return" in line.supply_kind
            value = -abs(line.taxable_value) if minus else line.taxable_value
            net[run.channel] = net.get(run.channel, Decimal("0.00")) + value
    return net


def run_messy_folder() -> tuple[dict[str, Any], list[str]]:
    """One folder with everything in it. Returns the figures and what is wrong with them."""
    wrong: list[str] = []
    folder = messy_folder()
    with today_is(date(2026, 12, 20)), empty_lemon() as (store, client, _):
        with recorded_answers(pages()) as paid:
            start = time.perf_counter()
            files = add_folder(client, {name: data for name, (data, _) in folder.items()})
            took = time.perf_counter() - start
            again = add_folder(client, {name: data for name, (data, _) in folder.items()})
        found = _money(store, client, "122026")
        credit = store.get_workspace_state().latest_gstr2b_recon
        net = _marketplace_net(store)
    for one in files:
        wanted = folder[one["filename"]][1]
        if wanted != "any" and one["group"] != wanted:
            wrong.append(f"{one['filename']} is under {one['group']}, not {wanted}")
    red = [one for one in files if any(word in one["summary"] for word in RED_WORDS)]
    wrong += [f"{one['filename']} looks like an error: {one['summary']}" for one in red]
    # The same folder a second time adds nothing and pays for nothing.
    wrong += [
        f"{one['filename']} was added twice"
        for one in again
        if one["group"] == "added" and one["filename"].endswith((".pdf", ".png"))
    ]
    if len(paid) != len(set(paid)):
        wrong.append("a photo was paid for twice")
    if net != MARKETPLACE_NET:
        wrong.append(f"marketplace sales are {net}, not {MARKETPLACE_NET}")
    if credit is None or credit.safe_claimable_itc_table_4a5 != SAFE_CREDIT:
        wrong.append(f"safe credit is {credit and credit.safe_claimable_itc_table_4a5}")
    wrong += _compare(found)
    figures = found | {
        "files": len(files),
        "groups": dict(Counter(one["group"] for one in files)),
        "red_errors": len(red),
        "seconds": round(took, 1),
        "paid_readings": len(paid),
    }
    return figures, wrong


def _compare(found: dict[str, Any], months: int = 1) -> list[str]:
    wrong = [
        f"{name} is {found[name]}, not {ANSWERS[name] * months}"
        for name in ("booked", "stopped", "goods_credit", "services_credit")
        if found[name] != ANSWERS[name] * months
    ]
    if found["tds"] != ANSWERS["tds"]:
        wrong.append(f"TDS is {found['tds']}, not {ANSWERS['tds']}")
    if not found["balanced"]:
        wrong.append("the books do not balance")
    return wrong


def run_email_month() -> tuple[dict[str, Any], list[str]]:
    """18 emails in two inboxes, then the next month from the same suppliers."""
    wrong: list[str] = []
    figures: dict[str, Any] = {}
    with empty_lemon() as (store, client, _):
        for number, (year, month) in enumerate(((2026, 12), (2027, 1)), start=1):
            found = pages(year, month)
            inboxes = TwoInboxes(found, on=date(year, month, 20))
            set_gmail_client(
                ComposioGmailClient(api_key="made-up", transport=httpx.MockTransport(inboxes))
            )
            with today_is(date(year, month, 20)), recorded_answers(found):
                reply = client.post(
                    "/api/v1/gmail/sync", json={"days_back": 30, "demo_mode": False}
                )
                body = reply.json()
                result = body.get("result", body)
                money = _money(store, client, f"{month:02d}{year}")
            if inboxes.count != 18:
                wrong.append(f"month {number} has {inboxes.count} emails, not 18")
            if result.get("imported_count") != ANSWERS["booked"] + ANSWERS["stopped"]:
                wrong.append(f"month {number}: {result.get('plain_english_summary')}")
            wrong += [f"month {number}: {one}" for one in _compare(money, number)]
            figures[f"month_{number}"] = money
        asked, asked_again = (figures[key]["questions"] for key in ("month_1", "month_2"))
        if asked > 2:
            wrong.append(f"{asked} questions, more than 2")
        if asked_again > asked:
            wrong.append(f"{asked_again - asked} questions came back the next month")
    return figures, wrong


RUNS = {"messy_folder": run_messy_folder, "email_month": run_email_month}


def main() -> int:
    failed = False
    for name, run in RUNS.items():
        figures, wrong = run()
        print(name, figures)
        for one in wrong:
            print("  WRONG:", one)
        failed = failed or bool(wrong)
    return 1 if failed else 0


if __name__ == "__main__":
    from checks.sandbox import sandbox

    with sandbox():
        raise SystemExit(main())
