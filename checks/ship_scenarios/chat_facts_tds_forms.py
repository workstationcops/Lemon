"""Ship-readiness acceptance scenario: current chat tax facts, real GST to pay & TDS forms by date."""

from __future__ import annotations

import csv
import io
import os
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.ai.fx_rates import FxRateQuote
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.reconcile_sales import reconcile_d2c_sales
from src.engine.tds import calculate_tds
from src.export.tds_register import export_form_144_csv
from src.schema import (
    EntityType,
    MetaTDSVendorKind,
    PaymentMode,
    RazorpaySettlement,
    ShipmentStatus,
    ShopifyOrder,
    ShopifyOrderLine,
    ShiprocketShipment,
    TDSDeducteeType,
    TDSRegisterCreateRequest,
    TDSCheckRequest,
    TDSSection,
)

ZERO = Decimal("0.00")


def _offline_env() -> dict[str, str]:
    return {
        "LEMON_OFFLINE_MODE": "1",
        "GEMINI_API_KEY": "",
        "GOOGLE_API_KEY": "",
    }


def _seed_sales_500(store: WorkspaceStore) -> None:
    recon_date = date(2026, 12, 14)
    orders = []
    shipments = []
    settlements = []
    for idx in range(1, 11):
        oid = f"#CF-{idx:02d}"
        orders.append(
            ShopifyOrder(
                order_id=oid,
                order_date=date(2026, 12, 4),
                order_date_valid=True,
                financial_status="paid",
                fulfillment_status="fulfilled",
                payment_mode=PaymentMode.PREPAID,
                buyer_name=f"Buyer {idx}",
                buyer_state="MH",
                subtotal=Decimal("1000.00"),
                shipping=ZERO,
                discount_amount=ZERO,
                taxes=Decimal("50.00"),
                total=Decimal("1050.00"),
                currency="INR",
                lines=(
                    ShopifyOrderLine(
                        title="Cotton Tee",
                        quantity=Decimal("1.00"),
                        unit_price=Decimal("1050.00"),
                    ),
                ),
            )
        )
        shipments.append(
            ShiprocketShipment(
                order_id=oid,
                awb=f"AWBCF{idx:02d}",
                courier_name="Delhivery",
                status=ShipmentStatus.DELIVERED,
                payment_mode=PaymentMode.PREPAID,
                order_amount=Decimal("1050.00"),
                cod_amount=ZERO,
                cod_remitted_amount=ZERO,
                forward_freight=ZERO,
                rto_freight=ZERO,
                weight_discrepancy_charge=ZERO,
                dispatch_date=date(2026, 12, 4),
            )
        )
        settlements.append(
            RazorpaySettlement(
                entity_id=f"pay_CF_{idx:02d}",
                order_id=oid,
                transaction_type="payment",
                gross_amount=Decimal("1050.00"),
                gateway_fee=ZERO,
                gateway_tax=ZERO,
                net_credit=Decimal("1050.00"),
                settlement_utr=f"UTRCF{idx:02d}",
                settlement_date=date(2026, 12, 10),
            )
        )
    summary = reconcile_d2c_sales(
        orders=orders,
        shipments=shipments,
        settlements=settlements,
        seller_state="MH",
        recon_date=recon_date,
    )
    store.save_sales_recon(
        summary,
        seller_state="MH",
        recon_date=recon_date,
        return_period="122026",
    )


