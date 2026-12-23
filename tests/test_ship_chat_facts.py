"""Sprint chat/TDS facts: current tax rules, real GST to pay, and TDS forms by date."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import tempfile
import unittest
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.ai.founder_chat import (
    _build_snapshot_payload,
    _extract_rupee_amounts,
    answer_founder_question,
    format_inr,
)
from src.ai.fx_rates import FxRateQuote
from src.ai.gateway import AIGateway, AIGatewayResponse
from src.ai.intent_decisions import FounderIntentRoute
from src.api.main import app, set_workspace_store
from src.api.routers.founder import (
    asked_return_period,
    is_gst_payable_question,
)
from src.db.store import WorkspaceStore
from src.engine.browser_playbooks import (
    build_portal_session_plan,
    list_portal_playbooks,
)
from src.engine.compliance_schemes import (
    build_compliance_calendar,
    evaluate_regulatory_alerts,
    extract_workspace_signals,
    load_sample_compliance_profile,
)
from src.engine.reconcile_sales import reconcile_d2c_sales
from src.engine.roc_dataroom import (
    build_ca_cs_data_room_handoff,
    load_sample_roc_bundle,
)
from src.engine.tds import calculate_tds
from src.export.tds_register import build_tds_register_export
from src.schema import (
    BrowserPortalType,
    BrowserSessionStartRequest,
    CACSHandoffRequest,
    ComplianceProfileRequest,
    EntityType,
    MetaTDSVendorKind,
    PaymentMode,
    PurchaseBillDraft,
    WorkspaceGSTR2BSnapshot,
    RazorpaySettlement,
    SafeEndState,
    ShipmentStatus,
    ShopifyOrder,
    ShopifyOrderLine,
    ShiprocketShipment,
    TDSDeducteeType,
    TDSRegisterCreateRequest,
    TDSCheckRequest,
    TDSSection,
)
from src.schemas.tds import tds_statutory_regime_fields

ZERO = Decimal("0.00")
ONE = Decimal("1.00")
BRAND_GSTIN = "27AABCL1234C1Z4"
VENDOR_GSTIN = "27AABCP3322K1ZI"


def _offline_env() -> dict[str, str]:
    return {
        "LEMON_OFFLINE_MODE": "1",
        "GEMINI_API_KEY": "",
        "GOOGLE_API_KEY": "",
    }


def _fx_quote(rate: str, *, live: bool) -> FxRateQuote:
    return FxRateQuote(
        rate=Decimal(rate),
        requested_date=date(2026, 12, 23),
        effective_date=date(2026, 12, 23),
        source_label="ECB Daily Reference Rate" if live else "Offline fallback",
        is_live_reference=live,
    )


def _save_profile(client: TestClient) -> None:
    r = client.post(
        "/api/v1/workspace/profile",
        json={
            "brand_name": "Kora Botanics Pvt Ltd",
            "brand_gstin": BRAND_GSTIN,
            "brand_state": "MH",
            "entity_type": "private_limited",
            "prior_fy_turnover_inr": "15000000.00",
        },
    )
    if r.status_code != 200:
        raise AssertionError(r.text)


def _seed_sales_500_gst(store: WorkspaceStore) -> None:
    """10 prepaid orders at Rs 1,050 each => Rs 10,500 incl GST / Rs 500 GST."""
    recon_date = date(2026, 12, 14)
    orders = []
    shipments = []
    settlements = []
    for idx in range(1, 11):
        oid = f"#SF-{idx:02d}"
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
                        quantity=ONE,
                        unit_price=Decimal("1050.00"),
                    ),
                ),
            )
        )
        shipments.append(
            ShiprocketShipment(
                order_id=oid,
                awb=f"AWBSF{idx:02d}",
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
                entity_id=f"pay_SF_{idx:02d}",
                order_id=oid,
                transaction_type="payment",
                gross_amount=Decimal("1050.00"),
                gateway_fee=ZERO,
                gateway_tax=ZERO,
                net_credit=Decimal("1050.00"),
                settlement_utr=f"UTRSF{idx:02d}",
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


def _save_credit_bill_and_gstr2b(client: TestClient, store: WorkspaceStore) -> None:
    draft = PurchaseBillDraft(
        bill_id="BILL-CREDIT-200",
        vendor_name="Supplier Pvt Ltd",
        vendor_gstin=VENDOR_GSTIN,
        invoice_no="SUP/200",
        invoice_date=date(2026, 12, 5),
        hsn_or_sac="6109",
        description="Cotton fabric",
        taxable_value=Decimal("2000.00"),
        cgst=Decimal("100.00"),
        sgst=Decimal("100.00"),
        total_amount=Decimal("2200.00"),
        founder_approved=True,
    )
    res, _ = store.save_purchase_bill(draft)
    if res.safe_end_state.value != "auto_verified":
        raise AssertionError(f"credit bill not verified: {res.safe_end_state} {res.exceptions}")
    raw_2b = json.dumps(
        {
            "data": {
                "gstin": BRAND_GSTIN,
                "rtnprd": "122026",
                "docdata": {
                    "b2b": [
                        {
                            "ctin": VENDOR_GSTIN,
                            "trdnm": "Supplier Pvt Ltd",
                            "inv": [
                                {
                                    "inum": "SUP/200",
                                    "dt": "05-12-2026",
                                    "val": 2200.00,
                                    "pos": "27",
                                    "rev": "N",
                                    "itcavl": "Y",
                                    "items": [
                                        {
                                            "num": 1,
                                            "rt": 18,
                                            "txval": 2000.00,
                                            "igst": 0,
                                            "cgst": 100.00,
                                            "sgst": 100.00,
                                            "cess": 0,
                                        }
                                    ],
                                    "txval": 2000.00,
                                    "igst": 0,
                                    "cgst": 100.00,
                                    "sgst": 100.00,
                                    "cess": 0,
                                }
                            ],
                        }
                    ]
                },
            }
        }
    )
    r_2b = client.post(
        "/api/v1/workspace/gstr2b/save",
        json={
            "brand_state": "MH",
            "brand_gstin": BRAND_GSTIN,
            "gstr2b_json": raw_2b,
        },
    )
    if r_2b.status_code != 200:
        raise AssertionError(r_2b.text)


def _save_foreign_rcm_702(store: WorkspaceStore) -> None:
    draft = PurchaseBillDraft(
        bill_id="BILL-FX-702",
        vendor_name="Foreign SaaS Ltd",
        vendor_gstin="",
        invoice_no="FX/702",
        invoice_date=date(2026, 12, 6),
        description="Software subscription",
        currency="USD",
        usd_amount=Decimal("39.00"),
        fx_rate=Decimal("100.00"),
        taxable_value=Decimal("3900.00"),
        igst=Decimal("702.00"),
        total_amount=Decimal("3900.00"),
        founder_approved=True,
    )
    res, _ = store.save_purchase_bill(draft)
    if res.safe_end_state.value != "auto_verified":
        raise AssertionError(f"foreign bill not verified: {res.safe_end_state} {res.exceptions}")
    if res.rcm_igst_payable != Decimal("702.00"):
        raise AssertionError(f"unexpected RCM IGST: {res.rcm_igst_payable}")


setUpModule = hold_december_2026


class TestShipChatFacts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "ship_chat_facts.db")
        set_workspace_store(self.store)
        self._env = patch.dict(os.environ, _offline_env())
        self._env.start()
        self.client = TestClient(app)
        _save_profile(self.client)

    def tearDown(self) -> None:
        self._env.stop()
        set_workspace_store(None)
        self._tmp.cleanup()

    def _ask(self, question: str) -> dict:
        resp = self.client.post("/api/v1/founder/assist", json={"question": question})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def test_01_tds_rent_current_rule(self) -> None:
        reply = self._ask("What is TDS on office rent?")["reply"]
        for token in ("50,000", "10%", "Form 140", "393", "7th", "30 April", "20%"):
            self.assertIn(token, reply)
        self.assertNotIn("2,40,000", reply)
        self.assertNotIn("26Q", reply)

    def test_02_tds_rent_above_limit_monthly(self) -> None:
        reply = self._ask("TDS on rent of Rs 60000 per month")["reply"]
        self.assertIn("6,000.00", reply)
        self.assertNotIn("7,20,000", reply)
        self.assertNotIn("annual", reply.lower())

    def test_03_tds_rent_at_or_below_limit(self) -> None:
        reply = self._ask("TDS on rent of Rs 40000")["reply"]
        self.assertIn("no TDS", reply)
        self.assertIn("Rs 40,000.00", reply)

    def test_04_lawyer_reverse_charge_and_gst_number(self) -> None:
        reply = self._ask(
            "My lawyer sent a bill for Rs 50,000 without GST. What do I do?"
        )["reply"]
        self.assertIn("9,000.00", reply)
        self.assertIn("whether or not the lawyer has a GST number", reply)
        self.assertIn("Table 4(A)(3)", reply)
        self.assertIn("Section 393, earlier 194J", reply)
        self.assertNotIn("unregistered individual advocate", reply)

    def test_05_composition_marketplaces_allowed_in_state(self) -> None:
        reply = self._ask("Should my brand take the composition scheme?")["reply"]
        self.assertIn("inside your own state", reply)
        self.assertIn("Amazon or Flipkart", reply)
        self.assertNotIn("e-commerce operators", reply)
        self.assertIsNone(
            re.search(
                r"cannot.{0,80}(marketplace|amazon|flipkart|e-commerce)",
                reply,
                re.IGNORECASE,
            )
        )

    def test_06_gstin_check_same_honest_wording_for_valid_checksum(self) -> None:
        fake = self._ask("Is 27AABCF1234C1ZA a valid GST number?")["reply"]
        real = self._ask("Is 27AABCL1234C1Z4 a valid GST number?")["reply"]
        self.assertIn("GSTIN format looks right", fake)
        self.assertIn("check gst.gov.in", fake)
        self.assertNotIn("NOT a valid GSTIN", fake)
        self.assertEqual(
            fake.replace("27AABCF1234C1ZA", "GSTIN"),
            real.replace("27AABCL1234C1Z4", "GSTIN"),
        )

    def test_07_usd_shortcut_uses_live_rate_and_4a2(self) -> None:
        with patch(
            "src.api.routers.founder.lookup_usd_inr_rate",
            return_value=_fx_quote("92.20", live=True),
        ):
            body = self._ask("I paid a $39 Shopify bill")
        reply = body["reply"]
        for token in ("$39.00", "92.20", "3,595.80", "647.24"):
            self.assertIn(token, reply)
        self.assertEqual(body["mode"], "deterministic_rcm_check")
        self.assertEqual(body["card_type"], "rcm_check")
        self.assertEqual(body["card_data"]["fx_rate"], "92.20")
        self.assertIs(body["card_data"]["fx_is_live"], True)
        self.assertIn("Table 4(A)(2)", body["ca_details"])
        self.assertNotIn("Table 4(A)(3)", body["ca_details"])

    def test_08_usd_shortcut_offline_example_rate_85(self) -> None:
        with patch(
            "src.api.routers.founder.lookup_usd_inr_rate",
            return_value=_fx_quote("85.00", live=False),
        ):
            body = self._ask("I paid a $39 Shopify bill")
        reply = body["reply"]
        self.assertIn("example rate", reply)
        self.assertIn("85.00", reply)
        self.assertIn("3,315.00", reply)
        self.assertIn("596.70", reply)
        self.assertEqual(body["card_data"]["fx_rate"], "85.00")
        self.assertIs(body["card_data"]["fx_is_live"], False)

    def test_09_gst_to_pay_answers_amount_to_pay_first(self) -> None:
        _seed_sales_500_gst(self.store)
        body = self._ask("how much GST do I owe for December?")
        reply = body["reply"]
        self.assertEqual(body["mode"], "deterministic_gst_to_pay")
        self.assertEqual(body["card_type"], "")
        self.assertEqual(body["card_data"]["return_period"], "122026")
        first_line = reply.splitlines()[0]
        self.assertIn("December 2026", first_line)
        self.assertIn("500.00", first_line)
        self.assertIn("Rs 500.00", first_line)
        self.assertIn("- GST on your sales: Rs 500.00", reply)
        self.assertIn("- Less GST credit from your bills: Rs 0.00", reply)
        self.assertNotIn("This can still change", reply)

        r_chat = self.client.post(
            "/api/v1/chat/ask",
            json={"question": "how much GST do I owe for December?"},
        )
        self.assertEqual(r_chat.status_code, 200, r_chat.text)
        chat_body = r_chat.json()
        self.assertEqual(
            chat_body["assistant_message"]["mode"], "deterministic_gst_to_pay"
        )
        self.assertIn(first_line, chat_body["assistant_message"]["content"])

    def test_10_gst_to_pay_matches_filing_prepare_total_and_lines_add_up(self) -> None:
        _seed_sales_500_gst(self.store)
        _save_credit_bill_and_gstr2b(self.client, self.store)
        _save_foreign_rcm_702(self.store)

        r_prep = self.client.post("/api/v1/filing/prepare/122026", json={})
        prep_body = r_prep.json()
        util = prep_body["result"]["gstr3b_utilization"]
        total = Decimal(util["total_cash_payable"])
        output_total = (
            Decimal(util["output_igst"])
            + Decimal(util["output_cgst"])
            + Decimal(util["output_sgst"])
        )
        itc_used = (
            Decimal(util["itc_used_on_igst"])
            + Decimal(util["itc_used_on_cgst"])
            + Decimal(util["itc_used_on_sgst"])
        )
        rcm_cash = Decimal(util["cash_payable_rcm_igst"])

        body = self._ask("how much GST do I owe for December?")
        reply = body["reply"]
        self.assertEqual(body["mode"], "deterministic_gst_to_pay")
        first_line = reply.splitlines()[0]
        self.assertIn(format_inr(total), first_line)
        self.assertEqual(body["card_data"]["total_cash_payable"], str(total))
        self.assertIn(f"- GST on your sales: {format_inr(output_total)}", reply)
        self.assertIn(f"- Less GST credit from your bills: {format_inr(itc_used)}", reply)
        self.assertIn(
            f"- GST you pay yourself on foreign or unregistered suppliers: {format_inr(rcm_cash)}. "
            "You claim it back in the same return.",
            reply,
        )
        self.assertEqual(output_total - itc_used + rcm_cash, total)
        self.assertIn("GSTR-3B is normally due on the 20th of the next month.", reply)
        self.assertNotIn("This can still change", reply)

    def test_11_gst_to_pay_no_sales_for_named_month(self) -> None:
        body = self._ask("how much gst do i owe for november")
        reply = body["reply"]
        self.assertEqual(body["mode"], "deterministic_gst_to_pay")
        self.assertIn("No sales are saved for November 2026 yet", reply)
        self.assertIn("Upload your Shopify file first", reply)
        self.assertNotIn("Rs ", reply)

    def test_12_asked_return_period_variants_and_adversarial_may(self) -> None:
        self.assertEqual(
            asked_return_period(
                "how much GST do I owe last month?",
                today=date(2027, 1, 5),
                default="072026",
            ),
            "122026",
        )
        self.assertEqual(
            asked_return_period(
                "how much GST for Dec 2025?",
                today=date(2026, 12, 23),
                default="072026",
            ),
            "122025",
        )
        self.assertEqual(
            asked_return_period(
                "how much GST for 03/2026?",
                today=date(2026, 12, 23),
                default="072026",
            ),
            "032026",
        )
        self.assertEqual(
            asked_return_period(
                "may I pay later",
                today=date(2026, 12, 23),
                default="072026",
            ),
            "072026",
        )
        self.assertEqual(
            asked_return_period(
                "how much GST do I owe for January?",
                today=date(2026, 12, 23),
                default="072026",
            ),
            "012026",
        )
        self.assertEqual(
            asked_return_period(
                "how much GST do I owe for December?",
                today=date(2026, 12, 23),
                default="072026",
            ),
            "122026",
        )
        self.assertEqual(
            asked_return_period(
                "how much GST do I owe for May?",
                today=date(2026, 12, 23),
                default="072026",
            ),
            "052026",
        )
        self.assertEqual(
            asked_return_period(
                "this month GST?",
                today=date(2027, 1, 5),
                default="072026",
            ),
            "012027",
        )
        self.assertEqual(
            asked_return_period(
                "pichle mahine kitna GST?",
                today=date(2027, 1, 5),
                default="072026",
            ),
            "122026",
        )
        self.assertEqual(
            asked_return_period(
                "is mahine kitna GST?",
                today=date(2026, 12, 23),
                default="072026",
            ),
            "122026",
        )
        # "may" as verb only counts as a month in month context; a later real month still wins.
        self.assertEqual(
            asked_return_period(
                "may I pay for December?",
                today=date(2026, 12, 23),
                default="072026",
            ),
            "122026",
        )

    def test_13_is_gst_payable_question_negatives_and_positives(self) -> None:
        for question in (
            "What GST rate on a 2600 rupee shoe?",
            "How much credit can I claim?",
            "Do I pay GST on my shop rent?",
            "What is the TDS on office rent?",
            "Can I claim GST on my lawyer bill?",
            "When is my GSTR-3B due?",
            "Can I claim GST on a new MacBook?",
        ):
            with self.subTest(question=question):
                self.assertFalse(is_gst_payable_question(question))
        for question in (
            "how much GST do I owe for December?",
            "how much gst do i owe on my shopify sales this month",
            "GST payable for November 2026?",
            "kitna GST bharna hai",
            "how much GST do I need to pay",
            "iss mahine GST kitna bharna padega?",
        ):
            with self.subTest(question=question):
                self.assertTrue(is_gst_payable_question(question))

    def test_14_blocked_credit_uses_4b1_and_snapshot_keys_renamed(self) -> None:
        blocked = PurchaseBillDraft(
            bill_id="BILL-LUNCH",
            vendor_name="Spice Garden",
            vendor_gstin="27AABCG5544H1ZM",
            invoice_no="SG/100",
            invoice_date=date(2026, 12, 8),
            hsn_or_sac="996331",
            description="Team lunch food",
            taxable_value=Decimal("2000.00"),
            cgst=Decimal("100.00"),
            sgst=Decimal("100.00"),
            total_amount=Decimal("2200.00"),
            founder_approved=True,
        )
        res, _ = self.store.save_purchase_bill(blocked)
        self.assertTrue(res.sec_17_5_blocked)
        body = self._ask("Can I claim GST on our team lunch bill?")
        # Table numbers are now under "Details for your CA", not in the answer text.
        self.assertIn("4(B)(1)", body["ca_details"])
        self.assertNotIn("4(D)(1)", body["reply"] + body["ca_details"])

        # AI snapshot carries renamed keys, never old 4(D)(1)/4(A)(3) key names.
        self.client.post("/api/v1/workspace/seed-sample")
        ws = self.store.get_workspace_state()
        payload = _build_snapshot_payload(ws)
        g2b_payload = payload.get("gstr2b_recon")
        if g2b_payload is not None:
            self.assertIn("blocked_credit_reversed_in_table_4b1", g2b_payload)
            self.assertIn("reverse_charge_credit", g2b_payload)
            self.assertNotIn("ineligible_itc_table_4d1", g2b_payload)
            self.assertNotIn("rcm_itc_table_4a3", g2b_payload)

    def test_15_reverse_charge_totals_include_cgst_sgst_and_name_rows(self) -> None:
        _save_foreign_rcm_702(self.store)
        rent = PurchaseBillDraft(
            bill_id="BILL-RENT-10800",
            vendor_name="Suresh Patil (landlord)",
            vendor_gstin="",
            invoice_no="RENT/12",
            invoice_date=date(2026, 12, 5),
            hsn_or_sac="997212",
            description="Commercial shop rent",
            taxable_value=Decimal("60000.00"),
            total_amount=Decimal("60000.00"),
            founder_approved=True,
        )
        rres, _ = self.store.save_purchase_bill(rent)
        self.assertEqual(rres.safe_end_state.value, "auto_verified", rres.exceptions)
        self.assertEqual(rres.rcm_cgst_payable, Decimal("5400.00"))
        self.assertEqual(rres.rcm_sgst_payable, Decimal("5400.00"))

        body = self._ask("What is my reverse charge tax?")
        reply = body["reply"]
        self.assertIn("11,502.00", reply)
        self.assertIn("Foreign SaaS Ltd", reply)
        self.assertIn("Suresh Patil (landlord)", reply)
        self.assertIn("GST you pay yourself (reverse charge)", reply)
        self.assertIn("4(A)(2)", body["ca_details"])
        self.assertIn("4(A)(3)", body["ca_details"])
        rent_lines = [line for line in reply.splitlines() if "Suresh Patil (landlord)" in line]
        self.assertEqual(len(rent_lines), 1)
        self.assertNotIn("USD", rent_lines[0])
        foreign_lines = [line for line in reply.splitlines() if "Foreign SaaS Ltd" in line]
        self.assertEqual(len(foreign_lines), 1)
        self.assertIn("USD", foreign_lines[0])

    def test_16_tds_regime_fields_form_144_from_april_2026(self) -> None:
        post = tds_statutory_regime_fields(
            date(2026, 4, 1), TDSSection.SEC_195.value, "195", "27Q"
        )
        pre = tds_statutory_regime_fields(
            date(2026, 3, 31), TDSSection.SEC_195.value, "195", "27Q"
        )
        self.assertEqual(post["applicable_form"], "Form 144")
        self.assertEqual(pre["applicable_form"], "Form 27Q")

        post_calc = calculate_tds(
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
        self.assertEqual(post_calc.applicable_form, "Form 144")
        self.assertIn("Form 144 (earlier Form 27Q)", post_calc.plain_english_summary)
        self.assertIn("Table 4(A)(2)", post_calc.plain_english_summary)
        self.assertNotIn("Table 4(A)(3)", post_calc.plain_english_summary)
        self.assertTrue(
            any("Form 144 (earlier Form 27Q)" in w for w in post_calc.warnings)
        )

    def test_17_tds_forms_140_and_144_by_status_api_and_ca_pack(self) -> None:
        resident, _ = self.store.record_tds_entry(
            TDSRegisterCreateRequest(
                section=TDSSection.SEC_194C,
                vendor_name="Resident Vendor",
                vendor_pan="AABCP1234C",
                deductee_type=TDSDeducteeType.COMPANY,
                invoice_no="RES-1",
                invoice_date=date(2026, 12, 14),
                invoice_taxable_inr=Decimal("50000.00"),
            )
        )
        non_resident, _ = self.store.record_tds_entry(
            TDSRegisterCreateRequest(
                section=TDSSection.SEC_195,
                vendor_name="Non Resident Ltd",
                deductee_type=TDSDeducteeType.FOREIGN_NON_RESIDENT,
                invoice_no="NR-1",
                invoice_date=date(2026, 12, 17),
                invoice_taxable_inr=Decimal("100000.00"),
                sec_195_treaty_rate=Decimal("0.10"),
                dtaa_country="Ireland",
                has_trc_and_form10f=True,
            )
        )
        self.assertEqual(resident.applicable_form, "Form 140")
        self.assertEqual(non_resident.applicable_form, "Form 144")

        entries = self.store.list_tds_entries(financial_year="2026-27")
        totals = self.store.list_tds_vendor_fy_totals(financial_year="2026-27")
        export = build_tds_register_export(
            "default", "2026-27", entries, totals, quarter="Q3"
        )
        self.assertEqual(export.form_140_entry_count, 1)
        self.assertEqual(export.form_144_entry_count, 1)

        rows_140 = list(csv.DictReader(io.StringIO(export.form_140_csv)))
        self.assertEqual([r["deductee_name"] for r in rows_140], ["Resident Vendor"])
        self.assertNotIn("Non Resident Ltd", export.form_140_csv)

        rows_144 = list(csv.DictReader(io.StringIO(export.form_144_csv)))
        self.assertEqual([r["deductee_name"] for r in rows_144], ["Non Resident Ltd"])
        self.assertNotIn("Resident Vendor", export.form_144_csv)
        self.assertIn("form_144_due_date", rows_144[0])
        self.assertEqual(rows_144[0]["form_144_due_date"], "2027-01-31")
        self.assertEqual(rows_144[0]["applicable_form"], "Form 144")
        self.assertIn("Form 144 (earlier Form 27Q)", rows_144[0]["form_15ca_15cb_note"])

        # Older saved rows may carry stale applicable_form="Form 140" for a 195 entry:
        # export must still route it into Form 144 by return form/section/date.
        stale = non_resident.model_copy(update={"applicable_form": "Form 140"})
        stale_export = build_tds_register_export(
            "default", "2026-27", [resident, stale], totals, quarter="Q3"
        )
        self.assertIn("Non Resident Ltd", stale_export.form_144_csv)
        self.assertNotIn("Non Resident Ltd", stale_export.form_140_csv)
        stale_rows = list(csv.DictReader(io.StringIO(stale_export.form_144_csv)))
        self.assertEqual(stale_rows[0]["applicable_form"], "Form 144")

        r_140 = self.client.get(
            "/api/v1/tds/export/form-140",
            params={"financial_year": "2026-27", "quarter": "Q3", "format": "csv"},
        )
        self.assertEqual(r_140.status_code, 200, r_140.text)
        self.assertIn("Resident Vendor", r_140.text)
        self.assertNotIn("Non Resident Ltd", r_140.text)

        r_144 = self.client.get(
            "/api/v1/tds/export/form-144",
            params={"financial_year": "2026-27", "quarter": "Q3", "format": "csv"},
        )
        self.assertEqual(r_144.status_code, 200, r_144.text)
        self.assertIn("form_144_2026-27_Q3.csv", r_144.headers["content-disposition"])
        self.assertIn("Non Resident Ltd", r_144.text)
        self.assertNotIn("Resident Vendor", r_144.text)

        r_144_json = self.client.get(
            "/api/v1/tds/export/form-144",
            params={"financial_year": "2026-27", "quarter": "Q3", "format": "json"},
        )
        self.assertEqual(r_144_json.status_code, 200, r_144_json.text)
        body_144 = r_144_json.json()
        self.assertEqual(body_144["form_144_entry_count"], 1)
        self.assertEqual(body_144["form_140_entry_count"], 1)
        self.assertIn("Non Resident Ltd", body_144["form_144_csv"])

        r_26q_144 = self.client.get(
            "/api/v1/tds/export/form-26q",
            params={
                "financial_year": "2026-27",
                "quarter": "Q3",
                "format": "form_144_csv",
            },
        )
        self.assertEqual(r_26q_144.status_code, 200, r_26q_144.text)
        self.assertIn("form_144_2026-27_Q3.csv", r_26q_144.headers["content-disposition"])
        self.assertIn("Non Resident Ltd", r_26q_144.text)

        # CA audit pack includes the Form 144 non-resident register CSV.
        r_pack = self.client.get("/api/v1/export/ca-audit-pack/122026")
        self.assertEqual(r_pack.status_code, 200, r_pack.text)
        with zipfile.ZipFile(io.BytesIO(r_pack.content)) as zf:
            names = zf.namelist()
            self.assertIn(
                "02_registers/tds_144_non_resident_122026.csv", names
            )
            tds_144_csv = zf.read(
                "02_registers/tds_144_non_resident_122026.csv"
            ).decode("utf-8")
            self.assertIn("Non Resident Ltd", tds_144_csv)
            self.assertNotIn("Resident Vendor", tds_144_csv)

    def test_x1_machine_rent_uses_2_percent_not_10_percent(self) -> None:
        reply = self._ask("TDS on machine rent of 1,00,000 per month")["reply"]
        self.assertIn("2,000.00", reply)
        self.assertNotIn("10,000.00", reply)
        self.assertIn("2%", reply)
        self.assertIn("for machines or equipment", reply.lower())

        both = self._ask(
            "TDS on machine rent and shop rent of 1,00,000 per month"
        )["reply"]
        self.assertIn("10,000.00", both)
        self.assertNotIn("2,000.00", both)

    def test_x2_yearly_rent_converted_and_word_amounts(self) -> None:
        yearly_low = self._ask("What is the TDS on rent of 6 lakh per year?")["reply"]
        self.assertIn("6,00,000.00 a year", yearly_low)
        self.assertIn("50,000.00 a month", yearly_low)
        self.assertIn("no TDS", yearly_low)

        yearly_high = self._ask("TDS on rent of Rs 12,00,000 a year")["reply"]
        self.assertIn("1,00,000.00 a month", yearly_high)
        self.assertIn("10,000.00", yearly_high)

        self.assertEqual(
            _extract_rupee_amounts("Rs 5 lakh"), [Decimal("500000.00")]
        )
        self.assertEqual(
            _extract_rupee_amounts("1.5 lakh rent", include_bare=False),
            [Decimal("150000.00")],
        )
        self.assertEqual(
            _extract_rupee_amounts("2 lac deposit", include_bare=False),
            [Decimal("200000.00")],
        )
        self.assertEqual(
            _extract_rupee_amounts("1 crore turnover", include_bare=False),
            [Decimal("10000000.00")],
        )
        self.assertEqual(
            _extract_rupee_amounts("80k ad spend", include_bare=False),
            [Decimal("80000.00")],
        )

    def test_x3_product_questions_are_not_month_gst_on_both_endpoints(self) -> None:
        product_cases = (
            (
                "How much GST should I pay on lipstick?",
                "deterministic_hsn_lookup",
                "18%",
            ),
            (
                "how much tax do i pay on a 1500 rupee dress",
                "deterministic_price_check",
                "5",
            ),
            (
                "What is GST payable on a Rs 2000 cotton kurta?",
                "deterministic_price_check",
                "5",
            ),
        )
        for question, expected_mode, expected_rate in product_cases:
            with self.subTest(question=question):
                assist = self._ask(question)
                self.assertNotEqual(assist["mode"], "deterministic_gst_to_pay")
                self.assertEqual(assist["mode"], expected_mode)
                reply = assist["reply"]
                self.assertIn(expected_rate, reply)

                r_chat = self.client.post(
                    "/api/v1/chat/ask",
                    json={"question": question},
                )
                self.assertEqual(r_chat.status_code, 200, r_chat.text)
                chat_body = r_chat.json()
                self.assertNotEqual(
                    chat_body["assistant_message"]["mode"],
                    "deterministic_gst_to_pay",
                )

    def test_x4_own_sales_on_for_questions_stay_gst_payable(self) -> None:
        for question in (
            "how much gst do i owe on my shopify sales this month",
            "GST payable on my December sales",
            "How much GST do I owe for December?",
            "GST payable for November 2026?",
        ):
            with self.subTest(question=question):
                self.assertTrue(is_gst_payable_question(question))

        for question in (
            "How much GST should I pay on lipstick?",
            "how much tax do i pay on a 1500 rupee dress",
            "What is GST payable on a Rs 2000 cotton kurta?",
        ):
            with self.subTest(question=question):
                self.assertFalse(is_gst_payable_question(question))

    def test_x5_current_tax_rules_are_sent_in_system_prompt(self) -> None:
        from src.ai.founder_chat import CURRENT_TAX_RULES

        captured: list[str] = []

        def fake_complete(user_prompt: str, **kwargs: object) -> AIGatewayResponse:
            captured.append(str(kwargs.get("system", "")))
            return AIGatewayResponse(
                text="Please check that rule with your CA.",
                model="gemini-helium",
                prompt_tokens=50,
                output_tokens=20,
                cost_inr=Decimal("0.01"),
                latency_s=0.1,
                offline=False,
            )

        live_gw = AIGateway(
            offline_mode=False, ledger_path=Path(self._tmp.name) / "cost.jsonl"
        )
        live_gw.api_key = "dummy-test-key"
        route = FounderIntentRoute(
            intent="gst_credit_and_payable",
            accepted=True,
            fast_path=False,
            used_decisions=True,
            needs_clarification=False,
            clarifying_question="",
            winning_probability=Decimal("0.94"),
            runner_up_probability=Decimal("0.04"),
            margin=Decimal("0.90"),
            reason="decisions_accepted",
            ai_cost_inr=Decimal("0.01"),
            cache_hit=False,
            probabilities=(),
        )
        with patch.object(live_gw, "complete", side_effect=fake_complete):
            answer_founder_question(
                self.store.get_workspace_state(),
                "Is there any new tax rule I should know?",
                gateway=live_gw,
                precomputed_route=route,
            )
        self.assertEqual(len(captured), 1)
        prompt = captured[0]
        self.assertIn("CURRENT INDIAN RULES (use these, not older ones)", prompt)
        self.assertIn(CURRENT_TAX_RULES, prompt)

    def test_x6_which_tds_form_question_answered_without_catching_gst_or_due(self) -> None:
        for question in (
            "Which form do I file for TDS on a foreign software payment?",
            "what is form 26q",
            "TDS return form name",
        ):
            with self.subTest(question=question):
                reply = self._ask(question)["reply"]
                self.assertIn("Form 140", reply)
                self.assertIn("Form 144", reply)
                self.assertIn("suppliers in India", reply)
                self.assertIn("Money & Tax", reply)

        gst_form_reply = self._ask("Which form do I file for GST return?")["reply"]
        self.assertNotIn("suppliers in India (earlier Form 26Q)", gst_form_reply)
        self.assertNotIn("Lemon prepares both lists", gst_form_reply)

        due_reply = self._ask("When is Form 26Q due?")["reply"]
        self.assertNotIn("Lemon prepares both lists", due_reply)
        self.assertNotIn("They are due on 31 July", due_reply)

    def test_x7_calendar_uses_new_tds_form_names_from_fy_2026_27(self) -> None:
        req = ComplianceProfileRequest(
            brand_name="Kora Botanics Pvt Ltd",
            entity_type=EntityType.PRIVATE_LIMITED,
            brand_state="MH",
            brand_gstin=BRAND_GSTIN,
            prior_fy_turnover_inr=Decimal("15000000.00"),
            aato_inr=Decimal("15000000.00"),
            gst_registered=True,
            runs_meta_india_ads=True,
            use_workspace_books=False,
            as_of_date=date(2026, 12, 23),
            horizon_days=365,
        )
        cal = build_compliance_calendar(req)
        self.assertEqual(cal.safe_end_state, SafeEndState.NEEDS_REVIEW)
        form_140s = [d for d in cal.deadlines if d.form_code == "Form 140"]
        form_131s = [d for d in cal.deadlines if d.form_code == "Form 131"]
        self.assertTrue(form_140s)
        self.assertTrue(form_131s)
        self.assertFalse(
            any(
                d.form_code == "Form 26Q" and d.due_date > date(2026, 7, 31)
                for d in cal.deadlines
            )
        )
        for d in form_140s:
            self.assertIn("Form 140", d.title)
            self.assertIn("Form 140", d.plain_english_action)
            self.assertEqual(
                d.law_reference,
                "Income-tax Act 2025, Section 397 (earlier Section 200(3))",
            )
            self.assertEqual(
                d.penalty_or_interest_note,
                "Rs 200 a day late fee, plus a penalty of Rs 10,000 to Rs 1,00,000.",
            )
        for d in form_131s:
            self.assertIn("Form 131", d.title)
            self.assertIn("Form 131", d.plain_english_action)
            self.assertEqual(
                d.law_reference,
                "Income-tax Rules 2026 (15 days after Form 140)",
            )
            self.assertEqual(
                d.penalty_or_interest_note,
                "Rs 200 a day late fee, plus a penalty of Rs 10,000 to Rs 1,00,000.",
            )

        dec_tds = [
            d for d in cal.deadlines if d.deadline_id == "TDS-CHALLAN-122026"
        ]
        self.assertEqual(len(dec_tds), 1)
        self.assertEqual(
            dec_tds[0].law_reference,
            "Income-tax Act 2025, Section 393 (earlier Section 194C)",
        )

        # April 2026 tax month is new law; March 2026 keeps old Rule 30 reference.
        earlier = build_compliance_calendar(
            req.model_copy(
                update={"as_of_date": date(2026, 3, 25), "horizon_days": 60}
            )
        )
        apr_tds = [
            d for d in earlier.deadlines if d.deadline_id == "TDS-CHALLAN-042026"
        ]
        mar_tds = [
            d for d in earlier.deadlines if d.deadline_id == "TDS-CHALLAN-032026"
        ]
        self.assertEqual(len(apr_tds), 1)
        self.assertEqual(
            apr_tds[0].law_reference,
            "Income-tax Act 2025, Section 393 (earlier Section 194C)",
        )
        self.assertEqual(len(mar_tds), 1)
        self.assertIn("Rule 30", mar_tds[0].law_reference)

    def test_x8_form_names_by_date_section_195_and_helper(self) -> None:
        from src.schemas.tds import tds_form_name

        def _section_195_text(invoice_date: date) -> str:
            res = calculate_tds(
                TDSCheckRequest(
                    entity_type=EntityType.PRIVATE_LIMITED,
                    prior_fy_turnover_inr=Decimal("15000000.00"),
                    vendor_kind=MetaTDSVendorKind.FOREIGN_SAAS,
                    vendor_name="Foreign SaaS Ltd",
                    section=TDSSection.SEC_195,
                    invoice_taxable_inr=Decimal("100000.00"),
                    invoice_date=invoice_date,
                    sec_195_treaty_rate=Decimal("0.10"),
                    dtaa_country="Ireland",
                    has_trc_and_form10f=True,
                )
            )
            return " ".join(
                (
                    res.plain_english_summary,
                    res.tds_section,
                    res.effective_rule_note,
                    *res.warnings,
                )
            )

        post_text = _section_195_text(date(2026, 12, 5))
        self.assertIn("Form 145 (earlier Form 15CA)", post_text)
        self.assertIn("Form 146 (earlier Form 15CB)", post_text)
        self.assertIn("Form 41 (earlier Form 10F)", post_text)
        self.assertIn("Form 144 (earlier Form 27Q)", post_text)

        pre_text = _section_195_text(date(2026, 3, 5))
        self.assertIn("Form 15CA", pre_text)
        self.assertNotIn("145", pre_text)
        self.assertIn("Form 15CB", pre_text)
        self.assertIn("Form 10F", pre_text)
        self.assertIn("Form 27Q", pre_text)
        self.assertNotIn("Form 144", pre_text)

        self.assertEqual(
            tds_form_name("26Q", date(2026, 4, 1)),
            "Form 140 (earlier Form 26Q)",
        )
        self.assertEqual(
            tds_form_name("27Q", date(2026, 4, 1)),
            "Form 144 (earlier Form 27Q)",
        )
        self.assertEqual(
            tds_form_name("16A", date(2026, 4, 1)),
            "Form 131 (earlier Form 16A)",
        )
        self.assertEqual(
            tds_form_name("15CA", date(2026, 4, 1)),
            "Form 145 (earlier Form 15CA)",
        )
        self.assertEqual(
            tds_form_name("15CB", date(2026, 4, 1)),
            "Form 146 (earlier Form 15CB)",
        )
        self.assertEqual(
            tds_form_name("10F", date(2026, 4, 1)),
            "Form 41 (earlier Form 10F)",
        )
        for legacy in ("26Q", "27Q", "16A", "15CA", "15CB", "10F"):
            self.assertEqual(tds_form_name(legacy, date(2026, 3, 31)), f"Form {legacy}")

    def test_x9_no_feature_codes_in_calendar_alerts_guides_or_data_room(self) -> None:
        preset = load_sample_compliance_profile()["presets"]["d2c_growth_pvt_ltd"]
        req = ComplianceProfileRequest.model_validate(
            {
                **preset,
                "as_of_date": "2026-12-23",
                "horizon_days": 365,
                "use_workspace_books": False,
            }
        )
        cal_text = build_compliance_calendar(req).model_dump_json()
        alerts_res = evaluate_regulatory_alerts(req)
        alerts_text = alerts_res.model_dump_json()

        guide_texts = [p.model_dump_json() for p in list_portal_playbooks()]
        for ptype in BrowserPortalType:
            start_req = BrowserSessionStartRequest(
                portal_type=ptype,
                brand_name="Chat Facts Brand",
                state_code="KL",
                brand_gstin=(
                    "27AABCL1234C1Z4"
                    if ptype == BrowserPortalType.GST_GSTR2B_DOWNLOAD
                    else ""
                ),
                custom_url=(
                    "https://admin.shopify.com" if ptype == BrowserPortalType.CUSTOM_WEBSITE else ""
                ),
                custom_goal="Review my store" if ptype == BrowserPortalType.CUSTOM_WEBSITE else "",
            )
            plan = build_portal_session_plan(
                start_req,
                session_id=f"x9-{ptype.value}",
                now_iso="2026-12-23T10:00:00Z",
            )
            guide_texts.append(plan.model_dump_json())

        # Pending bill exercises the To-Do data-room wording path.
        pending = PurchaseBillDraft(
            bill_id="PEND-X9",
            vendor_name="Pending Vendor",
            vendor_gstin=VENDOR_GSTIN,
            invoice_no="PX9-1",
            invoice_date=date(2026, 12, 5),
            hsn_or_sac="6109",
            taxable_value=Decimal("1000.00"),
            cgst=Decimal("25.00"),
            sgst=Decimal("25.00"),
            total_amount=Decimal("1050.00"),
            founder_approved=False,
        )
        self.store.save_purchase_bill(pending)
        roc_bundle = load_sample_roc_bundle()
        handoff = build_ca_cs_data_room_handoff(
            CACSHandoffRequest.model_validate(
                {**roc_bundle["handoff_default"], "include_workspace_books": True}
            ),
            workspace_state=self.store.get_workspace_state(),
        )
        data_room_text = handoff.model_dump_json()

        combined = "\n".join((cal_text, alerts_text, data_room_text, *guide_texts))
        self.assertIsNone(re.search(r"\bF\d{2}\b", combined), combined[:1000])
        self.assertNotIn("SQLite books", combined)

    def _save_mixed_rcm_bills(self) -> None:
        _save_foreign_rcm_702(self.store)
        rent = PurchaseBillDraft(
            bill_id="BILL-RENT-10800",
            vendor_name="Suresh Patil (landlord)",
            vendor_gstin="",
            invoice_no="RENT/12",
            invoice_date=date(2026, 12, 5),
            hsn_or_sac="997212",
            description="Commercial shop rent",
            taxable_value=Decimal("60000.00"),
            total_amount=Decimal("60000.00"),
            founder_approved=True,
        )
        rres, _ = self.store.save_purchase_bill(rent)
        self.assertEqual(rres.safe_end_state.value, "auto_verified", rres.exceptions)

    def test_x10_reverse_charge_totals_alerts_and_ai_snapshot(self) -> None:
        self._save_mixed_rcm_bills()
        ws = self.store.get_workspace_state()
        signals = extract_workspace_signals(ws)
        self.assertTrue(signals.has_reverse_charge_bills)
        self.assertTrue(signals.has_foreign_saas_bills)
        self.assertEqual(signals.verified_reverse_charge_gst, Decimal("11502.00"))
        self.assertEqual(signals.pending_reverse_charge_gst, ZERO)
        # Legacy IGST-only field keeps its meaning.
        self.assertEqual(signals.verified_rcm_igst_payable, Decimal("702.00"))

        preset = load_sample_compliance_profile()["presets"]["d2c_growth_pvt_ltd"]
        req = ComplianceProfileRequest.model_validate(
            {
                **preset,
                "as_of_date": "2026-12-23",
                "use_workspace_books": True,
                "workspace_signals": signals,
            }
        )
        feed = evaluate_regulatory_alerts(req)
        rcm_alerts = [
            a for a in feed.alerts if "pay yourself (reverse charge)" in a.triggered_by
        ]
        self.assertEqual(len(rcm_alerts), 1)
        self.assertIn(
            "Your saved bills have Rs 11,502.00 GST that you pay yourself (reverse charge).",
            rcm_alerts[0].triggered_by,
        )
        self.assertEqual(rcm_alerts[0].book_amount_inr, Decimal("11502.00"))

        snapshot = _build_snapshot_payload(ws)
        self.assertEqual(snapshot["reverse_charge_gst_booked"], "Rs 11,502.00")
        self.assertNotIn("verified_rcm_igst_payable", snapshot)

    def test_x10_landlord_only_has_no_foreign_saas_and_pending_alert(self) -> None:
        rent = PurchaseBillDraft(
            bill_id="BILL-RENT-ONLY",
            vendor_name="Suresh Patil (landlord)",
            vendor_gstin="",
            invoice_no="RENT/ONLY",
            invoice_date=date(2026, 12, 5),
            hsn_or_sac="997212",
            description="Commercial shop rent",
            taxable_value=Decimal("60000.00"),
            total_amount=Decimal("60000.00"),
            founder_approved=True,
        )
        rres, _ = self.store.save_purchase_bill(rent)
        self.assertEqual(rres.safe_end_state.value, "auto_verified", rres.exceptions)
        ws = self.store.get_workspace_state()
        signals = extract_workspace_signals(ws)
        self.assertTrue(signals.has_reverse_charge_bills)
        self.assertFalse(signals.has_foreign_saas_bills)
        self.assertEqual(signals.verified_reverse_charge_gst, Decimal("10800.00"))
        self.assertEqual(signals.verified_rcm_igst_payable, ZERO)

        preset = load_sample_compliance_profile()["presets"]["d2c_growth_pvt_ltd"]
        req = ComplianceProfileRequest.model_validate(
            {
                **preset,
                "as_of_date": "2026-12-23",
                "use_workspace_books": True,
                "workspace_signals": signals,
            }
        )
        feed = evaluate_regulatory_alerts(req)
        rcm_alerts = [
            a for a in feed.alerts if "pay yourself (reverse charge)" in a.triggered_by
        ]
        self.assertEqual(len(rcm_alerts), 1)
        self.assertIn("Rs 10,800.00", rcm_alerts[0].triggered_by)

    def test_x10_pending_landlord_reverse_charge_alert_waits_in_todo(self) -> None:
        rent = PurchaseBillDraft(
            bill_id="BILL-RENT-PENDING",
            vendor_name="Suresh Patil (landlord)",
            vendor_gstin="",
            invoice_no="RENT/PEND",
            invoice_date=date(2026, 12, 5),
            hsn_or_sac="997212",
            description="Commercial shop rent",
            taxable_value=Decimal("60000.00"),
            total_amount=Decimal("60000.00"),
            founder_approved=False,
        )
        self.store.save_purchase_bill(rent)
        ws = self.store.get_workspace_state()
        signals = extract_workspace_signals(ws)
        self.assertTrue(signals.has_reverse_charge_bills)
        self.assertFalse(signals.has_foreign_saas_bills)
        self.assertEqual(signals.pending_reverse_charge_gst, Decimal("10800.00"))
        self.assertEqual(signals.verified_reverse_charge_gst, ZERO)
        self.assertEqual(signals.pending_rcm_igst_payable, ZERO)

        preset = load_sample_compliance_profile()["presets"]["d2c_growth_pvt_ltd"]
        req = ComplianceProfileRequest.model_validate(
            {
                **preset,
                "as_of_date": "2026-12-23",
                "use_workspace_books": True,
                "workspace_signals": signals,
            }
        )
        feed = evaluate_regulatory_alerts(req)
        rcm_alerts = [
            a for a in feed.alerts if "pay yourself (reverse charge)" in a.triggered_by
        ]
        self.assertEqual(len(rcm_alerts), 1)
        self.assertIn("Rs 10,800.00", rcm_alerts[0].triggered_by)
        self.assertIn("waiting for your approval in To-Do", rcm_alerts[0].triggered_by)

    def _reply_with_ai_text(self, question: str, ai_text: str) -> str:
        live_gw = AIGateway(
            offline_mode=False, ledger_path=Path(self._tmp.name) / "cost.jsonl"
        )
        live_gw.api_key = "dummy-test-key"
        answer = AIGatewayResponse(
            text=ai_text,
            model="gemini-helium",
            prompt_tokens=50,
            output_tokens=20,
            cost_inr=Decimal("0.01"),
            latency_s=0.1,
            offline=False,
        )
        route = FounderIntentRoute(
            intent="general_help",
            accepted=False,
            fast_path=False,
            used_decisions=False,
            needs_clarification=False,
            clarifying_question="",
            winning_probability=ZERO,
            runner_up_probability=ZERO,
            margin=ZERO,
            reason="offline",
            ai_cost_inr=ZERO,
            cache_hit=False,
            probabilities=(),
        )
        with patch.object(live_gw, "complete", return_value=answer):
            return answer_founder_question(
                self.store.get_workspace_state(),
                question,
                gateway=live_gw,
                precomputed_route=route,
            ).content

    def test_x12_credit_answer_counts_both_reverse_charge_rows(self) -> None:
        ws = self.store.get_workspace_state().model_copy(
            update={
                "latest_gstr2b_recon": WorkspaceGSTR2BSnapshot(
                    run_id="G2B-1",
                    return_period="122026",
                    safe_end_state=SafeEndState.AUTO_VERIFIED,
                    safe_claimable_itc_table_4a5=Decimal("1000.00"),
                    rcm_itc_table_4a2=Decimal("630.00"),
                    rcm_itc_table_4a3=Decimal("180.00"),
                )
            }
        )
        reply = answer_founder_question(ws, "How much GST credit can I claim?")
        self.assertIn("you can claim Rs 1,810.00 GST credit", reply.content)
        self.assertIn("Rs 810.00 of it is GST you pay yourself", reply.content)
        cited = {citation.label: citation.value for citation in reply.citations}
        self.assertEqual(cited["Table 4(A)(2), services from abroad"], "Rs 630.00")
        self.assertEqual(cited["Table 4(A)(3), Indian suppliers"], "Rs 180.00")
        snapshot = _build_snapshot_payload(ws)
        self.assertEqual(snapshot["gstr2b_recon"]["reverse_charge_credit"], "Rs 810.00")

    def test_x11_no_ready_answer_is_said_openly(self) -> None:
        _seed_sales_500_gst(self.store)
        question = "What is an e-invoice and do I need it?"
        off = answer_founder_question(
            self.store.get_workspace_state(), question, gateway=AIGateway(offline_mode=True)
        ).content
        self.assertTrue(
            off.startswith("Lemon has no ready answer for this question while AI help is off.")
        )
        self.assertIn("Here is what your books show", off)
        for jargon in ("snapshot", "ITC", "4(A)", "17(5)", "SQLite"):
            self.assertNotIn(jargon, off)

        summary = answer_founder_question(
            self.store.get_workspace_state(),
            "Give me a summary of my month",
            gateway=AIGateway(offline_mode=True),
        ).content
        self.assertTrue(summary.startswith("Here is what your books show"))

        # An invented amount is never shown, and the founder is told why there is no answer.
        invented = self._reply_with_ai_text(question, "You must pay Rs 98,765.43 for it.")
        self.assertTrue(invented.startswith("Lemon could not get a checked answer"))
        self.assertNotIn("98,765.43", invented)
        good = self._reply_with_ai_text(question, "An e-invoice is a registered tax invoice.")
        self.assertEqual(good, "An e-invoice is a registered tax invoice.")


if __name__ == "__main__":
    unittest.main()
