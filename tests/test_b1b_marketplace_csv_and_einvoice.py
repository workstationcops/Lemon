"""Sprint B1b tests: Amazon/Flipkart CSV parsers, multichannel E2E, and NIC E-Invoice v1.1."""

from __future__ import annotations

import copy
import csv
import json
import unittest
from decimal import Decimal
from io import StringIO

from fastapi.testclient import TestClient

from src.api.main import app
from src.engine.multichannel import (
    generate_einvoice_irn_preflight,
    load_sample_multichannel_bundle,
    reconcile_multichannel_and_tcs,
    validate_nic_einvoice_v1_1_payload,
)
from src.ingest.marketplace_csv import (
    build_amazon_multichannel_lines,
    build_flipkart_multichannel_lines,
    parse_amazon_mtr_csv,
    parse_amazon_settlement_csv,
    parse_flipkart_sales_csv,
    parse_flipkart_settlement_csv,
)
from src.schema import (
    EInvoicePreFlightRequest,
    EInvoiceSupplyCategory,
    MultiChannelReconRequest,
    SafeEndState,
)

ZERO = Decimal("0.00")


def _csv_text(rows: list[list[str]], delimiter: str = ",") -> str:
    buf = StringIO()
    writer = csv.writer(buf, delimiter=delimiter, lineterminator="\n")
    writer.writerows(rows)
    return buf.getvalue()


def _records_to_csv(
    header: list[str], records: list[dict[str, str]], delimiter: str = ","
) -> str:
    rows = [header]
    for rec in records:
        rows.append([rec.get(col, "") for col in header])
    return _csv_text(rows, delimiter=delimiter)


_AMZ_MTR_HEADER = [
    "Seller GSTIN",
    "Invoice Number",
    "Invoice Date",
    "Transaction Type",
    "Order ID",
    "Order Date",
    "Shipment ID",
    "SKU",
    "HSN/SAC",
    "Quantity",
    "Warehouse ID",
    "Ship From State",
    "Ship To State",
    "Customer Bill To GSTID",
    "Invoice Amount",
    "Tax Exclusive Gross",
    "Total Tax Amount",
    "CGST Tax",
    "SGST Tax",
    "UTGST Tax",
    "IGST Tax",
    "Compensatory Cess Tax",
    "Credit Note No",
    "TCS CGST Amount",
    "TCS SGST Amount",
    "TCS IGST Amount",
]

_AMZ_SETTLEMENT_V2_HEADER = [
    "Settlement ID",
    "Settlement Start Date",
    "Settlement End Date",
    "Deposit Date",
    "Total Amount",
    "Currency",
    "Transaction Type",
    "Order ID",
    "SKU",
    "Posted Date",
    "Amount Type",
    "Amount Description",
    "Amount",
]

_FK_SALES_HEADER = [
    "Seller GSTIN",
    "Order ID",
    "Order Item ID",
    "Buyer Invoice ID (Invoice Number)",
    "Buyer Invoice Date",
    "Order Date",
    "Event Type",
    "Event Sub Type",
    "SKU",
    "FSN",
    "HSN Code (HSN/SAC)",
    "Item Quantity",
    "Order Shipped From State",
    "Customer's Delivery State",
    "Customer's GSTIN",
    "Final Invoice Amount (Buyer Invoice Amount)",
    "Taxable Value (Final Invoice Amount -Taxes)",
    "IGST Amount (Rs.)",
    "CGST Amount (Rs.)",
    "SGST Amount (Rs.)",
    "Luxury Cess Amount (Rs.)",
    "TCS IGST Amount (Rs.)",
    "TCS CGST Amount (Rs.)",
    "TCS SGST Amount (Rs.)",
    "TDS 194O Amount (Rs.)",
    "Commission",
    "Fixed Fee",
    "Collection Fee",
    "Shipping Fee",
    "Reverse Shipping Fee",
    "Taxes on Marketplace Fee (GST)",
    "Bank Settlement Value (Settlement)",
]

_FK_SETTLEMENT_HEADER = [
    "NEFT ID",
    "Payment Date",
    "Order ID",
    "Order Item ID",
    "Order Item Value",
    "Marketplace Fee",
    "Taxes on Marketplace Fee",
    "TDS 194O",
    "TCS",
    "Bank Settlement Value",
]


def _mixed_amazon_mtr_csv() -> str:
    records = [
        {
            "Seller GSTIN": "27AABCL1234C1Z4",
            "Invoice Number": "INV-001",
            "Invoice Date": "2026-03-31T19:30:00Z",
            "Transaction Type": "Shipment",
            "Order ID": "AMZ-B2C-1",
            "Order Date": "2026-03-31T19:00:00Z",
            "Shipment ID": "SHP-1",
            "SKU": "SKU-A",
            "HSN/SAC": "610910",
            "Quantity": "1",
            "Warehouse ID": "WH-MH",
            "Ship From State": "MAHARASHTRA",
            "Ship To State": "KARNATAKA",
            "Customer Bill To GSTID": "",
            "Invoice Amount": "₹1,31,250.00",
            "Tax Exclusive Gross": "₹1,25,000.00",
            "Total Tax Amount": "6,250.00",
            "CGST Tax": "0",
            "SGST Tax": "0",
            "UTGST Tax": "0",
            "IGST Tax": "6,250.00",
            "Compensatory Cess Tax": "0",
            "Credit Note No": "",
            "TCS CGST Amount": "0",
            "TCS SGST Amount": "0",
            "TCS IGST Amount": "625.00",
        },
        {
            "Seller GSTIN": "27AABCL1234C1Z4",
            "Invoice Number": "INV-002",
            "Invoice Date": "01/04/2026",
            "Transaction Type": "Shipment",
            "Order ID": "AMZ-B2B-1",
            "Order Date": "01/04/2026",
            "Shipment ID": "SHP-2",
            "SKU": "SKU-B",
            "HSN/SAC": "610910",
            "Quantity": "2",
            "Warehouse ID": "WH-MH",
            "Ship From State": "MH",
            "Ship To State": "MH",
            "Customer Bill To GSTID": "27AABCZ5544K1ZW",
            "Invoice Amount": "52500.00",
            "Tax Exclusive Gross": "50000.00",
            "Total Tax Amount": "2500.00",
            "CGST Tax": "1250.00",
            "SGST Tax": "1000.00",
            "UTGST Tax": "250.00",
            "IGST Tax": "0",
            "Compensatory Cess Tax": "0",
            "Credit Note No": "",
        },
        {
            "Seller GSTIN": "27AABCL1234C1Z4",
            "Invoice Number": "CN-001",
            "Invoice Date": "02/04/2026",
            "Transaction Type": "Refund",
            "Order ID": "AMZ-B2C-1",
            "Order Date": "01/04/2026",
            "SKU": "SKU-A",
            "HSN/SAC": "610910",
            "Quantity": "1",
            "Ship From State": "MH",
            "Ship To State": "KA",
            "Invoice Amount": "-10500.00",
            "Tax Exclusive Gross": "-10000.00",
            "Total Tax Amount": "-500.00",
            "IGST Tax": "-500.00",
            "Credit Note No": "CN-001",
        },
        {
            "Seller GSTIN": "27AABCL1234C1Z4",
            "Invoice Number": "CN-002",
            "Invoice Date": "02/04/2026",
            "Transaction Type": "Refund",
            "Order ID": "AMZ-B2C-2",
            "SKU": "SKU-A",
            "HSN/SAC": "610910",
            "Quantity": "1",
            "Ship From State": "MH",
            "Ship To State": "MH",
            "Invoice Amount": "5250.00",
            "Tax Exclusive Gross": "5000.00",
            "Total Tax Amount": "250.00",
            "CGST Tax": "125.00",
            "SGST Tax": "125.00",
            "Credit Note No": "CN-002",
        },
        {
            "Seller GSTIN": "27AABCL1234C1Z4",
            "Invoice Number": "",
            "Invoice Date": "02/04/2026",
            "Transaction Type": "Cancel",
            "Order ID": "AMZ-CANCEL-0",
            "Order Date": "02/04/2026",
            "SKU": "SKU-A",
            "Invoice Amount": "0",
            "Tax Exclusive Gross": "0",
            "Total Tax Amount": "0",
        },
        {
            "Seller GSTIN": "27AABCL1234C1Z4",
            "Invoice Number": "INV-003",
            "Invoice Date": "03/04/2026",
            "Transaction Type": "Cancel",
            "Order ID": "AMZ-CANCEL-1",
            "Order Date": "02/04/2026",
            "SKU": "SKU-A",
            "HSN/SAC": "610910",
            "Quantity": "1",
            "Ship From State": "MH",
            "Ship To State": "KA",
            "Invoice Amount": "4200.00",
            "Tax Exclusive Gross": "4000.00",
            "Total Tax Amount": "200.00",
            "IGST Tax": "200.00",
            "Credit Note No": "CN-003",
        },
        {
            "Seller GSTIN": "27AABCL1234C1Z4",
            "Invoice Number": "",
            "Invoice Date": "03/04/2026",
            "Transaction Type": "FreeReplacement",
            "Order ID": "AMZ-FR-0",
            "SKU": "SKU-A",
            "Invoice Amount": "0",
            "Tax Exclusive Gross": "0",
            "Total Tax Amount": "0",
        },
    ]
    body = _records_to_csv(_AMZ_MTR_HEADER, records)
    preamble = "Amazon Merchant Tax Report,,,\nReport Period,Mar 2026,,,\n"
    return "\ufeff" + preamble + body


