"""Read one company's saved payouts and bills, to look for them in a bank statement.

Pure stdlib sqlite3 (zero AI imports). All months are read: money for one month's sales
or bills often moves in the next.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date

from src.db.base import DatabaseCore, SavedDataUnreadableError, read_saved
from src.engine.bank_expected import expected_bank_flows
from src.schemas import (
    BankMatchStatus,
    BankReconResult,
    ExpectedBankFlow,
    MarketplacePayout,
    PurchaseBillDraft,
    PurchaseBillResult,
    RazorpaySettlement,
    ShiprocketShipment,
    StoredPurchaseBill,
)

# A bill can be a year old, so this covers monthly checks with room for repeats.
EARLIER_CHECKS_READ = 60


def _saved_payouts(conn: sqlite3.Connection, company_id: str) -> list[MarketplacePayout]:
    """The newest saved run of each marketplace month holds all of that month's payouts."""
    latest: dict[tuple[str, str], str] = {}
    rows = conn.execute(
        "SELECT channel, return_period, summary_json FROM marketplace_sales_runs "
        "WHERE company_id = ? ORDER BY rowid ASC",
        (company_id,),
    ).fetchall()
    for row in rows:
        month = (str(row["channel"]), str(row["return_period"]))
        latest.pop(month, None)  # re-insert, so the newest save is also read last
        latest[month] = str(row["summary_json"])
    payouts: dict[tuple[str, str], MarketplacePayout] = {}
    for raw in latest.values():
        try:
            summary = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SavedDataUnreadableError("marketplace month") from exc
        for item in (summary.get("payouts") or []) if isinstance(summary, dict) else []:
            payout = read_saved(MarketplacePayout, item, "marketplace payout")
            payouts[(payout.channel, payout.reference)] = payout
    return list(payouts.values())


def _saved_bills(conn: sqlite3.Connection, company_id: str) -> list[StoredPurchaseBill]:
    rows = conn.execute(
        "SELECT bill_id, draft_json, result_json FROM purchase_bills "
        "WHERE company_id = ? ORDER BY sort_order ASC",
        (company_id,),
    ).fetchall()
    return [
        StoredPurchaseBill(
            bill_id=str(row["bill_id"]),
            draft=read_saved(PurchaseBillDraft, str(row["draft_json"]), "bill"),
            result=read_saved(PurchaseBillResult, str(row["result_json"]), "bill"),
        )
        for row in rows
        if str(row["result_json"] or "").strip() not in ("", "{}")
    ]


def _paid_before(conn: sqlite3.Connection, company_id: str, first_day: date) -> set[str]:
    """Flows already found on a bank line dated before this statement.

    Without this, this month's rent would match last month's bill (same supplier, same
    amount) and hide that this month's bill is missing. Re-uploading a statement is not
    affected, because its own lines are not earlier than its first day.
    """
    rows = conn.execute(
        "SELECT summary_json FROM bank_recon_runs WHERE company_id = ? "
        "ORDER BY rowid DESC LIMIT ?",
        (company_id, EARLIER_CHECKS_READ),
    ).fetchall()
    paid: set[str] = set()
    for row in rows:
        result = read_saved(BankReconResult, str(row["summary_json"]), "bank check")
        paid.update(
            line.matched_flow_id
            for line in result.lines
            if line.matched_flow_id
            and line.status != BankMatchStatus.UTR_AMOUNT_MISMATCH
            and line.txn_date < first_day
        )
    return paid


def load_bank_flows(
    db: DatabaseCore, first_day: date, last_day: date, company_id: str | None = None
) -> tuple[ExpectedBankFlow, ...]:
    """Expected bank lines of one company (the active one unless named)."""
    with db._connect() as conn:
        cid = db._resolve_company_id(conn, company_id)
        settlements = [
            read_saved(RazorpaySettlement, str(row["settlement_json"]), "Razorpay payment")
            for row in conn.execute(
                "SELECT settlement_json FROM sales_settlements WHERE company_id = ?", (cid,)
            ).fetchall()
        ]
        shipments = [
            read_saved(ShiprocketShipment, str(row["shipment_json"]), "parcel")
            for row in conn.execute(
                "SELECT shipment_json FROM sales_shipments WHERE company_id = ?", (cid,)
            ).fetchall()
        ]
        payouts = _saved_payouts(conn, cid)
        bills = _saved_bills(conn, cid)
        paid = _paid_before(conn, cid, first_day)
    flows = expected_bank_flows(
        first_day=first_day,
        last_day=last_day,
        settlements=settlements,
        shipments=shipments,
        marketplace_payouts=payouts,
        bills=bills,
    )
    return tuple(flow for flow in flows if flow.flow_id not in paid)
