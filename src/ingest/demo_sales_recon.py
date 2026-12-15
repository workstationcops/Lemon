"""Founder-friendly plain-English CLI demo for F02 Sales, COD/RTO & Razorpay Reconciliation.

Usage:
    uv run python -m src.ingest.demo_sales_recon
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from src.engine.reconcile_sales import reconcile_d2c_sales
from src.ingest.razorpay_csv import parse_razorpay_settlement_csv
from src.ingest.shiprocket_csv import parse_shiprocket_csv
from src.ingest.shopify_csv import parse_shopify_orders

ROOT = Path(__file__).resolve().parents[2]
SAMPLE_DIR = ROOT / "datasets" / "sample_d2c_month"


def run_sample_demo(seller_state: str = "MH") -> None:
    shopify_csv = (SAMPLE_DIR / "shopify_orders.csv").read_text(encoding="utf-8")
    shiprocket_csv = (SAMPLE_DIR / "shiprocket_shipments.csv").read_text(encoding="utf-8")
    razorpay_csv = (SAMPLE_DIR / "razorpay_settlements.csv").read_text(encoding="utf-8")

    orders = parse_shopify_orders(shopify_csv, default_date=date(2026, 12, 14))
    shipments = parse_shiprocket_csv(shiprocket_csv, default_date=date(2026, 12, 14))
    settlements = parse_razorpay_settlement_csv(razorpay_csv, default_date=date(2026, 12, 14))

    summary = reconcile_d2c_sales(
        orders=orders,
        shipments=shipments,
        settlements=settlements,
        seller_state=seller_state,
        recon_date=date(2026, 12, 14),
    )

    total_dr = sum((p.dr for p in summary.trial_balance), Decimal("0.00"))
    total_cr = sum((p.cr for p in summary.trial_balance), Decimal("0.00"))

    print("=" * 68)
    print("LEMON D2C SALES & PAYOUT CHECK (SAMPLE MONTH REPORT)")
    print("=" * 68)
    print(f"Overall Status          : {summary.safe_end_state.value.upper()}")
    print(f"Total Shopify Orders    : {summary.total_orders} "
          f"(Prepaid: {summary.prepaid_orders}, COD: {summary.cod_orders})")
    print(f"Delivered / Dispatched  : {summary.delivered_or_dispatched_orders}")
    print(f"RTO Returns             : {summary.rto_orders}")
    print("-" * 68)
    print(f"Gross Sales Invoiced    : Rs {summary.gross_sales_total}")
    print(f"RTO Credit Notes Issued : Rs {summary.rto_credit_notes_total} "
          f"({len(summary.credit_notes)} credit note(s))")
    print(f"Net GST Sales Payable   : Rs {summary.net_gst_sales_total}")
    print("-" * 68)
    print(f"Razorpay Net In Bank    : Rs {summary.prepaid_settled_net_total} "
          f"(Fees: Rs {summary.gateway_fees_total}, Claimable GST ITC: Rs {summary.gateway_gst_itc_total})")
    print(f"Shiprocket COD In Bank  : Rs {summary.cod_remitted_total} / Rs {summary.cod_expected_total}")
    print(f"Shiprocket COD Pending  : Rs {summary.cod_pending_total}")
    print(f"Courier Freight + RTO   : Rs {summary.freight_and_rto_charges_total}")
    print(f"Weight Disputes Flagged : Rs {summary.weight_discrepancy_total}")
    print(f"Tiny Rounding Absorbed  : Rs {summary.rounding_drift_total}")
    print(f"Books Balanced Check    : Total Dr Rs {total_dr} == Total Cr Rs {total_cr} "
          f"({summary.vouchers_posted} entries posted)")

    if summary.credit_notes:
        print("\nAUTO-GENERATED GST CREDIT NOTES (RTO RETURNS):")
        for cn in summary.credit_notes:
            print(
                f"  - {cn.credit_note_no} | Order {cn.original_order_id} | "
                f"Taxable Rs {cn.taxable_value} + GST Rs {cn.cgst + cn.sgst + cn.igst} "
                f"= Rs {cn.total_value} ({cn.reason})"
            )

    if summary.exceptions:
        print("\nITEMS NEEDING YOUR ATTENTION:")
        for idx, ex in enumerate(summary.exceptions, start=1):
            print(f"  {idx}. [{ex.code}] Rs {ex.amount_diff} -> {ex.narration}")
    else:
        print("\nALL CLEAR! Every order, payout, and return matched cleanly.")
    print("=" * 68)


if __name__ == "__main__":
    run_sample_demo()