def _clean_amazon_mtr_and_settlement() -> tuple[str, str]:
    mtr = _records_to_csv(
        _AMZ_MTR_HEADER,
        [
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Invoice Number": "INV-AMZ-1",
                "Invoice Date": "01/04/2026",
                "Transaction Type": "Shipment",
                "Order ID": "AMZ-1001",
                "Order Date": "31/03/2026",
                "Shipment ID": "SHP-AMZ-1",
                "SKU": "SKU-A",
                "HSN/SAC": "610910",
                "Quantity": "1",
                "Warehouse ID": "WH-MH",
                "Ship From State": "MH",
                "Ship To State": "KA",
                "Invoice Amount": "105000.00",
                "Tax Exclusive Gross": "100000.00",
                "Total Tax Amount": "5000.00",
                "IGST Tax": "5000.00",
                "TCS IGST Amount": "500.00",
            }
        ],
    )
    summary_row = [
        "SET-APR-1",
        "30.03.2026",
        "31.03.2026",
        "31.03.2026 19:30:00 UTC",
        "86700.00",
        "INR",
        "",
        "",
        "",
        "",
        "",
        "",
        "",
    ]
    detail_records = [
        {
            "Transaction Type": "Order",
            "Order ID": "AMZ-1001",
            "SKU": "SKU-A",
            "Posted Date": "31.03.2026 19:30:00 UTC",
            "Amount Type": "ItemPrice",
            "Amount Description": "Principal",
            "Amount": "100000.00",
        },
        {
            "Transaction Type": "Order",
            "Order ID": "AMZ-1001",
            "SKU": "SKU-A",
            "Posted Date": "31.03.2026 19:30:00 UTC",
            "Amount Type": "ItemPrice",
            "Amount Description": "Tax",
            "Amount": "5000.00",
        },
        {
            "Transaction Type": "Order",
            "Order ID": "AMZ-1001",
            "SKU": "SKU-A",
            "Posted Date": "31.03.2026 19:30:00 UTC",
            "Amount Type": "ItemFees",
            "Amount Description": "Commission",
            "Amount": "-15000.00",
        },
        {
            "Transaction Type": "Order",
            "Order ID": "AMZ-1001",
            "SKU": "SKU-A",
            "Posted Date": "31.03.2026 19:30:00 UTC",
            "Amount Type": "ItemFees",
            "Amount Description": "GST on Commission",
            "Amount": "-2700.00",
        },
        {
            "Transaction Type": "Order",
            "Order ID": "AMZ-1001",
            "SKU": "SKU-A",
            "Posted Date": "31.03.2026 19:30:00 UTC",
            "Amount Type": "ItemWithheldTax",
            "Amount Description": "TCS IGST",
            "Amount": "-500.00",
        },
        {
            "Transaction Type": "Order",
            "Order ID": "AMZ-1001",
            "SKU": "SKU-A",
            "Posted Date": "31.03.2026 19:30:00 UTC",
            "Amount Type": "ItemWithheldTax",
            "Amount Description": "TDS Section 194-O",
            "Amount": "-100.00",
        },
    ]
    settlement_rows = [["Settlement ID", "Settlement Start Date", "Settlement End Date",
                        "Deposit Date", "Total Amount", "Currency", "Transaction Type",
                        "Order ID", "SKU", "Posted Date", "Amount Type",
                        "Amount Description", "Amount"], summary_row]
    for rec in detail_records:
        settlement_rows.append(
            [
                "",
                "",
                "",
                "",
                "",
                "",
                rec.get("Transaction Type", ""),
                rec.get("Order ID", ""),
                rec.get("SKU", ""),
                rec.get("Posted Date", ""),
                rec.get("Amount Type", ""),
                rec.get("Amount Description", ""),
                rec.get("Amount", ""),
            ]
        )
    return mtr, _csv_text(settlement_rows, delimiter="\t")


def _flipkart_clean_dataset() -> tuple[str, str]:
    sales_records = [
        {
            "Seller GSTIN": "27AABCL1234C1Z4",
            "Order ID": "OD1001",
            "Order Item ID": "OD1001-1",
            "Buyer Invoice ID (Invoice Number)": "FLK-INV-1001",
            "Buyer Invoice Date": "2026-03-31T19:30:00Z",
            "Order Date": "31/03/2026",
            "Event Type": "Sale",
            "Event Sub Type": "Sale",
            "SKU": "SKU-A",
            "FSN": "FSN1",
            "HSN Code (HSN/SAC)": "610910",
            "Item Quantity": "1",
            "Order Shipped From State": "MAHARASHTRA",
            "Customer's Delivery State": "KARNATAKA",
            "Customer's GSTIN": "",
            "Final Invoice Amount (Buyer Invoice Amount)": "105000.00",
            "Taxable Value (Final Invoice Amount -Taxes)": "100000.00",
            "IGST Amount (Rs.)": "5000.00",
            "CGST Amount (Rs.)": "0",
            "SGST Amount (Rs.)": "0",
            "Luxury Cess Amount (Rs.)": "0",
            "TCS IGST Amount (Rs.)": "500.00",
            "TCS CGST Amount (Rs.)": "0",
            "TCS SGST Amount (Rs.)": "0",
            "TDS 194O Amount (Rs.)": "100.00",
            "Commission": "-10000.00",
            "Fixed Fee": "-500.00",
            "Collection Fee": "-200.00",
            "Shipping Fee": "-300.00",
            "Reverse Shipping Fee": "0",
            "Taxes on Marketplace Fee (GST)": "-1980.00",
            "Bank Settlement Value (Settlement)": "91420.00",
        },
        {
            "Seller GSTIN": "27AABCL1234C1Z4",
            "Order ID": "OD1002",
            "Order Item ID": "OD1002-1",
            "Buyer Invoice ID (Invoice Number)": "CN-1002",
            "Buyer Invoice Date": "02-04-2026",
            "Order Date": "01-04-2026",
            "Event Type": "Customer Return",
            "Event Sub Type": "Customer Return",
            "SKU": "SKU-A",
            "FSN": "FSN1",
            "HSN Code (HSN/SAC)": "610910",
            "Item Quantity": "1",
            "Order Shipped From State": "MH",
            "Customer's Delivery State": "KA",
            "Customer's GSTIN": "",
            "Final Invoice Amount (Buyer Invoice Amount)": "21000.00",
            "Taxable Value (Final Invoice Amount -Taxes)": "20000.00",
            "IGST Amount (Rs.)": "1000.00",
            "CGST Amount (Rs.)": "0",
            "SGST Amount (Rs.)": "0",
            "Luxury Cess Amount (Rs.)": "0",
            "TCS IGST Amount (Rs.)": "100.00",
            "TCS CGST Amount (Rs.)": "0",
            "TCS SGST Amount (Rs.)": "0",
            "TDS 194O Amount (Rs.)": "20.00",
            "Commission": "0",
            "Fixed Fee": "0",
            "Collection Fee": "0",
            "Shipping Fee": "0",
            "Reverse Shipping Fee": "0",
            "Taxes on Marketplace Fee (GST)": "0",
            "Bank Settlement Value (Settlement)": "-20880.00",
        },
        {
            "Seller GSTIN": "27AABCL1234C1Z4",
            "Order ID": "OD1003",
            "Order Item ID": "OD1003-1",
            "Buyer Invoice ID (Invoice Number)": "CN-1003",
            "Buyer Invoice Date": "03/04/2026",
            "Order Date": "02/04/2026",
            "Event Type": "Courier Return",
            "Event Sub Type": "RTO",
            "SKU": "SKU-A",
            "FSN": "FSN1",
            "HSN Code (HSN/SAC)": "610910",
            "Item Quantity": "1",
            "Order Shipped From State": "MH",
            "Customer's Delivery State": "KA",
            "Customer's GSTIN": "",
            "Final Invoice Amount (Buyer Invoice Amount)": "10500.00",
            "Taxable Value (Final Invoice Amount -Taxes)": "10000.00",
            "IGST Amount (Rs.)": "500.00",
            "CGST Amount (Rs.)": "0",
            "SGST Amount (Rs.)": "0",
            "Luxury Cess Amount (Rs.)": "0",
            "TCS IGST Amount (Rs.)": "50.00",
            "TCS CGST Amount (Rs.)": "0",
            "TCS SGST Amount (Rs.)": "0",
            "TDS 194O Amount (Rs.)": "10.00",
            "Commission": "0",
            "Fixed Fee": "0",
            "Collection Fee": "0",
            "Shipping Fee": "0",
            "Reverse Shipping Fee": "-60.00",
            "Taxes on Marketplace Fee (GST)": "-10.80",
            "Bank Settlement Value (Settlement)": "-10510.80",
        },
        {
            "Seller GSTIN": "27AABCL1234C1Z4",
            "Order ID": "OD-CANCEL",
            "Order Item ID": "OD-CANCEL-1",
            "Buyer Invoice ID (Invoice Number)": "",
            "Buyer Invoice Date": "04-04-2026",
            "Order Date": "03-04-2026",
            "Event Type": "Cancellation",
            "Event Sub Type": "Cancellation",
            "SKU": "SKU-A",
            "FSN": "FSN1",
            "HSN Code (HSN/SAC)": "610910",
            "Item Quantity": "1",
            "Order Shipped From State": "MH",
            "Customer's Delivery State": "MH",
            "Customer's GSTIN": "",
            "Final Invoice Amount (Buyer Invoice Amount)": "0",
            "Taxable Value (Final Invoice Amount -Taxes)": "0",
            "IGST Amount (Rs.)": "0",
            "CGST Amount (Rs.)": "0",
            "SGST Amount (Rs.)": "0",
            "Luxury Cess Amount (Rs.)": "0",
            "TCS IGST Amount (Rs.)": "0",
            "TCS CGST Amount (Rs.)": "0",
            "TCS SGST Amount (Rs.)": "0",
            "TDS 194O Amount (Rs.)": "0",
            "Commission": "0",
            "Fixed Fee": "0",
            "Collection Fee": "0",
            "Shipping Fee": "0",
            "Reverse Shipping Fee": "0",
            "Taxes on Marketplace Fee (GST)": "0",
            "Bank Settlement Value (Settlement)": "0",
        },
        {
            "Seller GSTIN": "27AABCL1234C1Z4",
            "Order ID": "OD1005",
            "Order Item ID": "OD1005-1",
            "Buyer Invoice ID (Invoice Number)": "FLK-INV-1005",
            "Buyer Invoice Date": "04-04-2026",
            "Order Date": "04-04-2026",
            "Event Type": "Sale",
            "Event Sub Type": "Sale",
            "SKU": "SKU-B",
            "FSN": "FSN2",
            "HSN Code (HSN/SAC)": "610910",
            "Item Quantity": "2",
            "Order Shipped From State": "MH",
            "Customer's Delivery State": "MH",
            "Customer's GSTIN": "27AABCZ5544K1ZW",
            "Final Invoice Amount (Buyer Invoice Amount)": "52500.00",
            "Taxable Value (Final Invoice Amount -Taxes)": "50000.00",
            "IGST Amount (Rs.)": "0",
            "CGST Amount (Rs.)": "1250.00",
            "SGST Amount (Rs.)": "1250.00",
            "Luxury Cess Amount (Rs.)": "0",
            "TCS IGST Amount (Rs.)": "0",
            "TCS CGST Amount (Rs.)": "125.00",
            "TCS SGST Amount (Rs.)": "125.00",
            "TDS 194O Amount (Rs.)": "50.00",
            "Commission": "-5000.00",
            "Fixed Fee": "0",
            "Collection Fee": "0",
            "Shipping Fee": "0",
            "Reverse Shipping Fee": "0",
            "Taxes on Marketplace Fee (GST)": "-900.00",
            "Bank Settlement Value (Settlement)": "46300.00",
        },
    ]
    sales_csv = _records_to_csv(_FK_SALES_HEADER, sales_records)
    settlement_records = [
        {
            "NEFT ID": "NEFT1",
            "Payment Date": "02-04-2026",
            "Order ID": "OD1001",
            "Order Item ID": "OD1001-1",
            "Order Item Value": "100000.00",
            "Marketplace Fee": "-11000.00",
            "Taxes on Marketplace Fee": "-1980.00",
            "TDS 194O": "100.00",
            "TCS": "-500.00",
            "Bank Settlement Value": "91420.00",
        },
        {
            "NEFT ID": "NEFT1",
            "Payment Date": "03-04-2026",
            "Order ID": "OD1002",
            "Order Item ID": "OD1002-1",
            "Order Item Value": "-20000.00",
            "Marketplace Fee": "0",
            "Taxes on Marketplace Fee": "0",
            "TDS 194O": "-20.00",
            "TCS": "100.00",
            "Bank Settlement Value": "-20880.00",
        },
        {
            "NEFT ID": "NEFT2",
            "Payment Date": "04-04-2026",
            "Order ID": "OD1003",
            "Order Item ID": "OD1003-1",
            "Order Item Value": "-10000.00",
            "Marketplace Fee": "-60.00",
            "Taxes on Marketplace Fee": "-10.80",
            "TDS 194O": "-10.00",
            "TCS": "50.00",
            "Bank Settlement Value": "-10510.80",
        },
        {
            "NEFT ID": "NEFT2",
            "Payment Date": "05-04-2026",
            "Order ID": "OD1005",
            "Order Item ID": "OD1005-1",
            "Order Item Value": "50000.00",
            "Marketplace Fee": "-5000.00",
            "Taxes on Marketplace Fee": "-900.00",
            "TDS 194O": "50.00",
            "TCS": "-250.00",
            "Bank Settlement Value": "46300.00",
        },
    ]
    settlement_csv = _records_to_csv(_FK_SETTLEMENT_HEADER, settlement_records)
    return sales_csv, settlement_csv


