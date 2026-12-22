"""Ship-readiness acceptance scenarios for strict sales files, countries and matching."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.api.main import app

_SHOPIFY_HEADER = (
    "Name,Created at,Financial Status,Fulfillment Status,Payment Method,"
    "Shipping Province,Shipping Country,Subtotal,Shipping,Discount Amount,Taxes,Total,"
    "Payment References,Lineitem quantity,Lineitem name,Lineitem price,Lineitem sku"
)
_SHIPROCKET_HEADER = (
    "Channel Order ID,AWB Code,Courier Company,Status,Payment Mode,Order Total,"
    "COD Amount,Remitted Amount,Remittance UTR,Remittance Date,Forward Freight,"
    "RTO Freight,Weight Discrepancy,Shipped Date,RTO Delivered Date"
)
_RAZORPAY_HEADER = (
    "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at"
)


def _csv(header: str, rows: list[str]) -> str:
    return header + "\n" + "\n".join(rows) + "\n"


def _post_sales(
    client: TestClient,
    *,
    shopify_csv: str,
    shiprocket_csv: str = "",
    razorpay_csv: str = "",
) -> Any:
    return client.post(
        "/api/v1/reconcile/sales",
        json={
            "seller_state": "MH",
            "shopify_csv": shopify_csv,
            "shiprocket_csv": shiprocket_csv,
            "razorpay_csv": razorpay_csv,
            "recon_date": "2026-12-31",
        },
    )


def scenario_real_razorpay_files_match() -> ScenarioOutcome:
    """Cases 1, 3 and 13: real files match by reference, normalise fees and accept semicolons."""
    client = TestClient(app)
    ref_shopify = _csv(
        _SHOPIFY_HEADER,
        [
            "#1001,2026-12-05 10:00:00 +0530,paid,fulfilled,Razorpay,MH,IN,"
            "1050.00,0.00,0.00,50.00,1050.00,rAb12Cd34.1,1,Cotton Tee,1050.00,TEE-1",
            "#1002,2026-12-06 10:00:00 +0530,paid,fulfilled,Razorpay,MH,IN,"
            "2100.00,0.00,0.00,100.00,2100.00,rXy98Zt76.1,1,Cotton Tee,2100.00,TEE-1",
        ],
    )
    ref_shiprocket = _csv(
        _SHIPROCKET_HEADER,
        [
            "#1001,AWB1001,Delhivery,Delivered,Prepaid,1050.00,0.00,0.00,,,,0.00,0.00,2026-12-05,",
            "#1002,AWB1002,Delhivery,Delivered,Prepaid,2100.00,0.00,0.00,,,,0.00,0.00,2026-12-06,",
        ],
    )
    ref_razorpay = _csv(
        _RAZORPAY_HEADER,
        [
            "pay_ref_1,rAb12Cd34.1,payment,1050.00,0.00,0.00,1050.00,0.00,UTR_R1,2026-12-06",
            "pay_ref_2,rXy98Zt76.1,payment,2100.00,0.00,0.00,2100.00,0.00,UTR_R2,2026-12-07",
        ],
    )
    ref_resp = _post_sales(
        client,
        shopify_csv=ref_shopify,
        shiprocket_csv=ref_shiprocket,
        razorpay_csv=ref_razorpay,
    )
    ref_body = ref_resp.json()

    fee_shopify = _csv(
        _SHOPIFY_HEADER,
        [
            "#5001,2026-12-05 10:00:00 +0530,paid,fulfilled,Razorpay,MH,IN,"
            "1050.00,0.00,0.00,50.00,1050.00,,1,Cotton Tee,1050.00,TEE-1",
        ],
    )
    fee_shiprocket = _csv(
        _SHIPROCKET_HEADER,
        [
            "#5001,AWB5001,Delhivery,Delivered,Prepaid,1050.00,0.00,0.00,,,,0.00,0.00,2026-12-05,",
        ],
    )
    fee_razorpay = _csv(
        _RAZORPAY_HEADER,
        [
            "pay_5001,#5001,payment,1050.00,24.78,3.78,1025.22,0.00,UTR_F1,2026-12-06",
        ],
    )
    fee_resp = _post_sales(
        client,
        shopify_csv=fee_shopify,
        shiprocket_csv=fee_shiprocket,
        razorpay_csv=fee_razorpay,
    )
    fee_body = fee_resp.json()

    semicolon_shopify = (
        "Name;Created at;Financial Status;Fulfillment Status;Payment Method;"
        "Shipping Province;Subtotal;Shipping;Discount Amount;Taxes;Total\n"
        "#1001;2026-12-05;paid;fulfilled;Razorpay;MH;1050.00;0.00;0.00;50.00;1050.00\n"
    )
    semicolon_shiprocket = _csv(
        _SHIPROCKET_HEADER,
        [
            "#1001,AWB1001,Delhivery,Delivered,Prepaid,1050.00,0.00,0.00,,,,0.00,0.00,2026-12-05,",
        ],
    )
    semicolon_razorpay = _csv(
        _RAZORPAY_HEADER,
        [
            "pay_1001,#1001,payment,1050.00,0.00,0.00,1050.00,0.00,UTR_S1,2026-12-06",
        ],
    )
    semicolon_resp = _post_sales(
        client,
        shopify_csv=semicolon_shopify,
        shiprocket_csv=semicolon_shiprocket,
        razorpay_csv=semicolon_razorpay,
    )
    semicolon_body = semicolon_resp.json()

    checks_ok = (
        ref_resp.status_code == 200
        and ref_body.get("safe_end_state") == "auto_verified"
        and ref_body.get("prepaid_settled_net_total") == "3150.00"
        and ref_body.get("exceptions") == []
        and fee_resp.status_code == 200
        and fee_body.get("safe_end_state") == "auto_verified"
        and fee_body.get("gateway_fees_total") == "21.00"
        and fee_body.get("gateway_gst_itc_total") == "3.78"
        and fee_body.get("prepaid_settled_net_total") == "1025.22"
        and semicolon_resp.status_code == 200
        and semicolon_body.get("total_orders") == 1
        and semicolon_body.get("safe_end_state") == "auto_verified"
    )
    return ScenarioOutcome(
        feature_id="F02",
        scenario_id="F02-SALES-REAL",
        title="Real Razorpay files match by payment reference, normalise GST-inclusive fee and accept semicolons",
        passed=checks_ok,
        safe_end_state="auto_verified" if checks_ok else "hard_integrity_block",
        books_balanced=bool(checks_ok),
        metrics={
            "ref_http": ref_resp.status_code,
            "ref_prepaid_settled_net_total": ref_body.get("prepaid_settled_net_total"),
            "fee_http": fee_resp.status_code,
            "fee_gateway_fees_total": fee_body.get("gateway_fees_total"),
            "fee_gateway_gst_itc_total": fee_body.get("gateway_gst_itc_total"),
            "fee_prepaid_settled_net_total": fee_body.get("prepaid_settled_net_total"),
            "semicolon_http": semicolon_resp.status_code,
            "semicolon_total_orders": semicolon_body.get("total_orders"),
        },
        alerts=tuple(
            ex.get("code", "")
            for ex in (ref_body.get("exceptions") or [])
            if isinstance(ex, dict)
        ),
        detail=(
            "Cases 1, 3 and 13 passed through POST /api/v1/reconcile/sales with exact totals."
            if checks_ok
            else f"Mismatch: ref={ref_resp.status_code}/{ref_body.get('safe_end_state')}, "
            f"fee={fee_resp.status_code}/{fee_body.get('gateway_fees_total')}/"
            f"{fee_body.get('prepaid_settled_net_total')}, "
            f"semicolon={semicolon_resp.status_code}/{semicolon_body.get('total_orders')}"
        ),
    )


def scenario_bad_sales_files_are_refused() -> ScenarioOutcome:
    """Cases 8-12: damaged or wrong files return 422 with precise error codes, no HTTP 500."""
    client = TestClient(app)
    header_only = _csv(_SHOPIFY_HEADER, [])
    bad_total_shopify = _csv(
        _SHOPIFY_HEADER,
        [
            "#1001,2026-12-05 10:00:00 +0530,paid,fulfilled,Razorpay,MH,IN,"
            "1050.00,0.00,0.00,50.00,abc,,1,Cotton Tee,1050.00,TEE-1",
        ],
    )
    shiprocket_only = _csv(
        _SHIPROCKET_HEADER,
        [
            "#1001,AWB1001,Delhivery,Delivered,Prepaid,1050.00,0.00,0.00,,,,0.00,0.00,2026-12-05,",
        ],
    )
    empty_resp = _post_sales(client, shopify_csv="")
    binary_resp = _post_sales(client, shopify_csv="PK\x03\x04garbage")
    wrong_resp = _post_sales(client, shopify_csv=shiprocket_only)
    header_resp = _post_sales(client, shopify_csv=header_only)
    bad_value_resp = _post_sales(client, shopify_csv=bad_total_shopify)

    empty_body = empty_resp.json()
    binary_body = binary_resp.json()
    wrong_body = wrong_resp.json()
    header_body = header_resp.json()
    bad_value_body = bad_value_resp.json()

    checks_ok = (
        empty_resp.status_code == 422
        and empty_body.get("error_code") == "EMPTY_FILE"
        and empty_body.get("status") == "review_draft"
        and empty_body.get("safe_end_state") == "hard_integrity_block"
        and binary_resp.status_code == 422
        and binary_body.get("error_code") == "NOT_A_CSV"
        and wrong_resp.status_code == 422
        and wrong_body.get("error_code") == "WRONG_FILE"
        and header_resp.status_code == 422
        and header_body.get("error_code") == "NO_ORDERS"
        and bad_value_resp.status_code == 422
        and bad_value_body.get("error_code") == "BAD_VALUE"
        and bad_value_body.get("row") == 2
        and bad_value_body.get("column") == "Total"
    )
    return ScenarioOutcome(
        feature_id="F02",
        scenario_id="F02-SALES-BAD",
        title="Damaged, empty or wrong sales files are refused with 422 and plain-English errors",
        passed=checks_ok,
        safe_end_state="hard_integrity_block" if checks_ok else "needs_review",
        books_balanced=bool(checks_ok),
        metrics={
            "empty_code": empty_body.get("error_code"),
            "binary_code": binary_body.get("error_code"),
            "wrong_code": wrong_body.get("error_code"),
            "header_only_code": header_body.get("error_code"),
            "bad_value_code": bad_value_body.get("error_code"),
            "bad_value_row": bad_value_body.get("row"),
            "bad_value_column": bad_value_body.get("column"),
        },
        alerts=tuple(
            body.get("error", "")
            for body in (empty_body, binary_body, wrong_body, header_body, bad_value_body)
            if isinstance(body.get("error"), str)
        ),
        detail=(
            "Cases 8-12 returned exact 422 error codes and row/column metadata."
            if checks_ok
            else f"Mismatch: empty={empty_resp.status_code}/{empty_body.get('error_code')}, "
            f"binary={binary_resp.status_code}/{binary_body.get('error_code')}, "
            f"wrong={wrong_resp.status_code}/{wrong_body.get('error_code')}, "
            f"header={header_resp.status_code}/{header_body.get('error_code')}, "
            f"bad={bad_value_resp.status_code}/{bad_value_body.get('error_code')}/"
            f"{bad_value_body.get('row')}/{bad_value_body.get('column')}"
        ),
    )


SCENARIOS = [
    ("F02", scenario_real_razorpay_files_match),
    ("F02", scenario_bad_sales_files_are_refused),
]
