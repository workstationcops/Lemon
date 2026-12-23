"""Books of three months, shared by the Ask Lemon month tests and the CHAT-MONTHS scenario.

Today is 17 January 2027. October and December are saved first and November last, so that
"the file saved last" and "the month to file" (December) are not the same month.

Hand-worked amounts, all clothing at 5% with a Maharashtra seller:

October 2026, Shopify
  #2001 1,050.00 (GST 50.00)   delivered, money in the bank
  #2002 2,100.00 (GST 100.00)  delivered, paid, money not in the bank
  Sales 3,150.00 with GST 150.00, 2 orders

November 2026, Shopify (saved last)
  #3001 4,200.00 (GST 200.00)  delivered, money in the bank
  #3002 1,050.00 sold with no GST charged: the missing GST is not taken out of the price until
                                          the founder answers in To-Do
  Sales 5,250.00 with GST 200.00, 2 orders

December 2026, Shopify
  #4001 1,050.00 (GST 50.00)   delivered, money in the bank
  #4002 3,150.00 (GST 150.00)  delivered, money in the bank
  #4003   525.00 (GST 25.00)   cash on delivery, delivered, cash not sent by Shiprocket
  #4004   630.00 (GST 30.00)   delivered, paid, money not in the bank
  #4005   210.00 (GST 10.00)   refunded in full
  Sales 5,565.00, refunds 210.00, after returns 5,355.00 with GST 255.00, 5 orders
  Money in the bank 1,050.00 + 3,150.00 + 210.00 (paid before the refund) = 4,410.00

December 2026, Amazon
  IN-1 1,000.00 + 25.00 + 25.00 = 1,050.00 (Maharashtra)
  IN-2 2,000.00 + 100.00 IGST   = 2,100.00 (Karnataka)
  IN-3   700.00 +  38.50 +  38.50 =   777.00  11% matches no GST rate, so it is left out
  Sales 3,150.00 with GST 150.00, 2 invoices counted of 3

GST on all December sales: 255.00 + 150.00 = 405.00

December bills
  Cotton Mill CM-DEC   4,000.00 + 100.00 + 100.00 = 4,200.00  in the GST credit file
  Local Printer LP-12    500.00 +  45.00 +  45.00 =   590.00  not in the file (90.00 held)
  Box Makers BM-1      1,000.00 +  90.00 +  90.00 = 1,180.00  total typed as 1,200.00, so it
                                                             waits for the founder
October bill
  Cotton Mill CM-OCT   2,000.00 +  50.00 +  50.00 = 2,100.00
No November bill.

December GST: 405.00 on sales, 200.00 credit, 205.00 to pay. 7 of 8 orders are in the return
(5 Shopify and 3 Amazon).
TDS: one professional fee of 60,000.00 in December, 10% = 6,000.00, due 7 January 2027.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from tests.ship_builders import (
    payment,
    razorpay_csv,
    shipment,
    shiprocket_csv,
    shopify_csv,
    shopify_order,
)
from tests.test_ship_marketplace_sales import _amazon_csv, _amazon_row
from tests.test_ship_return_rules import _gstr2b_json, _mk_gstin

BRAND_GSTIN = "27AABCL1234C1Z4"
BRAND_NAME = "Lemon Test Brand"
COTTON_GSTIN = _mk_gstin("27", "AABCF1234C")
PRINTER_GSTIN = _mk_gstin("27", "AACCP4321D")
BOXES_GSTIN = _mk_gstin("27", "AADCB9876E")
BUYER_NAME = "Meera Kulkarni"
BUYER_EMAIL = "meera.kulkarni@example.com"
BUYER_PHONE = "+919812345678"
BUYER_STREET = "14 Prabhat Road"


class BooksError(AssertionError):
    """A file or bill of the test books was not saved."""


def _post(client: Any, headers: dict[str, str], path: str, body: dict[str, Any]) -> None:
    response = client.post(path, headers=headers, json=body)
    if response.status_code not in (200, 422):
        raise BooksError(f"{path}: {response.status_code} {response.text}")


def _order(order_id: str, day: str, total: str, taxes: str, **extra: str) -> list[dict[str, str]]:
    return shopify_order(
        order_id,
        day,
        total,
        taxes,
        Billing_Name=BUYER_NAME,
        Shipping_Name=BUYER_NAME,
        Shipping_Street=BUYER_STREET,
        Shipping_Phone=BUYER_PHONE,
        Email=BUYER_EMAIL,
        **extra,
    )


def _sales(client, headers, period, recon_date, orders, shipments, payments) -> None:
    _post(
        client,
        headers,
        "/api/v1/workspace/sales/save",
        {
            "seller_state": "MH",
            "shopify_csv": shopify_csv([row for order in orders for row in order]),
            "shiprocket_csv": shiprocket_csv(shipments),
            "razorpay_csv": razorpay_csv(payments),
            "recon_date": recon_date,
            "return_period": period,
        },
    )


def save_bill(
    client,
    headers,
    *,
    bill_id: str,
    vendor_name: str,
    vendor_gstin: str,
    day: str,
    period: str,
    taxable: str,
    tax_half: str,
    total: str,
    approved: bool = True,
    hsn: str = "520811",
) -> None:
    _post(
        client,
        headers,
        "/api/v1/workspace/bills/save",
        {
            "draft": {
                "bill_id": bill_id,
                "source": "pdf_digital",
                "vendor_name": vendor_name,
                "vendor_gstin": vendor_gstin,
                "invoice_no": bill_id,
                "invoice_date": day,
                "hsn_or_sac": hsn,
                "description": "Supplies",
                "taxable_value": taxable,
                "cgst": tax_half,
                "sgst": tax_half,
                "igst": "0.00",
                "total_amount": total,
                "confidence": "0.98",
                "founder_approved": approved,
            },
            "booking_date": day,
            "return_period": period,
        },
    )


def save_profile(client, headers) -> None:
    _post(
        client,
        headers,
        "/api/v1/workspace/profile",
        {
            "brand_name": BRAND_NAME,
            "brand_gstin": BRAND_GSTIN,
            "brand_state": "MH",
            "entity_type": "private_limited",
            "prior_fy_turnover_inr": "15000000.00",
        },
    )


def save_books(
    client,
    headers,
    *,
    october_fee: tuple[str, str] = ("0.00", "0.00"),
    more_amazon_rows: tuple[dict[str, str], ...] = (),
) -> None:
    """Save the books of the module text through the app's own screens.

    ``october_fee`` is (fee, GST on it) that Razorpay took from the #2001 payment;
    ``more_amazon_rows`` are added to the December Amazon file.
    """
    fee, fee_gst = october_fee
    save_profile(client, headers)
    _sales(
        client,
        headers,
        "102026",
        "2026-10-31",
        [
            _order("#2001", "2026-10-05", "1050.00", "50.00"),
            _order("#2002", "2026-10-10", "2100.00", "100.00"),
        ],
        [
            shipment("#2001", "1050.00", shipped="2026-10-06"),
            shipment("#2002", "2100.00", shipped="2026-10-11"),
        ],
        [
            payment(
                "#2001", "1050.00", settled_at="2026-10-09", fee=fee, tax=fee_gst,
                credit=str(Decimal("1050.00") - Decimal(fee) - Decimal(fee_gst)),
            )
        ],
    )
    _sales(
        client,
        headers,
        "122026",
        "2026-12-31",
        [
            _order("#4001", "2026-12-05", "1050.00", "50.00"),
            _order("#4002", "2026-12-07", "3150.00", "150.00"),
            _order(
                "#4003",
                "2026-12-09",
                "525.00",
                "25.00",
                method="Cash on Delivery (COD)",
                status="pending",
            ),
            _order("#4004", "2026-12-11", "630.00", "30.00"),
            _order(
                "#4005",
                "2026-12-13",
                "210.00",
                "10.00",
                status="refunded",
                Refunded_Amount="210.00",
            ),
        ],
        [
            shipment("#4001", "1050.00"),
            shipment("#4002", "3150.00"),
            shipment("#4003", "525.00", mode="COD", cod="525.00"),
            shipment("#4004", "630.00"),
            shipment("#4005", "210.00"),
        ],
        [
            payment("#4001", "1050.00", settled_at="2026-12-09"),
            payment("#4002", "3150.00", settled_at="2026-12-10"),
            payment("#4005", "210.00", settled_at="2026-12-16"),
        ],
    )
    _sales(
        client,
        headers,
        "112026",
        "2026-11-30",
        [
            _order("#3001", "2026-11-07", "4200.00", "200.00"),
            _order("#3002", "2026-11-08", "1050.00", "0.00"),
        ],
        [
            shipment("#3001", "4200.00", shipped="2026-11-08"),
            shipment("#3002", "1050.00", shipped="2026-11-09"),
        ],
        [
            payment("#3001", "4200.00", settled_at="2026-11-12"),
            payment("#3002", "1050.00", settled_at="2026-11-12"),
        ],
    )
    save_bill(
        client, headers, bill_id="CM-OCT", vendor_name="Cotton Mill Pvt Ltd",
        vendor_gstin=COTTON_GSTIN, day="2026-10-04", period="102026",
        taxable="2000.00", tax_half="50.00", total="2100.00",
    )
    save_bill(
        client, headers, bill_id="CM-DEC", vendor_name="Cotton Mill Pvt Ltd",
        vendor_gstin=COTTON_GSTIN, day="2026-12-03", period="122026",
        taxable="4000.00", tax_half="100.00", total="4200.00",
    )
    save_bill(
        client, headers, bill_id="LP-12", vendor_name="Local Printer Works",
        vendor_gstin=PRINTER_GSTIN, day="2026-12-04", period="122026",
        taxable="500.00", tax_half="45.00", total="590.00", hsn="998912",
    )
    save_bill(
        client, headers, bill_id="BM-1", vendor_name="Box Makers",
        vendor_gstin=BOXES_GSTIN, day="2026-12-06", period="122026",
        taxable="1000.00", tax_half="90.00", total="1200.00", approved=False, hsn="481910",
    )
    _post(
        client,
        headers,
        "/api/v1/workspace/gstr2b/save",
        {
            "brand_state": "MH",
            "brand_gstin": BRAND_GSTIN,
            "gstr2b_json": _gstr2b_json(
                [
                    {
                        "ctin": COTTON_GSTIN,
                        "trdnm": "Cotton Mill Pvt Ltd",
                        "inum": "CM-DEC",
                        "dt": "03-12-2026",
                        "txval": "4000.00",
                        "cgst": "100.00",
                        "sgst": "100.00",
                    }
                ],
                period="122026",
            ),
        },
    )
    _post(
        client,
        headers,
        "/api/v1/multichannel/import-csv",
        {
            "channel": "amazon_in",
            "tax_report_csv": _amazon_csv(
                [
                    _amazon_row(invoice="IN-1", invoice_date="2026-12-14"),
                    _amazon_row(
                        invoice="IN-2", invoice_date="2026-12-15", taxable="2000.00",
                        cgst="0.00", sgst="0.00", igst="100.00", ship_to="KA",
                    ),
                    _amazon_row(
                        invoice="IN-3", invoice_date="2026-12-16", taxable="700.00",
                        cgst="38.50", sgst="38.50",
                    ),
                    *more_amazon_rows,
                ]
            ),
            "settlement_csv": "",
            "brand_name": BRAND_NAME,
            "recon_date": "2027-01-05",
        },
    )
    _post(
        client,
        headers,
        "/api/v1/tds/register/entries",
        {
            "section": "194J_PROF",
            "vendor_name": "Designer Studio",
            "vendor_pan": "AAAPD1234F",
            "deductee_type": "individual_huf",
            "invoice_no": "DS-7",
            "invoice_date": "2026-12-08",
            "invoice_taxable_inr": "60000.00",
        },
    )