class TestAmazonMTRParser(unittest.TestCase):
    def test_mixed_b2c_b2b_refunds_cancel_free_replacement_utgst_and_ist(self) -> None:
        result = parse_amazon_mtr_csv(_mixed_amazon_mtr_csv())
        self.assertEqual(result.detected_segment, "MIXED")
        self.assertEqual(result.b2b_row_count, 1)
        self.assertEqual(result.b2c_row_count, 4)
        self.assertEqual(result.shipment_rows, 2)
        self.assertEqual(result.refund_rows, 3)
        self.assertEqual(result.cancelled_rows_skipped, 1)
        self.assertEqual(result.free_replacement_rows_skipped, 1)
        self.assertEqual(result.gross_taxable_value, Decimal("175000.00"))
        self.assertEqual(result.returns_taxable_value, Decimal("19000.00"))
        self.assertEqual(result.net_taxable_value, Decimal("156000.00"))
        self.assertEqual(result.net_igst, Decimal("5550.00"))
        self.assertEqual(result.net_cgst, Decimal("1125.00"))
        self.assertEqual(result.net_sgst, Decimal("1125.00"))
        self.assertEqual(result.net_total_tax, Decimal("7800.00"))
        self.assertEqual(result.tcs_reported_in_mtr, Decimal("625.00"))
        self.assertEqual(result.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(result.exceptions, ())

        self.assertEqual(len(result.rows), 5)
        first = result.rows[0]
        # 2026-03-31T19:30:00Z is 2026-04-01 01:00 IST -> FY 2026-27.
        self.assertEqual(first.invoice_date.isoformat(), "2026-04-01")
        self.assertEqual(first.taxable_value, Decimal("125000.00"))
        self.assertEqual(first.invoice_amount, Decimal("131250.00"))
        self.assertEqual(first.tcs_amount, Decimal("625.00"))
        self.assertEqual(first.report_segment, "B2C")

        b2b = result.rows[1]
        self.assertEqual(b2b.report_segment, "B2B")
        self.assertEqual(b2b.cgst, Decimal("1250.00"))
        self.assertEqual(b2b.sgst, Decimal("1250.00"))  # SGST 1000 + UTGST 250 merged
        self.assertEqual(b2b.igst, ZERO)
        self.assertEqual(b2b.buyer_gstin, "27AABCZ5544K1ZW")

        neg_refund = result.rows[2]
        self.assertEqual(neg_refund.transaction_type, "refund")
        self.assertEqual(neg_refund.taxable_value, Decimal("-10000.00"))
        self.assertEqual(neg_refund.igst, Decimal("-500.00"))

        pos_refund = result.rows[3]
        self.assertEqual(pos_refund.transaction_type, "refund")
        self.assertEqual(pos_refund.taxable_value, Decimal("-5000.00"))
        self.assertEqual(pos_refund.cgst, Decimal("-125.00"))
        self.assertEqual(pos_refund.sgst, Decimal("-125.00"))

        cancel_nonzero = result.rows[4]
        self.assertEqual(cancel_nonzero.transaction_type, "cancel")
        self.assertEqual(cancel_nonzero.taxable_value, Decimal("-4000.00"))
        self.assertEqual(cancel_nonzero.credit_note_no, "CN-003")

    def test_adversarial_mtr_dates_gstin_mismatch_conflict_and_free_replacement(self) -> None:
        records = [
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Invoice Number": "BAD-DATE",
                "Invoice Date": "12/31/2026",
                "Transaction Type": "Shipment",
                "Order ID": "AMZ-BAD-DATE",
                "Invoice Amount": "10500.00",
                "Tax Exclusive Gross": "10000.00",
                "Total Tax Amount": "500.00",
                "IGST Tax": "500.00",
            },
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Invoice Number": "BAD-GSTIN",
                "Invoice Date": "01/04/2026",
                "Transaction Type": "Shipment",
                "Order ID": "AMZ-BAD-GSTIN",
                "Customer Bill To GSTID": "29INVALIDGSTIN1",
                "Invoice Amount": "1100.00",
                "Tax Exclusive Gross": "1000.00",
                "Total Tax Amount": "100.00",
                "CGST Tax": "50.00",
                "SGST Tax": "50.00",
                "Ship From State": "MH",
                "Ship To State": "KA",
            },
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Invoice Number": "MISMATCH",
                "Invoice Date": "01/04/2026",
                "Transaction Type": "Shipment",
                "Order ID": "AMZ-MISMATCH",
                "Invoice Amount": "5500.00",
                "Tax Exclusive Gross": "5000.00",
                "Total Tax Amount": "500.00",
                "CGST Tax": "100.00",
                "SGST Tax": "100.00",
                "Ship From State": "MH",
                "Ship To State": "MH",
            },
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Invoice Number": "CONFLICT",
                "Invoice Date": "01/04/2026",
                "Transaction Type": "Shipment",
                "Order ID": "AMZ-CONFLICT",
                "Invoice Amount": "1150.00",
                "Tax Exclusive Gross": "1000.00",
                "Total Tax Amount": "150.00",
                "CGST Tax": "50.00",
                "SGST Tax": "50.00",
                "IGST Tax": "50.00",
                "Ship From State": "MH",
                "Ship To State": "KA",
            },
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Invoice Number": "FREE-NONZERO",
                "Invoice Date": "01/04/2026",
                "Transaction Type": "FreeReplacement",
                "Order ID": "AMZ-FREE-1",
                "Invoice Amount": "1050.00",
                "Tax Exclusive Gross": "1000.00",
                "Total Tax Amount": "50.00",
                "IGST Tax": "50.00",
            },
        ]
        result = parse_amazon_mtr_csv(_records_to_csv(_AMZ_MTR_HEADER, records))
        self.assertEqual(result.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        codes = {ex.code for ex in result.exceptions}
        self.assertIn("INVALID_MARKETPLACE_ROW_DATE", codes)
        self.assertIn("INVALID_MARKETPLACE_BUYER_GSTIN", codes)
        self.assertIn("MTR_TAX_COMPONENT_MISMATCH", codes)
        self.assertIn("CONFLICTING_GST_TAX_HEADS", codes)
        self.assertIn("MTR_NONZERO_FREE_REPLACEMENT", codes)
        self.assertTrue(any("CONFLICTING_GST_TAX_HEADS" in w for w in result.warnings))
        # The US-date row and non-zero FreeReplacement row are excluded from parsed rows;
        # the three remaining valid-date rows parse (including the conflicting-heads row).
        self.assertEqual(len(result.rows), 3)

    def test_mtr_total_tax_only_header_has_no_component_mismatch_false_positive(self) -> None:
        header = [
            "Seller GSTIN",
            "Invoice Number",
            "Invoice Date",
            "Transaction Type",
            "Order ID",
            "Ship From State",
            "Ship To State",
            "Customer Bill To GSTID",
            "Invoice Amount",
            "Tax Exclusive Gross",
            "Total Tax Amount",
            "SKU",
            "HSN/SAC",
            "Quantity",
        ]
        records = [
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Invoice Number": "INV-TOT-1",
                "Invoice Date": "01/04/2026",
                "Transaction Type": "Shipment",
                "Order ID": "AMZ-TOT-1",
                "Ship From State": "MH",
                "Ship To State": "KA",
                "Invoice Amount": "10500.00",
                "Tax Exclusive Gross": "10000.00",
                "Total Tax Amount": "500.00",
                "SKU": "SKU-A",
                "HSN/SAC": "610910",
                "Quantity": "1",
            }
        ]
        result = parse_amazon_mtr_csv(_records_to_csv(header, records))
        self.assertEqual(result.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(
            any(ex.code == "MTR_TAX_COMPONENT_MISMATCH" for ex in result.exceptions)
        )
        self.assertEqual(result.net_total_tax, Decimal("500.00"))
        self.assertEqual(result.net_cgst, ZERO)
        self.assertEqual(result.net_igst, ZERO)


class TestAmazonSettlementParser(unittest.TestCase):
    def test_v2_tsv_summary_categories_ist_datetime_and_clean_total(self) -> None:
        _, settlement_tsv = _clean_amazon_mtr_and_settlement()
        result = parse_amazon_settlement_csv(settlement_tsv)
        self.assertEqual(result.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(result.format_detected, "v2_flat_file")
        self.assertEqual(result.settlement_id, "SET-APR-1")
        self.assertEqual(result.deposit_date.isoformat(), "2026-04-01")
        self.assertEqual(result.currency, "INR")
        self.assertEqual(result.gross_product_sales, Decimal("100000.00"))
        self.assertEqual(result.net_gst_collected, Decimal("5000.00"))
        self.assertEqual(result.commission_and_selling_fees, Decimal("15000.00"))
        self.assertEqual(result.commission_gst, Decimal("2700.00"))
        self.assertEqual(result.tcs_igst, Decimal("500.00"))
        self.assertEqual(result.tcs_deducted, Decimal("500.00"))
        self.assertEqual(result.tds_194o_deducted, Decimal("100.00"))
        self.assertEqual(result.net_payout_amount, Decimal("86700.00"))
        self.assertEqual(result.header_total_amount, Decimal("86700.00"))
        self.assertTrue(all(r.posted_date.isoformat() == "2026-04-01" for r in result.rows))
        categories = {r.category for r in result.rows}
        self.assertEqual(
            categories,
            {"principal", "tax", "commission_fee", "commission_gst", "tcs_igst", "tds_194o"},
        )

    def test_v2_opposite_sign_header_total_mismatch_is_caught(self) -> None:
        header = _AMZ_SETTLEMENT_V2_HEADER
        rows = [
            header,
            [
                "SET-SIGN",
                "30.03.2026",
                "31.03.2026",
                "31.03.2026",
                "1000.00",
                "INR",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
            ],
            [
                "",
                "",
                "",
                "",
                "",
                "",
                "Refund",
                "AMZ-SIGN-1",
                "SKU-A",
                "31.03.2026",
                "ItemPrice",
                "Principal",
                "-1000.00",
            ],
        ]
        result = parse_amazon_settlement_csv(_csv_text(rows, delimiter="\t"))
        self.assertEqual(result.header_total_amount, Decimal("1000.00"))
        self.assertEqual(result.net_payout_amount, Decimal("-1000.00"))
        self.assertIn(
            "AMAZON_SETTLEMENT_TOTAL_MISMATCH", {ex.code for ex in result.exceptions}
        )
        self.assertEqual(result.safe_end_state, SafeEndState.NEEDS_REVIEW)

    def test_v2_non_inr_currency_hard_block(self) -> None:
        header = _AMZ_SETTLEMENT_V2_HEADER
        rows = [
            header,
            [
                "SET-USD",
                "30.03.2026",
                "31.03.2026",
                "31.03.2026",
                "100000.00",
                "USD",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
            ],
            [
                "",
                "",
                "",
                "",
                "",
                "USD",
                "Order",
                "AMZ-USD-1",
                "SKU-A",
                "31.03.2026",
                "ItemPrice",
                "Principal",
                "100000.00",
            ],
        ]
        result = parse_amazon_settlement_csv(_csv_text(rows, delimiter="\t"))
        self.assertEqual(result.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn(
            "UNSUPPORTED_MARKETPLACE_CURRENCY", {ex.code for ex in result.exceptions}
        )

    def test_date_range_wide_headers_all_component_slots_and_exact_total(self) -> None:
        header = [
            "Date/Time",
            "Type",
            "Order ID",
            "SKU",
            "Product Sales",
            "Product Sales Tax",
            "Selling Fees",
            "FBA Fees",
            "Other Transaction Fees",
            "GST on Fees",
            "Marketplace Withheld Tax",
            "TDS 194-O",
            "Shipping Credits",
            "Shipping Credits Tax",
            "Gift Wrap Credits",
            "Gift Wrap Credits Tax",
            "Promotional Rebates",
            "Promotional Rebates Tax",
            "Other",
            "Total",
            "Settlement ID",
            "Currency",
        ]
        row = [
            "31.03.2026 19:30:00 UTC",
            "Order",
            "AMZ-WIDE-1",
            "SKU-A",
            "100000.00",
            "5000.00",
            "-10000.00",
            "-2000.00",
            "-500.00",
            "-2250.00",
            "-500.00",
            "-100.00",
            "300.00",
            "15.00",
            "100.00",
            "18.00",
            "-500.00",
            "-90.00",
            "200.00",
            "89693.00",
            "SET-WIDE-1",
            "INR",
        ]
        result = parse_amazon_settlement_csv(_csv_text([header, row]))
        self.assertEqual(result.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(result.format_detected, "date_range_wide")
        self.assertEqual(result.settlement_id, "SET-WIDE-1")
        self.assertEqual(result.gross_product_sales, Decimal("100000.00"))
        self.assertEqual(result.net_gst_collected, Decimal("4943.00"))
        self.assertEqual(result.commission_and_selling_fees, Decimal("12500.00"))
        self.assertEqual(result.commission_gst, Decimal("2250.00"))
        self.assertEqual(result.tcs_deducted, Decimal("500.00"))
        self.assertEqual(result.tds_194o_deducted, Decimal("100.00"))
        self.assertEqual(result.other_adjustments, Decimal("100.00"))
        self.assertEqual(result.net_payout_amount, Decimal("89693.00"))
        self.assertEqual(result.rows[0].posted_date.isoformat(), "2026-04-01")
        amounts_by_desc = {r.amount_description: r.amount for r in result.rows}
        self.assertEqual(amounts_by_desc["Shipping Credits"], Decimal("300.00"))
        self.assertEqual(amounts_by_desc["Shipping Credits Tax"], Decimal("15.00"))
        self.assertEqual(amounts_by_desc["Gift Wrap Credits"], Decimal("100.00"))
        self.assertEqual(amounts_by_desc["Giftwrap Credits Tax"], Decimal("18.00"))
        self.assertEqual(amounts_by_desc["Promotional Rebates"], Decimal("-500.00"))
        self.assertEqual(amounts_by_desc["Promotional Rebates Tax"], Decimal("-90.00"))
        self.assertEqual(amounts_by_desc["Other"], Decimal("200.00"))


class TestAmazonMultichannelE2E(unittest.TestCase):
    def _reconcile(self, lines, *, registered: dict[str, str]):
        req = MultiChannelReconRequest(
            brand_name="Lemon Apparel Studio Pvt. Ltd.",
            return_period="042026",
            recon_date="2026-04-30",
            aato_inr=Decimal("65000000.00"),
            ever_crossed_5cr_since_2017=True,
            registered_state_gstins=registered,
            lines=lines,
        )
        return reconcile_multichannel_and_tcs(req)

    def test_amazon_mtr_and_settlement_clean_e2e_tcs_tds_and_dr_cr(self) -> None:
        mtr_csv, settlement_tsv = _clean_amazon_mtr_and_settlement()
        mtr = parse_amazon_mtr_csv(mtr_csv)
        settlement = parse_amazon_settlement_csv(settlement_tsv)
        lines, bridge_exceptions = build_amazon_multichannel_lines(mtr, settlement)
        self.assertEqual(bridge_exceptions, [])
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertEqual(line.commission_fee, Decimal("15000.00"))
        self.assertEqual(line.commission_gst, Decimal("2700.00"))
        self.assertEqual(line.reported_tcs_deducted, Decimal("500.00"))
        self.assertEqual(line.reported_tds_194o_deducted, Decimal("100.00"))
        self.assertEqual(line.net_payout_received, Decimal("86700.00"))

        res = self._reconcile(
            lines,
            registered={"MH": "27AABCL1234C1Z4", "KA": "29AABCL1234C1Z0"},
        )
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(res.books_balanced)
        self.assertEqual(res.total_statutory_tcs_inr, Decimal("500.00"))
        self.assertEqual(res.total_reported_tcs_inr, Decimal("500.00"))
        self.assertEqual(res.total_reported_tds_194o_inr, Decimal("100.00"))
        self.assertEqual(
            sum((p.dr for p in res.trial_balance), ZERO),
            sum((p.cr for p in res.trial_balance), ZERO),
        )
        self.assertTrue(
            any(
                p.account == "TDS_194O_Receivable_Asset" and p.dr == Decimal("100.00")
                for p in res.trial_balance
            )
        )
        self.assertTrue(
            any(
                p.account == "TCS_Electronic_Cash_Ledger_Asset" and p.dr == Decimal("500.00")
                for p in res.trial_balance
            )
        )

    def test_amazon_unregistered_hr_unmatched_order_and_account_level_fee(self) -> None:
        mtr_csv = _records_to_csv(
            _AMZ_MTR_HEADER,
            [
                {
                    "Seller GSTIN": "27AABCL1234C1Z4",
                    "Invoice Number": "INV-HR-1",
                    "Invoice Date": "01/04/2026",
                    "Transaction Type": "Shipment",
                    "Order ID": "AMZ-HR-1",
                    "Order Date": "31/03/2026",
                    "Shipment ID": "SHP-HR-1",
                    "SKU": "SKU-HR",
                    "HSN/SAC": "610910",
                    "Quantity": "1",
                    "Warehouse ID": "WH-HR",
                    "Ship From State": "HR",
                    "Ship To State": "DL",
                    "Invoice Amount": "42000.00",
                    "Tax Exclusive Gross": "40000.00",
                    "Total Tax Amount": "2000.00",
                    "IGST Tax": "2000.00",
                }
            ],
        )
        header = _AMZ_SETTLEMENT_V2_HEADER
        summary = [
            "SET-HR-1",
            "30.03.2026",
            "31.03.2026",
            "31.03.2026",
            "39155.00",
            "INR",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
        ]
        details = [
            ["", "", "", "", "", "", "Order", "AMZ-HR-1", "SKU-HR", "31.03.2026", "ItemPrice", "Principal", "40000.00"],
            ["", "", "", "", "", "", "Order", "AMZ-HR-1", "SKU-HR", "31.03.2026", "ItemPrice", "Tax", "2000.00"],
            ["", "", "", "", "", "", "Order", "AMZ-HR-1", "SKU-HR", "31.03.2026", "ItemFees", "Commission", "-6000.00"],
            ["", "", "", "", "", "", "Order", "AMZ-HR-1", "SKU-HR", "31.03.2026", "ItemFees", "GST on Commission", "-1080.00"],
            ["", "", "", "", "", "", "Order", "AMZ-HR-1", "SKU-HR", "31.03.2026", "ItemWithheldTax", "TCS IGST", "-200.00"],
            ["", "", "", "", "", "", "Order", "AMZ-HR-1", "SKU-HR", "31.03.2026", "ItemWithheldTax", "TDS Section 194-O", "-40.00"],
            ["", "", "", "", "", "", "Order", "AMZ-UNKNOWN", "SKU-X", "31.03.2026", "ItemPrice", "Principal", "5000.00"],
            ["", "", "", "", "", "", "Order", "AMZ-UNKNOWN", "SKU-X", "31.03.2026", "ItemWithheldTax", "TCS IGST", "-25.00"],
            ["", "", "", "", "", "", "Other", "", "", "31.03.2026", "ServiceFee", "Advertising", "-500.00"],
        ]
        settlement_tsv = _csv_text([header, summary, *details], delimiter="\t")
        mtr = parse_amazon_mtr_csv(mtr_csv)
        settlement = parse_amazon_settlement_csv(settlement_tsv)
        self.assertEqual(settlement.safe_end_state, SafeEndState.AUTO_VERIFIED)
        lines, bridge_exceptions = build_amazon_multichannel_lines(mtr, settlement)
        bridge_codes = {ex.code for ex in bridge_exceptions}
        self.assertIn("AMAZON_SETTLEMENT_UNMATCHED_ORDER", bridge_codes)
        self.assertIn("AMAZON_SETTLEMENT_ACCOUNT_LEVEL_ADJUSTMENT", bridge_codes)

        res = self._reconcile(
            lines,
            registered={"MH": "27AABCL1234C1Z4", "KA": "29AABCL1234C1Z0"},
        )
        self.assertTrue(res.books_balanced)
        self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn(
            "UNREGISTERED_WAREHOUSE_STATE_APOB", {ex.code for ex in res.exceptions}
        )
        self.assertIn("HR", res.unregistered_warehouse_states)
        self.assertEqual(
            sum((p.dr for p in res.trial_balance), ZERO),
            sum((p.cr for p in res.trial_balance), ZERO),
        )


class TestFlipkartParsers(unittest.TestCase):
    def test_sales_real_headers_events_rto_fee_and_ist_dates(self) -> None:
        sales_csv, _ = _flipkart_clean_dataset()
        sales = parse_flipkart_sales_csv(sales_csv)
        self.assertEqual(sales.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(sales.sale_rows, 2)
        self.assertEqual(sales.return_rows, 2)
        self.assertEqual(sales.cancelled_rows_skipped, 1)
        self.assertEqual(sales.b2b_row_count, 1)
        self.assertEqual(sales.b2c_row_count, 3)
        self.assertEqual(sales.gross_taxable_value, Decimal("150000.00"))
        self.assertEqual(sales.returns_taxable_value, Decimal("30000.00"))
        self.assertEqual(sales.net_taxable_value, Decimal("120000.00"))
        self.assertEqual(sales.net_igst, Decimal("3500.00"))
        self.assertEqual(sales.net_cgst, Decimal("1250.00"))
        self.assertEqual(sales.net_sgst, Decimal("1250.00"))
        self.assertEqual(sales.net_total_tax, Decimal("6000.00"))
        self.assertEqual(sales.tcs_total, Decimal("600.00"))
        self.assertEqual(sales.tds_194o_total, Decimal("120.00"))
        self.assertEqual(sales.marketplace_fee_total, Decimal("16060.00"))
        self.assertEqual(sales.marketplace_fee_gst_total, Decimal("2890.80"))
        self.assertEqual(sales.bank_settlement_total, Decimal("106329.20"))
        self.assertTrue(sales.has_settlement_columns)

        self.assertEqual(len(sales.rows), 4)
        sale = sales.rows[0]
        self.assertEqual(sale.invoice_date.isoformat(), "2026-04-01")
        self.assertEqual(sale.ship_from_state, "MH")
        self.assertEqual(sale.delivery_state, "KA")
        self.assertEqual(sale.marketplace_fee, Decimal("11000.00"))
        self.assertEqual(sale.marketplace_fee_gst, Decimal("1980.00"))
        self.assertEqual(sale.tcs_igst, Decimal("500.00"))
        self.assertEqual(sale.tds_194o_amount, Decimal("100.00"))
        self.assertEqual(sale.bank_settlement_value, Decimal("91420.00"))

        customer_return = sales.rows[1]
        self.assertEqual(customer_return.invoice_date.isoformat(), "2026-04-02")
        self.assertEqual(customer_return.taxable_value, Decimal("-20000.00"))
        self.assertEqual(customer_return.igst, Decimal("-1000.00"))
        self.assertEqual(customer_return.tcs_igst, Decimal("-100.00"))
        self.assertEqual(customer_return.tds_194o_amount, Decimal("-20.00"))
        self.assertEqual(customer_return.bank_settlement_value, Decimal("-20880.00"))

        rto = sales.rows[2]
        self.assertEqual(rto.event_type, "courier return")
        self.assertEqual(rto.invoice_date.isoformat(), "2026-04-03")
        self.assertEqual(rto.taxable_value, Decimal("-10000.00"))
        self.assertEqual(rto.bank_settlement_value, Decimal("-10510.80"))
        # Reverse Shipping Fee on RTO remains a POSITIVE fee expense, never a refund.
        self.assertEqual(rto.marketplace_fee, Decimal("60.00"))
        self.assertEqual(rto.marketplace_fee_gst, Decimal("10.80"))

        b2b = sales.rows[3]
        self.assertEqual(b2b.buyer_gstin, "27AABCZ5544K1ZW")
        self.assertEqual(b2b.cgst, Decimal("1250.00"))
        self.assertEqual(b2b.sgst, Decimal("1250.00"))
        self.assertEqual(b2b.tcs_total, Decimal("250.00"))

    def test_sales_preserves_signed_bank_settlement_and_flags_conflicting_tax_heads(self) -> None:
        records = [
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Order ID": "OD-NEG-SETTLE",
                "Order Item ID": "OD-NEG-SETTLE-1",
                "Buyer Invoice ID (Invoice Number)": "INV-NEG",
                "Buyer Invoice Date": "01-04-2026",
                "Event Type": "Sale",
                "Event Sub Type": "Sale",
                "SKU": "SKU-A",
                "HSN Code (HSN/SAC)": "610910",
                "Item Quantity": "1",
                "Order Shipped From State": "MH",
                "Customer's Delivery State": "MH",
                "Final Invoice Amount (Buyer Invoice Amount)": "1050.00",
                "Taxable Value (Final Invoice Amount -Taxes)": "1000.00",
                "CGST Amount (Rs.)": "50.00",
                "SGST Amount (Rs.)": "50.00",
                "IGST Amount (Rs.)": "25.00",
                "Marketplace Fee": "900.00",
                "Taxes on Marketplace Fee (GST)": "162.00",
                "Bank Settlement Value (Settlement)": "-162.00",
            }
        ]
        result = parse_flipkart_sales_csv(_records_to_csv(_FK_SALES_HEADER, records))
        self.assertEqual(result.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn(
            "CONFLICTING_GST_TAX_HEADS", {ex.code for ex in result.exceptions}
        )
        self.assertTrue(any("CONFLICTING_GST_TAX_HEADS" in w for w in result.warnings))
        self.assertEqual(result.rows[0].bank_settlement_value, Decimal("-162.00"))

    def test_settlement_independent_per_column_sign_detection(self) -> None:
        header = _FK_SETTLEMENT_HEADER
        rows = [
            header,
            [
                "NEFT1",
                "02-04-2026",
                "OD-SIGN",
                "OD-SIGN-1",
                "10000.00",
                "-500.00",
                "90.00",
                "10.00",
                "-50.00",
                "9350.00",
            ],
            [
                "NEFT1",
                "02-04-2026",
                "OD-SIGN",
                "OD-SIGN-2",
                "20000.00",
                "-1000.00",
                "180.00",
                "20.00",
                "-100.00",
                "19100.00",
            ],
        ]
        result = parse_flipkart_settlement_csv(_csv_text(rows))
        self.assertEqual(result.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(result.total_marketplace_fee, Decimal("1500.00"))
        self.assertEqual(result.total_marketplace_fee_gst, Decimal("270.00"))
        self.assertEqual(result.total_tcs, Decimal("150.00"))
        self.assertEqual(result.total_tds_194o, Decimal("30.00"))
        first, second = result.rows
        self.assertEqual(first.marketplace_fee, Decimal("500.00"))
        self.assertEqual(first.marketplace_fee_gst, Decimal("90.00"))
        self.assertEqual(first.tcs_total, Decimal("50.00"))
        self.assertEqual(first.tds_194o, Decimal("10.00"))
        self.assertEqual(second.marketplace_fee, Decimal("1000.00"))
        self.assertEqual(second.marketplace_fee_gst, Decimal("180.00"))
        self.assertEqual(second.tcs_total, Decimal("100.00"))
        self.assertEqual(second.tds_194o, Decimal("20.00"))


class TestFlipkartMultichannelE2E(unittest.TestCase):
    def _reconcile(self, lines, *, registered: dict[str, str]):
        return reconcile_multichannel_and_tcs(
            MultiChannelReconRequest(
                brand_name="Lemon Apparel Studio Pvt. Ltd.",
                return_period="042026",
                recon_date="2026-04-30",
                aato_inr=Decimal("65000000.00"),
                ever_crossed_5cr_since_2017=True,
                registered_state_gstins=registered,
                lines=lines,
            )
        )

    def test_flipkart_sales_and_settlement_e2e_returns_rto_tds_and_dr_cr(self) -> None:
        sales_csv, settlement_csv = _flipkart_clean_dataset()
        sales = parse_flipkart_sales_csv(sales_csv)
        settlement = parse_flipkart_settlement_csv(settlement_csv)
        self.assertEqual(settlement.total_marketplace_fee, Decimal("16060.00"))
        self.assertEqual(settlement.total_marketplace_fee_gst, Decimal("2890.80"))
        self.assertEqual(settlement.total_tcs, Decimal("600.00"))
        self.assertEqual(settlement.total_tds_194o, Decimal("120.00"))
        self.assertEqual(settlement.total_bank_settlement, Decimal("106329.20"))

        lines, bridge_exceptions = build_flipkart_multichannel_lines(sales, settlement)
        self.assertEqual(bridge_exceptions, [])
        self.assertEqual(len(lines), 2)
        by_states = {(ln.dispatch_warehouse_state, ln.buyer_state): ln for ln in lines}
        inter = by_states[("MH", "KA")]
        self.assertEqual(inter.gross_taxable_value, Decimal("100000.00"))
        self.assertEqual(inter.returns_taxable_value, Decimal("30000.00"))
        self.assertEqual(inter.net_gst_amount, Decimal("3500.00"))
        self.assertEqual(inter.commission_fee, Decimal("11060.00"))
        self.assertEqual(inter.commission_gst, Decimal("1990.80"))
        self.assertEqual(inter.reported_tcs_deducted, Decimal("350.00"))
        self.assertEqual(inter.reported_tds_194o_deducted, Decimal("70.00"))
        self.assertEqual(inter.net_payout_received, Decimal("60029.20"))

        intra = by_states[("MH", "MH")]
        self.assertEqual(intra.buyer_gstin, "27AABCZ5544K1ZW")
        self.assertEqual(intra.commission_fee, Decimal("5000.00"))
        self.assertEqual(intra.reported_tcs_deducted, Decimal("250.00"))
        self.assertEqual(intra.net_payout_received, Decimal("46300.00"))

        res = self._reconcile(
            lines,
            registered={"MH": "27AABCL1234C1Z4", "KA": "29AABCL1234C1Z0"},
        )
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(res.books_balanced)
        self.assertEqual(res.total_statutory_tcs_inr, Decimal("600.00"))
        self.assertEqual(res.total_reported_tcs_inr, Decimal("600.00"))
        self.assertEqual(res.total_reported_tds_194o_inr, Decimal("120.00"))
        self.assertEqual(
            sum((p.dr for p in res.trial_balance), ZERO),
            sum((p.cr for p in res.trial_balance), ZERO),
        )

    def test_flipkart_multi_item_order_item_id_join_and_independent_signs(self) -> None:
        sales_records = [
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Order ID": "OD-MULTI",
                "Order Item ID": "OD-MULTI-1",
                "Buyer Invoice ID (Invoice Number)": "INV-M1",
                "Buyer Invoice Date": "01-04-2026",
                "Event Type": "Sale",
                "Event Sub Type": "Sale",
                "SKU": "SKU-A",
                "HSN Code (HSN/SAC)": "610910",
                "Item Quantity": "1",
                "Order Shipped From State": "MH",
                "Customer's Delivery State": "KA",
                "Final Invoice Amount (Buyer Invoice Amount)": "10500.00",
                "Taxable Value (Final Invoice Amount -Taxes)": "10000.00",
                "IGST Amount (Rs.)": "500.00",
            },
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Order ID": "OD-MULTI",
                "Order Item ID": "OD-MULTI-2",
                "Buyer Invoice ID (Invoice Number)": "INV-M2",
                "Buyer Invoice Date": "01-04-2026",
                "Event Type": "Sale",
                "Event Sub Type": "Sale",
                "SKU": "SKU-B",
                "HSN Code (HSN/SAC)": "610910",
                "Item Quantity": "1",
                "Order Shipped From State": "MH",
                "Customer's Delivery State": "MH",
                "Final Invoice Amount (Buyer Invoice Amount)": "21000.00",
                "Taxable Value (Final Invoice Amount -Taxes)": "20000.00",
                "CGST Amount (Rs.)": "500.00",
                "SGST Amount (Rs.)": "500.00",
            },
        ]
        sales_csv = _records_to_csv(_FK_SALES_HEADER, sales_records)
        settlement_rows = [
            _FK_SETTLEMENT_HEADER,
            ["NEFT1", "02-04-2026", "OD-MULTI", "OD-MULTI-1", "10000.00", "-500.00", "90.00", "10.00", "-50.00", "9850.00"],
            ["NEFT1", "02-04-2026", "OD-MULTI", "OD-MULTI-2", "20000.00", "-1000.00", "180.00", "20.00", "-100.00", "19700.00"],
        ]
        sales = parse_flipkart_sales_csv(sales_csv)
        settlement = parse_flipkart_settlement_csv(_csv_text(settlement_rows))
        lines, bridge_exceptions = build_flipkart_multichannel_lines(sales, settlement)
        self.assertEqual(bridge_exceptions, [])
        self.assertEqual(len(lines), 2)
        by_states = {(ln.dispatch_warehouse_state, ln.buyer_state): ln for ln in lines}
        inter = by_states[("MH", "KA")]
        intra = by_states[("MH", "MH")]
        self.assertEqual(inter.commission_fee, Decimal("500.00"))
        self.assertEqual(inter.commission_gst, Decimal("90.00"))
        self.assertEqual(inter.reported_tcs_deducted, Decimal("50.00"))
        self.assertEqual(inter.reported_tds_194o_deducted, Decimal("10.00"))
        self.assertEqual(inter.net_payout_received, Decimal("9850.00"))
        self.assertEqual(intra.commission_fee, Decimal("1000.00"))
        self.assertEqual(intra.commission_gst, Decimal("180.00"))
        self.assertEqual(intra.reported_tcs_deducted, Decimal("100.00"))
        self.assertEqual(intra.reported_tds_194o_deducted, Decimal("20.00"))
        self.assertEqual(intra.net_payout_received, Decimal("19700.00"))

        res = self._reconcile(
            lines,
            registered={"MH": "27AABCL1234C1Z4", "KA": "29AABCL1234C1Z0"},
        )
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(res.books_balanced)
        self.assertEqual(
            sum((p.dr for p in res.trial_balance), ZERO),
            sum((p.cr for p in res.trial_balance), ZERO),
        )

    def test_flipkart_stale_1pct_tcs_trap_detected_with_balanced_books(self) -> None:
        records = [
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Order ID": "OD-STALE",
                "Order Item ID": "OD-STALE-1",
                "Buyer Invoice ID (Invoice Number)": "INV-STALE",
                "Buyer Invoice Date": "01-04-2026",
                "Event Type": "Sale",
                "Event Sub Type": "Sale",
                "SKU": "SKU-A",
                "HSN Code (HSN/SAC)": "610910",
                "Item Quantity": "1",
                "Order Shipped From State": "MH",
                "Customer's Delivery State": "KA",
                "Final Invoice Amount (Buyer Invoice Amount)": "105000.00",
                "Taxable Value (Final Invoice Amount -Taxes)": "100000.00",
                "IGST Amount (Rs.)": "5000.00",
                "TCS IGST Amount (Rs.)": "1000.00",  # stale 1% instead of 0.5%
                "Marketplace Fee": "0",
                "Taxes on Marketplace Fee (GST)": "0",
                "Bank Settlement Value (Settlement)": "104000.00",
            }
        ]
        sales = parse_flipkart_sales_csv(_records_to_csv(_FK_SALES_HEADER, records))
        lines, bridge_exceptions = build_flipkart_multichannel_lines(sales)
        self.assertEqual(bridge_exceptions, [])
        res = self._reconcile(
            lines, registered={"MH": "27AABCL1234C1Z4", "KA": "29AABCL1234C1Z0"}
        )
        self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn(
            "ECO_TCS_RATE_OR_AMOUNT_MISMATCH", {ex.code for ex in res.exceptions}
        )
        self.assertEqual(res.total_statutory_tcs_inr, Decimal("500.00"))
        self.assertEqual(res.total_reported_tcs_inr, Decimal("1000.00"))
        self.assertTrue(res.books_balanced)
        self.assertEqual(
            sum((p.dr for p in res.trial_balance), ZERO),
            sum((p.cr for p in res.trial_balance), ZERO),
        )


class TestNICEInvoiceV11(unittest.TestCase):
    def _base(self) -> dict:
        return copy.deepcopy(load_sample_multichannel_bundle()["einvoice_default"])

    def test_3_decimal_tax_quantized_before_totals_passes_validator(self) -> None:
        base = self._base()
        base["buyer_gstin"] = "27AABCZ5544K1ZW"
        base["buyer_state"] = "MH"
        base["buyer_addr1"] = "Bandra Kurla Complex"
        base["buyer_loc"] = "Mumbai"
        base["buyer_pin"] = "400051"
        base["items"] = [
            {
                "description": "Cotton Tee",
                "hsn_code": "610910",
                "quantity": "1",
                "unit": "PCS",
                "unit_price": "1100.00",
                "taxable_value": "1000.00",
                "discount": "100.00",
                "gst_rate_pct": "10.00",
                "cgst": "50.004",
                "sgst": "50.004",
                "igst": "0.00",
                "cess_rate_pct": "6.00",
                "cess_amt": "60.00",
            }
        ]
        res = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(base)
        )
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        payload = res.nic_schema_payload
        self.assertEqual(validate_nic_einvoice_v1_1_payload(payload), [])
        item = payload["ItemList"][0]
        self.assertEqual(item["CgstAmt"], 50)
        self.assertEqual(item["SgstAmt"], 50)
        self.assertEqual(item["CesAmt"], 60)
        self.assertEqual(item["Discount"], 100)
        self.assertEqual(item["AssAmt"], 1000)
        self.assertEqual(item["TotAmt"], 1100)
        self.assertEqual(item["TotItemVal"], 1160)
        val = payload["ValDtls"]
        self.assertEqual(val["AssVal"], 1000)
        self.assertEqual(val["CgstVal"], 50)
        self.assertEqual(val["SgstVal"], 50)
        self.assertEqual(val["CesVal"], 60)
        self.assertEqual(val["Discount"], 100)
        self.assertEqual(val["TotInvVal"], 1160)
        # ItemList sums equal ValDtls exactly (no paisa drift from 3-decimal inputs).
        self.assertEqual(
            Decimal(str(item["AssAmt"])) + Decimal(str(item["CgstAmt"])) + Decimal(str(item["SgstAmt"])) + Decimal(str(item["IgstAmt"])) + Decimal(str(item["CesAmt"])),
            Decimal(str(val["TotInvVal"])),
        )

    def test_omitted_address_g9d_style_emits_valid_numeric_payload(self) -> None:
        base = self._base()
        for key in (
            "supplier_addr1",
            "supplier_loc",
            "supplier_pin",
            "buyer_addr1",
            "buyer_loc",
            "buyer_pin",
        ):
            base.pop(key, None)
        res = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(base)
        )
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(res.used_default_address_placeholders)
        payload = res.nic_schema_payload
        self.assertEqual(validate_nic_einvoice_v1_1_payload(payload), [])
        for party in ("SellerDtls", "BuyerDtls"):
            dtls = payload[party]
            self.assertTrue(isinstance(dtls["Addr1"], str) and len(dtls["Addr1"]) >= 1)
            self.assertTrue(isinstance(dtls["Loc"], str) and len(dtls["Loc"]) >= 3)
            self.assertIsInstance(dtls["Pin"], int)
            self.assertNotIsInstance(dtls["Pin"], bool)
            self.assertTrue(100000 <= dtls["Pin"] <= 999999)
        item = payload["ItemList"][0]
        for key in ("UnitPrice", "TotAmt", "AssAmt", "TotItemVal"):
            self.assertIsInstance(item[key], (int, float))
            self.assertNotIsInstance(item[key], str)
        self.assertIsInstance(payload["ValDtls"]["TotInvVal"], (int, float))
        self.assertNotIsInstance(payload["ValDtls"]["TotInvVal"], str)

    def test_stock_transfer_suptyp_b2b_export_lut_and_pin_blocks(self) -> None:
        base = self._base()
        stf = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(
                {
                    **base,
                    "supply_category": EInvoiceSupplyCategory.STOCK_TRANSFER.value,
                    "buyer_gstin": "29AABCL1234C1Z0",
                    "buyer_state": "KA",
                }
            )
        )
        self.assertEqual(stf.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(stf.nic_schema_payload["TranDtls"]["SupTyp"], "B2B")
        self.assertNotEqual(stf.nic_schema_payload["TranDtls"]["SupTyp"], "STF")
        self.assertEqual(validate_nic_einvoice_v1_1_payload(stf.nic_schema_payload), [])

        exp_data = {
            **base,
            "supply_category": EInvoiceSupplyCategory.EXPORT_LUT.value,
            "buyer_name": "Global Retail LLC",
            "buyer_gstin": "",
            "items": [{**base["items"][0], "igst": "0.00"}],
        }
        for key in ("buyer_addr1", "buyer_loc", "buyer_pin"):
            exp_data.pop(key, None)
        exp_lut = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(exp_data)
        )
        self.assertEqual(exp_lut.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(exp_lut.nic_schema_payload["TranDtls"]["SupTyp"], "EXPWOP")
        buyer = exp_lut.nic_schema_payload["BuyerDtls"]
        self.assertEqual(buyer["Gstin"], "URP")
        self.assertEqual(buyer["Pos"], "96")
        self.assertEqual(buyer["Stcd"], "96")
        self.assertEqual(buyer["Pin"], 999999)
        self.assertEqual(validate_nic_einvoice_v1_1_payload(exp_lut.nic_schema_payload), [])

        seller_pin_999999 = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate({**exp_data, "supplier_pin": "999999"})
        )
        self.assertEqual(
            seller_pin_999999.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK
        )
        self.assertIn(
            "INVALID_EINVOICE_PIN_CODE",
            {ex.code for ex in seller_pin_999999.exceptions},
        )

        domestic_buyer_pin_999999 = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate({**base, "buyer_pin": "999999"})
        )
        self.assertEqual(
            domestic_buyer_pin_999999.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK
        )
        self.assertIn(
            "INVALID_EINVOICE_PIN_CODE",
            {ex.code for ex in domestic_buyer_pin_999999.exceptions},
        )

        short_name = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate({**base, "buyer_name": "AB"})
        )
        self.assertEqual(short_name.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn(
            "INVALID_EINVOICE_LEGAL_NAME", {ex.code for ex in short_name.exceptions}
        )

    def test_preflight_preview_labeling_no_fake_live_irn(self) -> None:
        res = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(self._base())
        )
        payload = res.nic_schema_payload
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(res.is_live_irp_registered)
        self.assertEqual(res.irn_status_label, "Pre-Flight Preview — Upload to NIC IRP")
        self.assertEqual(res.mode, "preflight_preview_upload_to_nic_irp")
        self.assertNotIn("Irn", payload)
        qr = json.loads(res.signed_qr_payload_preview)
        self.assertEqual(qr["Status"], "Pre-Flight Preview — Upload to NIC IRP")
        self.assertFalse(qr["IsLiveIrpRegistered"])
        self.assertEqual(qr["IrnPreviewHash"], res.irn_preview)
        self.assertNotIn("Irn", qr)
        self.assertIn("Pre-flight preview only", qr["Note"])
        self.assertTrue(
            res.plain_english_summary.startswith(
                "Pre-Flight Preview — Upload to NIC IRP: "
            )
        )

    def test_validator_rejects_strings_stf_pin_short_names_missing_addr_and_fake_irn(self) -> None:
        base = self._base()
        res = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest.model_validate(base)
        )
        valid = res.nic_schema_payload
        self.assertEqual(validate_nic_einvoice_v1_1_payload(valid), [])

        def errors_for(mutator) -> str:
            mutated = copy.deepcopy(valid)
            mutator(mutated)
            return " | ".join(validate_nic_einvoice_v1_1_payload(mutated))

        errs = errors_for(lambda p: p["ItemList"][0].__setitem__("AssAmt", "150000"))
        self.assertIn("unquoted JSON number", errs)
        errs = errors_for(lambda p: p["ValDtls"].__setitem__("TotInvVal", "157500"))
        self.assertIn("unquoted JSON number", errs)
        errs = errors_for(lambda p: p["TranDtls"].__setitem__("SupTyp", "STF"))
        self.assertIn("SupTyp", errs)
        errs = errors_for(lambda p: p["SellerDtls"].__setitem__("Pin", 999999))
        self.assertIn("999999", errs)
        errs = errors_for(lambda p: p["BuyerDtls"].__setitem__("Pin", 999999))
        self.assertIn("999999", errs)
        errs = errors_for(lambda p: p["SellerDtls"].__setitem__("LglNm", "AB"))
        self.assertIn("LglNm", errs)
        errs = errors_for(lambda p: p["BuyerDtls"].__setitem__("LglNm", "X"))
        self.assertIn("LglNm", errs)
        errs = errors_for(lambda p: p["SellerDtls"].pop("Addr1"))
        self.assertIn("Addr1", errs)
        errs = errors_for(lambda p: p["BuyerDtls"].pop("Addr1"))
        self.assertIn("Addr1", errs)
        errs = errors_for(lambda p: p.__setitem__("Irn", "FAKE"))
        self.assertIn("'Irn'", errs)
        errs = errors_for(lambda p: p["SellerDtls"].__setitem__("Stcd", "29"))
        self.assertIn("Stcd", errs)
        errs = errors_for(lambda p: p["BuyerDtls"].__setitem__("Stcd", "27"))
        self.assertIn("Stcd", errs)


class TestMarketplaceImportCSVApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)

    def _post(self, payload: dict):
        return self.client.post("/api/v1/multichannel/import-csv", json=payload)

    def test_amazon_mtr_and_settlement_clean_200(self) -> None:
        mtr_csv, settlement_tsv = _clean_amazon_mtr_and_settlement()
        resp = self._post(
            {
                "channel": "amazon_in",
                "tax_report_csv": mtr_csv,
                "settlement_csv": settlement_tsv,
                "brand_name": "Lemon Apparel Studio Pvt. Ltd.",
                "return_period": "042026",
                "recon_date": "2026-04-30",
                "aato_inr": "65000000.00",
                "registered_state_gstins": {
                    "MH": "27AABCL1234C1Z4",
                    "KA": "29AABCL1234C1Z0",
                },
            }
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["safe_end_state"], "auto_verified")
        self.assertTrue(body["reconciliation"]["books_balanced"])
        self.assertEqual(body["rows_parsed"], 1)
        self.assertEqual(len(body["lines_generated"]), 1)

    def test_flipkart_sales_and_settlement_clean_200(self) -> None:
        sales_csv, settlement_csv = _flipkart_clean_dataset()
        resp = self._post(
            {
                "channel": "flipkart",
                "tax_report_csv": sales_csv,
                "settlement_csv": settlement_csv,
                "brand_name": "Lemon Apparel Studio Pvt. Ltd.",
                "return_period": "042026",
                "recon_date": "2026-04-30",
                "aato_inr": "65000000.00",
                "registered_state_gstins": {
                    "MH": "27AABCL1234C1Z4",
                    "KA": "29AABCL1234C1Z0",
                },
            }
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["safe_end_state"], "auto_verified")
        self.assertTrue(body["reconciliation"]["books_balanced"])
        self.assertEqual(len(body["lines_generated"]), 2)

    def test_stale_tcs_returns_422_needs_review(self) -> None:
        records = [
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Order ID": "OD-STALE",
                "Order Item ID": "OD-STALE-1",
                "Buyer Invoice ID (Invoice Number)": "INV-STALE",
                "Buyer Invoice Date": "01-04-2026",
                "Event Type": "Sale",
                "Event Sub Type": "Sale",
                "SKU": "SKU-A",
                "HSN Code (HSN/SAC)": "610910",
                "Item Quantity": "1",
                "Order Shipped From State": "MH",
                "Customer's Delivery State": "KA",
                "Final Invoice Amount (Buyer Invoice Amount)": "105000.00",
                "Taxable Value (Final Invoice Amount -Taxes)": "100000.00",
                "IGST Amount (Rs.)": "5000.00",
                "TCS IGST Amount (Rs.)": "1000.00",
                "Marketplace Fee": "0",
                "Taxes on Marketplace Fee (GST)": "0",
                "Bank Settlement Value (Settlement)": "104000.00",
            }
        ]
        settlement_csv = _records_to_csv(
            _FK_SETTLEMENT_HEADER,
            [
                {
                    "NEFT ID": "NEFT-STALE",
                    "Payment Date": "02-04-2026",
                    "Order ID": "OD-STALE",
                    "Order Item ID": "OD-STALE-1",
                    "Order Item Value": "100000.00",
                    "Marketplace Fee": "0",
                    "Taxes on Marketplace Fee": "0",
                    "TDS 194O": "0",
                    "TCS": "1000.00",
                    "Bank Settlement Value": "104000.00",
                }
            ],
        )
        resp = self._post(
            {
                "channel": "flipkart",
                "tax_report_csv": _records_to_csv(_FK_SALES_HEADER, records),
                "settlement_csv": settlement_csv,
                "return_period": "042026",
                "recon_date": "2026-04-30",
                "registered_state_gstins": {"MH": "27AABCL1234C1Z4"},
            }
        )
        self.assertEqual(resp.status_code, 422, resp.text)
        body = resp.json()
        self.assertEqual(body["status"], "review_draft")
        self.assertEqual(body["safe_end_state"], "needs_review")
        codes = {ex["code"] for ex in body["result"]["exceptions"]}
        self.assertIn("ECO_TCS_RATE_OR_AMOUNT_MISMATCH", codes)

    def test_bad_csv_date_returns_422_hard_block(self) -> None:
        mtr_csv = _records_to_csv(
            _AMZ_MTR_HEADER,
            [
                {
                    "Seller GSTIN": "27AABCL1234C1Z4",
                    "Invoice Number": "INV-BAD-DATE",
                    "Invoice Date": "12/31/2026",
                    "Transaction Type": "Shipment",
                    "Order ID": "AMZ-BAD-DATE",
                    "Invoice Amount": "10500.00",
                    "Tax Exclusive Gross": "10000.00",
                    "Total Tax Amount": "500.00",
                    "IGST Tax": "500.00",
                }
            ],
        )
        resp = self._post(
            {
                "channel": "amazon_in",
                "tax_report_csv": mtr_csv,
                "return_period": "042026",
                "recon_date": "2026-04-30",
            }
        )
        self.assertEqual(resp.status_code, 422, resp.text)
        body = resp.json()
        self.assertEqual(body["status"], "review_draft")
        self.assertEqual(body["safe_end_state"], "hard_integrity_block")
        codes = {ex["code"] for ex in body["result"]["exceptions"]}
        self.assertIn("INVALID_MARKETPLACE_ROW_DATE", codes)

    def test_header_only_empty_csv_returns_422_empty_marketplace_csv_data(self) -> None:
        resp = self._post(
            {
                "channel": "amazon_in",
                "tax_report_csv": _csv_text(
                    [["Invoice Date", "Taxable Value", "Order ID"]]
                ),
                "return_period": "042026",
                "recon_date": "2026-04-30",
            }
        )
        self.assertEqual(resp.status_code, 422, resp.text)
        body = resp.json()
        self.assertEqual(body["status"], "review_draft")
        self.assertEqual(body["safe_end_state"], "needs_review")
        codes = {ex["code"] for ex in body["result"]["exceptions"]}
        self.assertIn("EMPTY_MARKETPLACE_CSV_DATA", codes)

    def test_unsupported_channel_returns_422(self) -> None:
        resp = self._post(
            {
                "channel": "myntra",
                "tax_report_csv": "Invoice Date,Taxable Value,Order ID\n01/04/2026,100,OD1\n",
                "return_period": "042026",
                "recon_date": "2026-04-30",
            }
        )
        self.assertEqual(resp.status_code, 422, resp.text)
        body = resp.json()
        codes = {ex["code"] for ex in body["result"]["exceptions"]}
        self.assertIn("UNSUPPORTED_MARKETPLACE_CSV_CHANNEL", codes)


if __name__ == "__main__":
    unittest.main()