def _scenario_chat_facts_tds_forms() -> ScenarioOutcome:
    scenario_id = "CHAT-FACTS-TDS-FORMS"
    title = "Chat states current tax rules, real GST to pay & Form 144 for non-resident TDS"
    metrics: dict[str, str] = {}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "chat_facts_ship.db")
            set_workspace_store(store)
            try:
                with patch.dict(os.environ, _offline_env()):
                    client = TestClient(app)
                    r_prof = client.post(
                        "/api/v1/workspace/profile",
                        json={
                            "brand_name": "Kora Botanics Pvt Ltd",
                            "brand_gstin": "27AABCL1234C1Z4",
                            "brand_state": "MH",
                            "entity_type": "private_limited",
                            "prior_fy_turnover_inr": "15000000.00",
                        },
                    )
                    _seed_sales_500(store)
                    live_quote = FxRateQuote(
                        rate=Decimal("92.20"),
                        requested_date=date(2026, 12, 23),
                        effective_date=date(2026, 12, 23),
                        source_label="ECB Daily Reference Rate (Rule 34(2) GAAP)",
                        is_live_reference=True,
                    )
                    with patch(
                        "src.api.routers.founder.lookup_usd_inr_rate",
                        return_value=live_quote,
                    ):
                        r_usd = client.post(
                            "/api/v1/founder/assist",
                            json={"question": "I paid a $39 Shopify bill"},
                        )
                    r_gst = client.post(
                        "/api/v1/founder/assist",
                        json={"question": "how much GST do I owe for December?"},
                    )
                    r_rent = client.post(
                        "/api/v1/founder/assist",
                        json={"question": "What is TDS on office rent?"},
                    )

                usd_body = r_usd.json()
                gst_body = r_gst.json()
                rent_reply = r_rent.json().get("reply", "")
                usd_ok = (
                    r_usd.status_code == 200
                    and "3,595.80" in usd_body.get("reply", "")
                    and "647.24" in usd_body.get("reply", "")
                    and usd_body.get("card_data", {}).get("fx_is_live") is True
                    and "Table 4(A)(2)" in usd_body.get("ca_details", "")
                )
                gst_ok = (
                    r_prof.status_code == 200
                    and r_gst.status_code == 200
                    and gst_body.get("mode") == "deterministic_gst_to_pay"
                    and "December 2026" in gst_body.get("reply", "").splitlines()[0]
                    and "500.00" in gst_body.get("reply", "").splitlines()[0]
                    and "- GST on your sales: Rs 500.00" in gst_body.get("reply", "")
                )
                rent_ok = (
                    "50,000" in rent_reply
                    and "Form 140" in rent_reply
                    and "393" in rent_reply
                    and "2,40,000" not in rent_reply
                )

                post_195 = calculate_tds(
                    TDSCheckRequest(
                        entity_type=EntityType.PRIVATE_LIMITED,
                        prior_fy_turnover_inr=Decimal("15000000.00"),
                        vendor_kind=MetaTDSVendorKind.FOREIGN_SAAS,
                        vendor_name="Foreign SaaS Ltd",
                        section=TDSSection.SEC_195,
                        invoice_taxable_inr=Decimal("100000.00"),
                        invoice_date=date(2026, 4, 1),
                        sec_195_treaty_rate=Decimal("0.10"),
                        dtaa_country="Ireland",
                        has_trc_and_form10f=True,
                    )
                )
                store.record_tds_entry(
                    TDSRegisterCreateRequest(
                        section=TDSSection.SEC_194C,
                        vendor_name="Resident Vendor",
                        vendor_pan="AABCP1234C",
                        deductee_type=TDSDeducteeType.COMPANY,
                        invoice_no="R-144-1",
                        invoice_date=date(2026, 12, 14),
                        invoice_taxable_inr=Decimal("50000.00"),
                    )
                )
                store.record_tds_entry(
                    TDSRegisterCreateRequest(
                        section=TDSSection.SEC_195,
                        vendor_name="Non Resident Ltd",
                        deductee_type=TDSDeducteeType.FOREIGN_NON_RESIDENT,
                        invoice_no="NR-144-1",
                        invoice_date=date(2026, 12, 17),
                        invoice_taxable_inr=Decimal("100000.00"),
                        sec_195_treaty_rate=Decimal("0.10"),
                        dtaa_country="Ireland",
                        has_trc_and_form10f=True,
                    )
                )
                entries = store.list_tds_entries(financial_year="2026-27")
                csv_144 = export_form_144_csv(entries)
                rows_144 = list(csv.DictReader(io.StringIO(csv_144)))
                tds_ok = (
                    post_195.applicable_form == "Form 144"
                    and "Form 144 (earlier Form 27Q)" in post_195.plain_english_summary
                    and "Table 4(A)(2)" in post_195.plain_english_summary
                    and len(rows_144) == 1
                    and rows_144[0]["deductee_name"] == "Non Resident Ltd"
                    and rows_144[0]["applicable_form"] == "Form 144"
                )
                passed = usd_ok and gst_ok and rent_ok and tds_ok
                metrics = {
                    "usd_live_fx_ok": str(usd_ok),
                    "gst_to_pay_ok": str(gst_ok),
                    "rent_rule_ok": str(rent_ok),
                    "tds_form_144_ok": str(tds_ok),
                }
            finally:
                set_workspace_store(None)
    except Exception as exc:
        return ScenarioOutcome(
            feature_id="F13",
            scenario_id=scenario_id,
            title=title,
            passed=False,
            safe_end_state="hard_integrity_block",
            books_balanced=False,
            metrics={"error": f"{type(exc).__name__}: {exc}"},
            alerts=(f"Scenario crashed: {type(exc).__name__}: {exc}",),
            detail=f"Chat facts/TDS forms scenario crashed: {type(exc).__name__}: {exc}",
        )
    return ScenarioOutcome(
        feature_id="F13",
        scenario_id=scenario_id,
        title=title,
        passed=passed,
        safe_end_state="auto_verified" if passed else "needs_review",
        books_balanced=True,
        metrics=metrics,
        alerts=(),
        detail=(
            "Verified live-rate USD RCM example, deterministic GST-to-pay amount for December "
            "2026, current rent TDS rules, and Form 144 export for post-April-2026 non-resident TDS."
            if passed
            else "One or more chat tax fact or TDS form-by-date assertions failed."
        ),
    )


SCENARIOS = [
    ("F13", _scenario_chat_facts_tds_forms),
]
