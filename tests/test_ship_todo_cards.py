"""Sprint fix_cards tests: one To-Do card per kind of problem, with a clear fix.

Covers T1 sales grouping & fixes, T2 late supplier bills, T3 marketplace problems,
T4 single-count money-at-risk, T5 existing-card copy, and T6 bill cards.
"""

from __future__ import annotations

import re
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.auto_backups import list_auto_backups
from src.db.base import SavedDataUnreadableError
from src.db.store import WorkspaceStore
from src.engine.founder_inbox import build_founder_inbox
from src.engine.gst import validate_gstin
from src.engine.purchase_bills import (
    reconcile_purchase_bill_batch,
    verify_and_book_purchase_bill,
)
from src.schema import (
    BrandProfile,
    LateSupplierBill,
    PurchaseBillDraft,
    PurchaseBillSource,
    ReconciliationException,
    SKUHsnOverrideUpsertRequest,
    SafeEndState,
    StoredPurchaseBill,
    TriageBucket,
    WorkspaceGSTR2BSnapshot,
    WorkspaceSalesMonth,
    WorkspaceSalesSnapshot,
    WorkspaceStateResponse,
)
from tests.ship_builders import (
    payment,
    razorpay_csv,
    shipment,
    shiprocket_csv,
    shopify_csv,
    shopify_order,
)
from tests.test_ship_marketplace_sales import _amazon_csv as amazon_csv
from tests.test_ship_marketplace_sales import _amazon_row as amazon_row

ROOT = Path(__file__).resolve().parents[1]
BRAND_GSTIN = "27AABCL1234C1Z4"
INVALID_BUYER_GSTIN = "27AABCL1234C1Z5"
ZERO = Decimal("0.00")


def _mk_gstin(state: str = "27", pan: str = "AABCP3322K") -> str:
    for last in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        candidate = f"{state}{pan}1Z{last}"
        if validate_gstin(candidate).valid:
            return candidate
    raise AssertionError("Could not build a valid GSTIN")


VALID_BUYER_GSTIN = _mk_gstin("29", "AABCL1234C")
VENDOR_GSTIN = _mk_gstin("27", "AABCP3322K")
assert not validate_gstin(INVALID_BUYER_GSTIN).valid
assert validate_gstin(VALID_BUYER_GSTIN).valid
assert validate_gstin(VENDOR_GSTIN).valid


def _exception(
    code: str,
    *,
    amount: str = "100.00",
    order_id: str | None = None,
    awb: str | None = None,
    entity_id: str | None = None,
    narration: str | None = None,
    metadata: dict[str, object] | None = None,
    severity: SafeEndState = SafeEndState.NEEDS_REVIEW,
    source: str = "shopify",
) -> ReconciliationException:
    meta: dict[str, object] = dict(metadata or {})
    if order_id is not None:
        meta["order_id"] = order_id
    if awb is not None:
        meta["awb"] = awb
    if entity_id is not None:
        meta["entity_id"] = entity_id
    text = narration
    if text is None:
        ref = order_id or awb or entity_id or "the sale"
        text = f"Order {ref} has a problem that needs a check."
    return ReconciliationException(
        source=source,
        code=code,
        severity=severity,
        bucket=TriageBucket.C,
        amount_diff=Decimal(amount),
        narration=text,
        metadata=meta,
    )


def _stored_bill(
    draft: PurchaseBillDraft,
    *,
    today: date = date(2026, 12, 23),
    brand_gstin: str = BRAND_GSTIN,
) -> StoredPurchaseBill:
    result = verify_and_book_purchase_bill(
        draft,
        brand_state="MH",
        brand_gstin=brand_gstin,
        booking_date=today,
        today=today,
    )
    return StoredPurchaseBill(
        bill_id=draft.bill_id or result.bill_id,
        draft=draft,
        result=result,
        has_document=False,
    )


def _workspace(
    *,
    exceptions: tuple[ReconciliationException, ...] = (),
    cod_pending_total: str = "0.00",
    weight_discrepancy_total: str = "0.00",
    pending_bills: tuple[StoredPurchaseBill, ...] = (),
    verified_bills: tuple[StoredPurchaseBill, ...] = (),
    late_bills: tuple[LateSupplierBill, ...] = (),
    g2b_safe: Decimal = ZERO,
    g2b_rcm_4a2: Decimal = ZERO,
    g2b_rcm_4a3: Decimal = ZERO,
    verified_rcm_igst_payable: str = "0.00",
    verified_goods_itc: str = "0.00",
    verified_services_itc: str = "0.00",
    brand_name: str = "Test Brand",
    brand_gstin: str = BRAND_GSTIN,
    brand_state: str = "MH",
    turnover: str = "15000000.00",
    active_return_period: str = "122026",
    latest_sales: bool = True,
) -> WorkspaceStateResponse:
    sales: WorkspaceSalesSnapshot | None = None
    if latest_sales or exceptions or cod_pending_total != "0.00" or weight_discrepancy_total != "0.00":
        sales = WorkspaceSalesSnapshot(
            run_id="run-122026",
            recon_date=date(2026, 12, 31),
            seller_state="MH",
            safe_end_state=(
                SafeEndState.NEEDS_REVIEW
                if exceptions or Decimal(cod_pending_total) > ZERO
                else SafeEndState.AUTO_VERIFIED
            ),
            cod_pending_total=Decimal(cod_pending_total),
            weight_discrepancy_total=Decimal(weight_discrepancy_total),
            bank_received_total=Decimal("10000.00"),
            exceptions_count=len(exceptions),
            exceptions=exceptions,
            return_period="122026",
        )
    g2b: WorkspaceGSTR2BSnapshot | None = None
    if late_bills or g2b_safe or g2b_rcm_4a2 or g2b_rcm_4a3:
        g2b = WorkspaceGSTR2BSnapshot(
            run_id="g2b-122026",
            return_period="122026",
            recipient_gstin=brand_gstin,
            safe_end_state=SafeEndState.NEEDS_REVIEW if late_bills else SafeEndState.AUTO_VERIFIED,
            safe_claimable_itc_table_4a5=g2b_safe,
            rcm_itc_table_4a2=g2b_rcm_4a2,
            rcm_itc_table_4a3=g2b_rcm_4a3,
            late_bills=late_bills,
        )
    return WorkspaceStateResponse(
        safe_end_state=SafeEndState.NEEDS_REVIEW if exceptions else SafeEndState.AUTO_VERIFIED,
        brand_profile=BrandProfile(
            brand_name=brand_name,
            brand_gstin=brand_gstin,
            brand_state=brand_state,
            prior_fy_turnover_inr=Decimal(turnover),
        ),
        total_bills=len(pending_bills) + len(verified_bills),
        verified_goods_itc=Decimal(verified_goods_itc),
        verified_services_itc=Decimal(verified_services_itc),
        verified_rcm_igst_payable=Decimal(verified_rcm_igst_payable),
        pending_bills=pending_bills,
        verified_bills=verified_bills,
        latest_sales_recon=sales,
        latest_gstr2b_recon=g2b,
        active_return_period=active_return_period,
        available_return_periods=("122026",),
        books_balanced=True,
    )


def _sales_cards(items, prefix: str = "sales-") -> list:
    return [item for item in items if item.id.startswith(prefix)]


def _bill_draft(**updates: object) -> PurchaseBillDraft:
    fields: dict[str, object] = {
        "bill_id": "BILL-1",
        "source": PurchaseBillSource.PDF_DIGITAL,
        "vendor_name": "Test Vendor Pvt Ltd",
        "vendor_gstin": VENDOR_GSTIN,
        "invoice_no": "TV/1",
        "invoice_date": date(2026, 12, 5),
        "hsn_or_sac": "6109",
        "taxable_value": Decimal("1000.00"),
        "cgst": Decimal("25.00"),
        "sgst": Decimal("25.00"),
        "igst": Decimal("0.00"),
        "total_amount": Decimal("1050.00"),
        "confidence": Decimal("0.98"),
    }
    fields.update(updates)
    return PurchaseBillDraft.model_validate(fields)


class _ApiCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "todo_cards.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token_resp = self.client.get("/api/v1/security/csrf")
        self.assertEqual(token_resp.status_code, 200)
        self.headers = {"X-Lemon-CSRF": token_resp.json()["csrf_token"]}
        self._set_profile()

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def _set_profile(
        self,
        *,
        brand_name: str = "Audit Brand",
        turnover: str = "15000000.00",
    ) -> None:
        resp = self.client.post(
            "/api/v1/workspace/profile",
            headers=self.headers,
            json={
                "brand_name": brand_name,
                "brand_state": "MH",
                "brand_gstin": BRAND_GSTIN,
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": turnover,
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def _save_sales(
        self,
        rows: list[dict[str, str]],
        ship_rows: list[dict[str, str]],
        rzp_rows: list[dict[str, str]],
    ):
        return self.client.post(
            "/api/v1/workspace/sales/save",
            headers=self.headers,
            json={
                "seller_state": "MH",
                "shopify_csv": shopify_csv(rows),
                "shiprocket_csv": shiprocket_csv(ship_rows),
                "razorpay_csv": razorpay_csv(rzp_rows) if rzp_rows else "",
                "recon_date": "2026-12-31",
                "return_period": "122026",
            },
        )

    def _inbox(self, **params: str) -> dict:
        resp = self.client.get("/api/v1/founder/inbox", headers=self.headers, params=params)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()


class TestShipTodoCards(_ApiCase):
    # 1
    def test_01_forty_unsettled_orders_make_one_card(self) -> None:
        exceptions = tuple(
            _exception(
                "PREPAID_UNSETTLED",
                amount="1050.00",
                order_id=f"#{1000 + idx}",
                narration=(
                    f"Prepaid order #{1000 + idx} (Rs 1050.00) has no matching "
                    "Razorpay bank settlement yet."
                ),
                source="razorpay",
            )
            for idx in range(40)
        )
        ws = _workspace(exceptions=exceptions, brand_name="", brand_gstin="")
        inbox = build_founder_inbox(ws)
        cards = _sales_cards(inbox.items)
        self.assertEqual(len(cards), 1, [c.id for c in cards])
        card = cards[0]
        self.assertEqual(card.id, "sales-payouts-122026")
        self.assertEqual(card.title, "40 paid orders have not reached your bank yet")
        self.assertEqual(card.action_kind, "review_cod")
        self.assertEqual(card.action_label, "Open this month")
        payload = card.action_payload
        self.assertEqual(payload["count"], 40)
        self.assertEqual(len(payload["order_ids"]), 40)
        self.assertEqual(payload["order_ids"], sorted(payload["order_ids"]))
        self.assertEqual(payload["amount"], "42000.00")
        self.assertEqual(card.rupee_impact, Decimal("42000.00"))
        self.assertIn("This does not change your GST.", card.plain_reason)
        self.assertTrue(card.plain_reason.rstrip().endswith("This does not change your GST."))
        self.assertEqual(inbox.snapshot.money_at_risk_inr, Decimal("42000.00"))

    # 2
    def test_02_one_unsettled_order_uses_singular_title_and_order_number(self) -> None:
        exc = _exception(
            "PREPAID_UNSETTLED",
            amount="1050.00",
            order_id="#1005",
            narration=(
                "Prepaid order #1005 (Rs 1050.00) has no matching Razorpay bank settlement yet."
            ),
            source="razorpay",
        )
        ws = _workspace(exceptions=(exc,), brand_name="", brand_gstin="")
        inbox = build_founder_inbox(ws)
        cards = _sales_cards(inbox.items)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card.title, "Order #1005 has not reached your bank yet")
        self.assertEqual(card.action_payload["count"], 1)
        self.assertEqual(card.action_payload["order_ids"], ["#1005"])
        self.assertEqual(card.action_payload["order_id"], "#1005")
        self.assertIn("Prepaid order #1005", card.plain_reason)
        self.assertTrue(card.plain_reason.endswith("This does not change your GST."))

    # 3
    def test_03_three_orders_without_state_make_one_fix_orders_card(self) -> None:
        exceptions = tuple(
            _exception(
                "MISSING_BUYER_STATE",
                amount="52.50",
                order_id=f"#{2000 + idx}",
                narration=f"Order #{2000 + idx} has no delivery state, so Lemon cannot tell which GST applies.",
                metadata={"buyer_state": ""},
            )
            for idx in range(1, 4)
        )
        ws = _workspace(exceptions=exceptions, brand_name="", brand_gstin="")
        inbox = build_founder_inbox(ws)
        cards = _sales_cards(inbox.items)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card.id, "sales-state-122026")
        self.assertEqual(card.title, "3 orders have no delivery state")
        self.assertEqual(card.action_kind, "fix_orders")
        self.assertEqual(card.action_label, "Choose the state")
        self.assertEqual(card.action_payload["fix"], "buyer_state")
        self.assertEqual(card.action_payload["count"], 3)
        self.assertEqual(card.action_payload["order_ids"], ["#2001", "#2002", "#2003"])
        self.assertEqual(card.action_payload["amount"], "157.50")
        self.assertEqual(card.rupee_impact, Decimal("157.50"))
        self.assertIn("affected", card.rupee_impact_label)

    # 4
    def test_04_wrong_customer_gstin_three_lines_makes_one_card(self) -> None:
        rows = shopify_order(
            "#4001",
            "2026-12-05",
            "3150.00",
            "150.00",
            Notes=f"GSTIN: {INVALID_BUYER_GSTIN}",
            lines=[
                ("Cotton Tee", "1050.00", "TEE-1", 1),
                ("Cotton Tee 2", "1050.00", "TEE-2", 1),
                ("Cotton Tee 3", "1050.00", "TEE-3", 1),
            ],
            Tax_1_Name="GST 5%",
            Tax_1_Value="150.00",
        )
        saved = self._save_sales(
            rows,
            [shipment("#4001", "3150.00")],
            [payment("#4001", "3150.00")],
        )
        self.assertIn(saved.status_code, (200, 422), saved.text)
        inbox = self._inbox()
        cards = [
            item
            for item in inbox["items"]
            if item["id"] == "sales-customer_gstin-122026"
        ]
        self.assertEqual(len(cards), 1, [it["id"] for it in inbox["items"]])
        card = cards[0]
        self.assertEqual(card["action_kind"], "fix_orders")
        self.assertEqual(card["action_label"], "Correct the number")
        self.assertEqual(card["action_payload"]["fix"], "buyer_gstin")
        self.assertEqual(card["action_payload"]["count"], 1)
        self.assertEqual(len(card["action_payload"]["order_ids"]), 1)
        self.assertIn("4001", card["title"])
        self.assertIn("wrong customer GST number", card["title"])

    # 5
    def test_05_export_zero_tax_and_mixed_rate_refund_cards_have_fixes(self) -> None:
        self.store.upsert_sku_hsn_override(
            SKUHsnOverrideUpsertRequest(sku="TEE5", hsn_code="610910"),
            actor="test",
        )
        self.store.upsert_sku_hsn_override(
            SKUHsnOverrideUpsertRequest(sku="PRF18", hsn_code="330499"),
            actor="test",
        )
        rows: list[dict[str, str]] = []
        rows.extend(
            shopify_order(
                "#5001",
                "2026-12-05",
                "1050.00",
                "0.00",
                state="",
                country="US",
            )
        )
        rows.extend(
            shopify_order(
                "#5002",
                "2026-12-06",
                "1050.00",
                "0.00",
            )
        )
        rows.extend(
            shopify_order(
                "#5003",
                "2026-12-07",
                "2230.00",
                "230.00",
                status="partially_refunded",
                Refunded_Amount="1115.00",
                lines=[
                    ("Cotton Tee", "1050.00", "TEE5", 1),
                    ("Perfume", "1180.00", "PRF18", 1),
                ],
            )
        )
        saved = self._save_sales(
            rows,
            [
                shipment("#5001", "1050.00"),
                shipment("#5002", "1050.00"),
                shipment("#5003", "2230.00"),
            ],
            [
                payment("#5001", "1050.00"),
                payment("#5002", "1050.00"),
                payment("#5003", "2230.00"),
            ],
        )
        self.assertIn(saved.status_code, (200, 422), saved.text)
        inbox = self._inbox()
        by_fix = {
            item["action_payload"].get("fix"): item
            for item in inbox["items"]
            if item["action_kind"] == "fix_orders"
        }
        self.assertEqual(set(by_fix), {"export_choice", "zero_gst", "refund_item"})
        self.assertEqual(by_fix["export_choice"]["action_label"], "Choose with or without GST")
        self.assertIn("#5001", by_fix["export_choice"]["action_payload"]["order_ids"])
        self.assertEqual(by_fix["zero_gst"]["action_label"], "Check these orders")
        self.assertIn("#5002", by_fix["zero_gst"]["action_payload"]["order_ids"])
        self.assertEqual(by_fix["refund_item"]["action_label"], "Say what came back")
        self.assertIn("#5003", by_fix["refund_item"]["action_payload"]["order_ids"])

    # 6
    def test_06_tax_codes_card_follows_validate_hsn_digits_threshold(self) -> None:
        self._set_profile(turnover="80000000.00")
        rows: list[dict[str, str]] = []
        ship_rows: list[dict[str, str]] = []
        rzp_rows: list[dict[str, str]] = []
        for idx in range(12):
            oid = f"#600{idx:02d}"
            rows.extend(
                shopify_order(
                    oid,
                    f"2026-12-{idx + 1:02d}",
                    "1050.00",
                    "50.00",
                    Tax_1_Name="GST 5%",
                    Tax_1_Value="50.00",
                )
            )
            ship_rows.append(shipment(oid, "1050.00"))
            rzp_rows.append(payment(oid, "1050.00"))
        saved = self._save_sales(rows, ship_rows, rzp_rows)
        self.assertIn(saved.status_code, (200, 422), saved.text)
        inbox = self._inbox()
        cards = [
            item for item in inbox["items"] if item["id"] == "sales-tax_codes-122026"
        ]
        self.assertEqual(len(cards), 1, [it["id"] for it in inbox["items"]])
        card = cards[0]
        self.assertEqual(card["title"], "12 orders have products without a tax code")
        self.assertEqual(card["action_kind"], "add_tax_codes")
        self.assertEqual(card["action_label"], "Add tax codes")
        self.assertEqual(card["action_payload"]["count"], 12)
        self.assertEqual(len(card["action_payload"]["order_ids"]), 12)

        self._set_profile(turnover="15000000.00")
        inbox_small = self._inbox()
        self.assertFalse(
            any(
                item["id"] == "sales-tax_codes-122026"
                for item in inbox_small["items"]
            ),
            "B2C orders with blank HSN need no code below Rs 5 crore",
        )

    # 7
    def test_07_one_order_with_two_problems_has_two_cards_and_counts_risk_once(self) -> None:
        exceptions = (
            _exception(
                "MISSING_BUYER_STATE",
                amount="1050.00",
                order_id="#1005",
                narration="Order #1005 has no delivery state, so Lemon cannot tell which GST applies.",
            ),
            _exception(
                "PREPAID_UNSETTLED",
                amount="1050.00",
                order_id="#1005",
                narration="Prepaid order #1005 (Rs 1050.00) has no matching Razorpay settlement yet.",
                source="razorpay",
            ),
        )
        ws = _workspace(exceptions=exceptions, brand_name="", brand_gstin="")
        inbox = build_founder_inbox(ws)
        cards = _sales_cards(inbox.items)
        self.assertEqual(len(cards), 2)
        self.assertEqual(
            {card.action_payload["fix"] for card in cards if "fix" in card.action_payload},
            {"buyer_state"},
        )
        self.assertEqual(inbox.snapshot.money_at_risk_inr, Decimal("1050.00"))

    # 8
    def test_08_cod_pending_shows_only_cod_card_and_counts_once(self) -> None:
        rows = shopify_order(
            "#8001",
            "2026-12-05",
            "1050.00",
            "50.00",
            method="Cash on Delivery",
            Tax_1_Name="GST 5%",
            Tax_1_Value="50.00",
        )
        ship = shipment(
            "#8001",
            "1050.00",
            mode="COD",
            cod="1050.00",
        )
        saved = self._save_sales(rows, [ship], [])
        self.assertIn(saved.status_code, (200, 422), saved.text)
        inbox = self._inbox()
        sales_cards = [
            item for item in inbox["items"] if item["id"].startswith("sales-")
        ]
        self.assertEqual(
            [item["id"] for item in sales_cards], ["sales-cod-pending-122026"]
        )
        self.assertEqual(sales_cards[0]["rupee_impact"], "1050.00")
        self.assertEqual(Decimal(inbox["snapshot"]["money_at_risk_inr"]), Decimal("1050.00"))

    # 9
    def test_09_every_reconcile_code_has_plain_title_and_unknown_uses_fallback(self) -> None:
        source = (ROOT / "src" / "engine" / "reconcile_sales.py").read_text(encoding="utf-8")
        codes = sorted(set(re.findall(r'code="([A-Z0-9_]+)"', source)))
        self.assertGreaterEqual(len(codes), 40)
        owned = {
            "COD_REMITTANCE_PENDING",
            "SHIPROCKET_WEIGHT_DISCREPANCY",
        }
        for code in codes:
            with self.subTest(code=code):
                exc = _exception(
                    code,
                    amount="100.00",
                    order_id="#9001",
                    narration="This sale needs a check before filing.",
                )
                ws = _workspace(
                    exceptions=(exc,),
                    cod_pending_total="500.00",
                    weight_discrepancy_total="50.00",
                    brand_name="",
                    brand_gstin="",
                )
                inbox = build_founder_inbox(ws)
                cards = [
                    item
                    for item in inbox.items
                    if item.id.startswith("sales-")
                    and (
                        item.action_payload.get("code") == code
                        or (
                            code == "COD_REMITTANCE_PENDING"
                            and item.id == "sales-cod-pending-122026"
                        )
                        or (
                            code == "SHIPROCKET_WEIGHT_DISCREPANCY"
                            and item.id == "sales-weight-dispute-122026"
                        )
                    )
                ]
                self.assertTrue(cards, f"No card title for code {code}")
                for card in cards:
                    self.assertNotIn("_", card.title)
                    self.assertFalse(card.title.startswith("Check "))
                    self.assertNotIn("sales problem", card.title.lower())
                    self.assertNotIn("needs a check before filing", card.title)
                    if code not in owned:
                        self.assertNotIn("sales entr", card.title, "every code has its own title")
                        for word in set(code.split("_")) - {"GST"}:
                            self.assertNotIn(
                                word,
                                card.title,
                                f"Code word {word!r} in capitals leaked into title {card.title!r}",
                            )
        # Unknown code fallback for a group of three entries.
        unknown = tuple(
            _exception(
                "SOMETHING_NEW",
                amount="10.00",
                order_id=f"#{9100 + idx}",
                narration="A new sales problem needs a check.",
            )
            for idx in range(3)
        )
        inbox = build_founder_inbox(
            _workspace(exceptions=unknown, brand_name="", brand_gstin="")
        )
        cards = _sales_cards(inbox.items)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].title, "3 sales entries need a check")

    # 10
    def test_10_two_hundred_fifty_orders_caps_ids_but_keeps_real_count(self) -> None:
        exceptions = tuple(
            _exception(
                "MISSING_BUYER_STATE",
                amount="10.00",
                order_id=f"#{7000 + idx}",
                narration="Order has no delivery state.",
            )
            for idx in range(250)
        )
        ws = _workspace(exceptions=exceptions, brand_name="", brand_gstin="")
        inbox = build_founder_inbox(ws)
        card = _sales_cards(inbox.items)[0]
        self.assertEqual(card.action_payload["count"], 250)
        self.assertEqual(len(card.action_payload["order_ids"]), 200)
        self.assertEqual(card.action_payload["order_ids"], sorted(
            f"#{7000 + idx}" for idx in range(250)
        )[:200])
        self.assertEqual(card.action_payload["amount"], "2500.00")
        self.assertEqual(card.title, "250 orders have no delivery state")

    # 11
    def test_11_late_supplier_bill_card_has_two_choices(self) -> None:
        late = LateSupplierBill(
            bill_id="OCT-LF-55",
            vendor_name="Late Filer Pvt Ltd",
            invoice_no="LF/55",
            invoice_date=date(2026, 10, 20),
            gst=Decimal("5000.00"),
            return_period="122026",
        )
        ws = _workspace(late_bills=(late,), brand_name="", brand_gstin="")
        inbox = build_founder_inbox(ws)
        cards = [item for item in inbox.items if item.id == "late-credit-OCT-LF-55-122026"]
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card.title, "Late Filer Pvt Ltd reported an old bill only now")
        self.assertEqual(
            card.plain_reason,
            "Your October 2026 bill LF/55 has ₹5,000 GST. The supplier reported it "
            "in December 2026, so the credit is in that month's return. Did you claim "
            "it before?",
        )
        self.assertEqual(card.action_kind, "confirm_late_credit")
        self.assertEqual(card.action_label, "Not claimed before")
        self.assertEqual(
            card.action_payload,
            {
                "bill_id": "OCT-LF-55",
                "return_period": "122026",
                "vendor_name": "Late Filer Pvt Ltd",
                "invoice_no": "LF/55",
                "choices": [
                    {"label": "Not claimed before", "choice": "claim"},
                    {"label": "Already claimed", "choice": "already_claimed"},
                ],
            },
        )

    # 12
    def test_12_marketplace_problem_cards_titles_counts_and_cap(self) -> None:
        problems = [
            ReconciliationException(
                source="marketplace_sales",
                code="MARKETPLACE_RATE_UNCLEAR",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=Decimal("1050.00"),
                narration="Amazon invoice A-1 has an unclear GST rate, so it is not in the return yet.",
                metadata={"period": "122026", "invoice_number": "A-1"},
            ),
            ReconciliationException(
                source="marketplace_sales",
                code="MARKETPLACE_BUYER_GSTIN_INVALID",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=Decimal("1000.00"),
                narration="Amazon invoice A-2 has a customer GST number that is not valid.",
                metadata={"period": "122026", "invoice_number": "A-2"},
            ),
            ReconciliationException(
                source="marketplace_sales",
                code="MARKETPLACE_BUYER_GSTIN_INVALID",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=Decimal("500.00"),
                narration="Amazon invoice A-3 has a customer GST number that is not valid.",
                metadata={"period": "122026", "invoice_number": "A-3"},
            ),
            ReconciliationException(
                source="marketplace_sales",
                code="MARKETPLACE_STATE_MISSING",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=Decimal("700.00"),
                narration="7 more Amazon invoices have an unknown delivery state and are not in the return yet.",
                metadata={"period": "122026", "summary": True, "more_count": 7},
            ),
        ]

        def marketplace_inbox(found, *channels: str):
            month = WorkspaceSalesMonth(
                return_period="122026",
                marketplace_problems=tuple(found),
                marketplace_channels=channels,
            )
            return build_founder_inbox(
                _workspace(brand_name="", brand_gstin=""), sales_months=[month]
            )

        inbox = marketplace_inbox(problems, "amazon_in")
        cards = {
            item.action_payload["code"]: item
            for item in inbox.items
            if item.id.startswith("marketplace-")
        }
        self.assertEqual(
            set(cards),
            {
                "MARKETPLACE_RATE_UNCLEAR",
                "MARKETPLACE_BUYER_GSTIN_INVALID",
                "MARKETPLACE_STATE_MISSING",
            },
        )
        unclear = cards["MARKETPLACE_RATE_UNCLEAR"]
        self.assertEqual(unclear.title, "1 Amazon invoice has an unclear GST rate")
        self.assertEqual(unclear.id, "marketplace-marketplace_rate_unclear-122026")
        self.assertEqual(unclear.action_kind, "open_setup")
        self.assertEqual(unclear.action_label, "Open marketplace reports")
        self.assertEqual(unclear.action_payload["section"], "marketplaces")
        self.assertEqual(unclear.action_payload["channel"], "amazon_in")
        self.assertEqual(unclear.action_payload["return_period"], "122026")
        self.assertEqual(unclear.action_payload["count"], 1)
        self.assertEqual(unclear.rupee_impact, Decimal("1050.00"))
        self.assertEqual(unclear.rupee_impact_label, "₹1,050 affected")
        self.assertIn("unclear GST rate", unclear.plain_reason)
        wrong = cards["MARKETPLACE_BUYER_GSTIN_INVALID"]
        self.assertEqual(wrong.title, "2 Amazon invoices have a wrong customer GST number")
        self.assertEqual(wrong.action_payload["count"], 2)
        self.assertEqual(wrong.rupee_impact, Decimal("1500.00"))
        capped = cards["MARKETPLACE_STATE_MISSING"]
        self.assertEqual(capped.title, "7 Amazon invoices have no delivery state")
        self.assertEqual(capped.action_payload["count"], 7)
        self.assertEqual(capped.rupee_impact, Decimal("700.00"))

        # Two channels in the month read as "marketplace".
        multi = marketplace_inbox(problems[:1], "amazon_in", "flipkart")
        multi_card = next(
            it for it in multi.items if it.id.startswith("marketplace-")
        )
        self.assertEqual(multi_card.title, "1 marketplace invoice has an unclear GST rate")

        # Zero amount impact is None, never ₹0.
        zero_inbox = marketplace_inbox(
            [problems[0].model_copy(update={"amount_diff": ZERO})], "amazon_in"
        )
        zero_card = next(it for it in zero_inbox.items if it.id.startswith("marketplace-"))
        self.assertIsNone(zero_card.rupee_impact)

    # 13
    def test_13_foreign_food_and_landlord_texts_match_t5(self) -> None:
        eur = _stored_bill(
            _bill_draft(
                bill_id="EUR-1",
                vendor_name="Euro Software GmbH",
                vendor_gstin="",
                invoice_no="EU-120",
                currency="EUR",
                usd_amount=Decimal("120.00"),
                fx_rate=Decimal("105.20"),
                taxable_value=Decimal("12624.00"),
                cgst=ZERO,
                sgst=ZERO,
                igst=ZERO,
                total_amount=Decimal("12624.00"),
                founder_approved=False,
            )
        )
        food = _stored_bill(
            _bill_draft(
                bill_id="FOOD-1",
                vendor_name="Kerala Beverages LLP",
                vendor_gstin=VENDOR_GSTIN,
                invoice_no="KB/1",
                hsn_or_sac="996331",
                taxable_value=Decimal("1000.00"),
                cgst=Decimal("90.00"),
                sgst=Decimal("90.00"),
                total_amount=Decimal("1180.00"),
                founder_approved=False,
            )
        )
        landlord_draft = _bill_draft(
            bill_id="LAND-1",
            vendor_name="Suresh Patil (landlord)",
            vendor_gstin="",
            invoice_no="SP/1",
            description="Office rent for warehouse",
            hsn_or_sac="997212",
            taxable_value=Decimal("60000.00"),
            cgst=ZERO,
            sgst=ZERO,
            total_amount=Decimal("60000.00"),
            founder_approved=True,
        )
        landlord = _stored_bill(landlord_draft)
        ws = _workspace(
            pending_bills=(eur, food),
            verified_bills=(landlord,),
            g2b_safe=Decimal("100.00"),
            g2b_rcm_4a2=Decimal("40.00"),
            g2b_rcm_4a3=Decimal("60.00"),
        )
        inbox = build_founder_inbox(ws, as_of=date(2027, 1, 5))
        by_id = {item.id: item for item in inbox.items}

        eur_card = by_id["bill-EUR-1"]
        self.assertNotIn("$", eur_card.plain_reason)
        self.assertNotIn("$", eur_card.ca_technical_details)
        self.assertIn("EUR 120.00", eur_card.plain_reason)
        self.assertIn("GST to pay and claim back", eur_card.rupee_impact_label)
        self.assertIn("4(A)(2)", eur_card.ca_technical_details)
        self.assertIn("₹105.20 per EUR", eur_card.ca_technical_details)

        food_card = by_id["bill-FOOD-1"]
        self.assertEqual(
            food_card.title, "Is the Kerala Beverages LLP bill food or personal use?"
        )
        self.assertEqual(food_card.action_kind, "acknowledge_blocked")
        self.assertEqual(food_card.action_label, "Yes, save without GST credit")
        self.assertIn("4(B)(1)", food_card.ca_technical_details)
        self.assertNotIn("4(D)(1)", food_card.ca_technical_details)

        deadline_card = next(
            item for item in inbox.items if "GSTR3B" in item.id
        )
        self.assertIn("pay the reverse-charge GST in cash", deadline_card.plain_reason)
        self.assertNotIn("foreign software RCM", deadline_card.plain_reason)
        self.assertEqual(inbox.snapshot.bills_credit_safe_inr, Decimal("200.00"))

    # 14
    def test_14_same_state_twice_gives_same_ids_in_same_order(self) -> None:
        exceptions = (
            _exception("MISSING_BUYER_STATE", order_id="#1", narration="Order #1 has no state."),
            _exception(
                "PREPAID_UNSETTLED",
                order_id="#2",
                narration="Prepaid order #2 has no settlement.",
                source="razorpay",
            ),
            _exception("NON_INR_ORDER", order_id="#3", narration="Order #3 is in USD."),
        )
        ws = _workspace(exceptions=exceptions)
        first = build_founder_inbox(ws)
        second = build_founder_inbox(ws)
        self.assertEqual([it.id for it in first.items], [it.id for it in second.items])
        self.assertEqual(
            [it.id for it in first.items],
            [it.id for it in build_founder_inbox(ws).items],
        )
        ids = [it.id for it in first.items]
        self.assertEqual(len(ids), len(set(ids)))

    # 15
    def test_15_four_foreign_bill_cards_use_own_currency_and_never_rupee_zero(self) -> None:
        eur = _stored_bill(
            _bill_draft(
                bill_id="FX-EUR",
                vendor_name="Euro Software GmbH",
                vendor_gstin="",
                invoice_no="EUR-49",
                currency="EUR",
                usd_amount=Decimal("120.00"),
                fx_rate=Decimal("105.20"),
                taxable_value=Decimal("12624.00"),
                cgst=ZERO,
                sgst=ZERO,
                igst=ZERO,
                total_amount=Decimal("12624.00"),
                founder_approved=False,
            )
        )
        gbp = _stored_bill(
            _bill_draft(
                bill_id="FX-GBP",
                vendor_name="London Design Ltd",
                vendor_gstin="",
                invoice_no="GBP-20",
                currency="GBP",
                usd_amount=Decimal("20.00"),
                fx_rate=ZERO,
                taxable_value=ZERO,
                cgst=ZERO,
                sgst=ZERO,
                igst=ZERO,
                total_amount=ZERO,
                founder_approved=False,
            )
        )
        usd = _stored_bill(
            _bill_draft(
                bill_id="FX-USD",
                vendor_name="OpenAI LLC",
                vendor_gstin="",
                invoice_no="USD-49",
                invoice_date=None,
                currency="USD",
                usd_amount=Decimal("49.00"),
                fx_rate=ZERO,
                taxable_value=ZERO,
                cgst=ZERO,
                sgst=ZERO,
                igst=ZERO,
                total_amount=ZERO,
                founder_approved=False,
            )
        )
        jpy = _stored_bill(
            _bill_draft(
                bill_id="FX-JPY",
                vendor_name="Tokyo Cloud KK",
                vendor_gstin="",
                invoice_no="JP-5000",
                currency="JPY",
                usd_amount=Decimal("5000.00"),
                fx_rate=ZERO,
                taxable_value=ZERO,
                cgst=ZERO,
                sgst=ZERO,
                igst=ZERO,
                total_amount=Decimal("5000.00"),
                founder_approved=False,
            )
        )
        ws = _workspace(pending_bills=(eur, gbp, usd, jpy))
        inbox = build_founder_inbox(ws)
        by_id = {item.id: item for item in inbox.items}

        eur_card = by_id["bill-FX-EUR"]
        self.assertEqual(
            eur_card.title, "Confirm the EUR rate for the Euro Software GmbH bill"
        )
        self.assertEqual(eur_card.action_kind, "fix_bill_field")
        self.assertEqual(eur_card.action_label, "Confirm rate & save")
        self.assertEqual(eur_card.action_payload["field_label"], "1 EUR in rupees")
        self.assertEqual(
            eur_card.rupee_impact_label, "₹2,272.32 GST to pay and claim back"
        )
        self.assertIn("₹105.20 per EUR", eur_card.ca_technical_details)
        self.assertIn("4(A)(2)", eur_card.ca_technical_details)
        self.assertIn("FOREIGN_SAAS_RCM_REQUIRED", {
            e.code for e in eur.result.exceptions
        })
        self.assertIn(
            "This bill is from outside India",
            eur_card.plain_reason,
        )
        self.assertIn("EUR 120.00", eur_card.plain_reason)

        gbp_card = by_id["bill-FX-GBP"]
        self.assertEqual(
            gbp_card.title, "Type the GBP rate for the London Design Ltd bill"
        )
        self.assertEqual(gbp_card.action_kind, "fix_bill_field")
        self.assertEqual(gbp_card.action_label, "Save the rate")
        self.assertEqual(gbp_card.action_payload["missing_field"], "fx_rate")
        self.assertEqual(gbp_card.action_payload["field_label"], "1 GBP in rupees")
        self.assertEqual(gbp_card.action_payload["current_value"], "")
        self.assertIsNone(gbp_card.rupee_impact)
        self.assertEqual(gbp_card.rupee_impact_label, "GBP 20.00")
        self.assertIn("no rate yet", gbp_card.ca_technical_details)
        self.assertIn("4(A)(2)", gbp_card.ca_technical_details)

        usd_card = by_id["bill-FX-USD"]
        self.assertEqual(usd_card.title, "Type the invoice date of the OpenAI LLC bill")
        self.assertEqual(usd_card.action_kind, "edit_bill")
        self.assertEqual(usd_card.action_label, "Fix this bill")
        self.assertIsNone(usd_card.rupee_impact)
        self.assertEqual(usd_card.rupee_impact_label, "USD 49.00")
        self.assertIn("Type the invoice date first", usd_card.plain_reason)
        self.assertIn("no rate yet", usd_card.ca_technical_details)

        jpy_card = by_id["bill-FX-JPY"]
        self.assertEqual(jpy_card.title, "Type the rupee amount of the Tokyo Cloud KK bill")
        self.assertEqual(jpy_card.action_kind, "edit_bill")
        self.assertEqual(jpy_card.action_label, "Fix this bill")
        self.assertIsNone(jpy_card.rupee_impact)
        self.assertEqual(jpy_card.rupee_impact_label, "JPY 5000.00")
        self.assertIn("This bill is in JPY", jpy_card.plain_reason)
        self.assertIn("no rate yet", jpy_card.ca_technical_details)

        for item, currency in (
            (eur_card, "EUR"),
            (gbp_card, "GBP"),
            (usd_card, "USD"),
            (jpy_card, "JPY"),
        ):
            texts = " ".join(
                [
                    item.title,
                    item.plain_reason,
                    item.rupee_impact_label,
                    item.ca_technical_details,
                ]
            )
            self.assertNotIn("₹0", texts, item.id)
            if currency != "USD":
                self.assertNotIn("$", texts, item.id)

    # 16
    def test_16_bill_without_total_and_without_invoice_number_shows_total_card(self) -> None:
        bad = _stored_bill(
            _bill_draft(
                bill_id="NO-TOTAL",
                invoice_no="",
                taxable_value=ZERO,
                cgst=ZERO,
                sgst=ZERO,
                total_amount=ZERO,
                founder_approved=False,
            )
        )
        ws = _workspace(pending_bills=(bad,), brand_name="", brand_gstin="")
        inbox = build_founder_inbox(ws)
        card = next(item for item in inbox.items if item.id == "bill-NO-TOTAL")
        self.assertEqual(card.title, "Type the total of the Test Vendor Pvt Ltd bill")
        self.assertEqual(card.action_kind, "edit_bill")
        self.assertEqual(card.action_label, "Fix this bill")
        self.assertIn("could not find the total", card.plain_reason)

    # 17
    def test_17_verified_landlord_cgst_sgst_rcm_shows_gstr3b_cash_deadline_text(self) -> None:
        landlord = _stored_bill(
            _bill_draft(
                bill_id="LAND-VERIFIED",
                vendor_name="Suresh Patil (landlord)",
                vendor_gstin="",
                invoice_no="SP/2",
                description="Office rent for warehouse",
                hsn_or_sac="997212",
                taxable_value=Decimal("60000.00"),
                cgst=ZERO,
                sgst=ZERO,
                total_amount=Decimal("60000.00"),
                founder_approved=True,
            )
        )
        self.assertEqual(landlord.result.rcm_igst_payable, ZERO)
        self.assertGreater(landlord.result.rcm_cgst_payable, ZERO)
        self.assertGreater(landlord.result.rcm_sgst_payable, ZERO)
        ws = _workspace(
            verified_bills=(landlord,),
            verified_rcm_igst_payable="0.00",
        )
        inbox = build_founder_inbox(ws, as_of=date(2027, 1, 5))
        deadline_card = next(
            item
            for item in inbox.items
            if item.category.value == "deadline" and "GSTR3B" in item.id
        )
        self.assertIn("pay the reverse-charge GST in cash", deadline_card.plain_reason)
        self.assertNotIn("foreign software RCM", deadline_card.plain_reason)

    # 18
    def test_18_restaurant_bill_question_and_button(self) -> None:
        restaurant = _stored_bill(
            _bill_draft(
                bill_id="REST-1",
                vendor_name="Cafe Spice Restaurant",
                vendor_gstin=VENDOR_GSTIN,
                invoice_no="CS/1",
                hsn_or_sac="996331",
                taxable_value=Decimal("1000.00"),
                cgst=Decimal("90.00"),
                sgst=Decimal("90.00"),
                total_amount=Decimal("1180.00"),
                founder_approved=False,
            )
        )
        self.assertTrue(restaurant.result.sec_17_5_blocked)
        ws = _workspace(pending_bills=(restaurant,), brand_name="", brand_gstin="")
        inbox = build_founder_inbox(ws)
        card = next(item for item in inbox.items if item.id == "bill-REST-1")
        self.assertEqual(
            card.title, "Is the Cafe Spice Restaurant bill food or personal use?"
        )
        self.assertEqual(card.action_kind, "acknowledge_blocked")
        self.assertEqual(card.action_label, "Yes, save without GST credit")
        narration = next(
            e.narration
            for e in restaurant.result.exceptions
            if e.code == "SEC_17_5_BLOCKED_CREDIT"
        )
        self.assertEqual(card.plain_reason, narration)

    # Extra T4 edge cases
    def _save_month(self, order_id: str, day: str, *, state: str) -> None:
        rows = shopify_order(order_id, day, "1050.00", "50.00", state=state)
        saved = self._save_sales(
            rows, [shipment(order_id, "1050.00")], [payment(order_id, "1050.00")]
        )
        self.assertIn(saved.status_code, (200, 422), saved.text)

    def _state_cards(self, inbox: dict) -> list[tuple[str, str]]:
        return [
            (item["id"], item["title"])
            for item in inbox["items"]
            if item["action_payload"].get("fix") == "buyer_state"
        ]

    # 19
    def test_19_open_problems_of_every_month_are_listed(self) -> None:
        self._save_month("#1", "2026-12-05", state="")
        self.assertEqual(
            self._state_cards(self._inbox()),
            [("sales-state-122026", "Order #1 has no delivery state")],
        )
        self._save_month("#2", "2026-10-05", state="")
        both = self._inbox()
        self.assertEqual(
            self._state_cards(both),
            [
                ("sales-state-122026", "Order #1 has no delivery state (December 2026)"),
                ("sales-state-102026", "Order #2 has no delivery state (October 2026)"),
            ],
        )
        self.assertEqual(Decimal(both["snapshot"]["money_at_risk_inr"]), Decimal("100.00"))
        only_october = self._inbox(return_period="102026")
        self.assertEqual(
            self._state_cards(only_october),
            [("sales-state-102026", "Order #2 has no delivery state")],
        )

    # 20
    def test_20_all_saved_months_are_read_newest_first(self) -> None:
        for number, month in enumerate(("06", "07", "08", "09"), 1):
            self._save_month(f"#{number}", f"2026-{month}-05", state="" if month == "06" else "MH")
        read = [month.return_period for month in self.store.list_sales_months()]
        self.assertEqual(read, ["092026", "082026", "072026", "062026"])
        read = [month.return_period for month in self.store.list_sales_months(selected="072026")]
        self.assertEqual(read, ["092026", "082026", "072026", "062026"])
        self.assertEqual(len(self.store.list_sales_months(limit=1)), 1)

    # 21
    def test_21_unreadable_month_is_reported_and_not_hidden(self) -> None:
        self._save_month("#1", "2026-12-05", state="")
        with self.store._write_tx() as conn:
            conn.execute("UPDATE sales_recon_runs SET summary_json = '{broken'")
        with self.assertRaises(SavedDataUnreadableError):
            self.store.list_sales_months()

    # 24
    def test_24_month_with_only_marketplace_sales_has_its_cards(self) -> None:
        report = amazon_csv(
            [
                amazon_row(invoice="A-1", invoice_date="05/12/2026"),
                amazon_row(invoice="A-2", invoice_date="06/12/2026", cgst="55.00", sgst="55.00"),
            ]
        )
        resp = self.client.post(
            "/api/v1/multichannel/import-csv",
            headers=self.headers,
            json={
                "channel": "amazon_in",
                "tax_report_csv": report,
                "settlement_csv": "",
                "brand_name": "Audit Brand",
                "recon_date": "2027-01-15",
            },
        )
        self.assertIn(resp.status_code, (200, 422), resp.text)
        cards = [item for item in self._inbox()["items"] if item["id"].startswith("marketplace-")]
        self.assertEqual(
            [(card["title"], card["rupee_impact_label"]) for card in cards],
            [("1 Amazon invoice has an unclear GST rate", "₹1,000 affected")],
        )

    # 25
    def test_25_sample_order_can_be_corrected_like_an_uploaded_one(self) -> None:
        seeded = self.client.post("/api/v1/workspace/seed-sample", headers=self.headers)
        self.assertEqual(seeded.status_code, 200, seeded.text)
        fixes = [i for i in self._inbox()["items"] if i["action_kind"] == "fix_orders"]
        self.assertEqual(
            [(i["title"], i["action_payload"]["order_ids"]) for i in fixes],
            [("Order 1004 has a wrong customer GST number", ["1004"])],
        )
        saved = self.client.post(
            "/api/v1/workspace/sales/order-fixes",
            headers=self.headers,
            json={"fixes": [{"order_id": "1004", "no_buyer_gstin": True}]},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(
            [i["title"] for i in self._inbox()["items"] if i["action_kind"] == "fix_orders"], []
        )

    # 26
    def test_26_loading_the_sample_again_starts_fresh_and_backs_up_only_own_changes(self) -> None:
        def seed_and_count_backups() -> int:
            seeded = self.client.post("/api/v1/workspace/seed-sample", headers=self.headers)
            self.assertEqual(seeded.status_code, 200, seeded.text)
            names = [backup.name for backup in list_auto_backups(self.store.db_path)]
            return sum("before_sample_refresh" in name for name in names)

        self.assertEqual(seed_and_count_backups(), 0)
        self.assertEqual(seed_and_count_backups(), 0, "the sample's own orders are not founder books")
        self._save_month("#9", "2026-12-20", state="")
        self.assertEqual(seed_and_count_backups(), 1)
        orders = self.client.get(
            "/api/v1/workspace/sales/orders", params={"return_period": "122026"}
        ).json()
        self.assertNotIn("#9", str(orders))

    # 22
    def test_22_deadlines_count_from_today(self) -> None:
        # The last sales upload was on 31 December. Lemon is opened on 9 January.
        inbox = build_founder_inbox(_workspace(), as_of=date(2027, 1, 9))
        deadlines = [item for item in inbox.items if item.category.value == "deadline"]
        titles = [item.title for item in deadlines]
        labels = [item.rupee_impact_label for item in deadlines]
        self.assertTrue(any(label.endswith("in 2 days") for label in labels), labels)
        with patch("src.engine.founder_inbox.default_today_ist", return_value=date(2027, 1, 9)):
            today = build_founder_inbox(_workspace())
        self.assertEqual(
            titles, [item.title for item in today.items if item.category.value == "deadline"]
        )

    # 27
    def test_27_month_figures_belong_to_that_month(self) -> None:
        self._save_month("#1", "2026-12-05", state="MH")
        december = self._inbox(return_period="122026")["snapshot"]
        october = self._inbox(return_period="102026")["snapshot"]
        self.assertGreater(Decimal(december["money_in_inr"]), Decimal("0"))
        self.assertEqual(Decimal(october["money_in_inr"]), Decimal("0"))
        self.assertEqual(october["pending_count"], 0)

    # 28
    def test_28_without_the_credit_file_only_self_paid_gst_is_credit(self) -> None:
        def bill(bill_id: str, *, is_rcm: bool, credit: str) -> StoredPurchaseBill:
            draft = PurchaseBillDraft(bill_id=bill_id, vendor_name="Vendor")
            result = reconcile_purchase_bill_batch([draft]).bills[0].model_copy(
                update={
                    "safe_end_state": SafeEndState.AUTO_VERIFIED,
                    "is_rcm": is_rcm,
                    "eligible_goods_itc": Decimal("0.00"),
                    "eligible_services_itc": Decimal(credit),
                }
            )
            return StoredPurchaseBill(bill_id=bill_id, draft=draft, result=result, updated_at="")

        ws = _workspace().model_copy(
            update={
                "verified_bills": (
                    bill("B-1", is_rcm=False, credit="900.00"),
                    bill("B-2", is_rcm=True, credit="180.00"),
                )
            }
        )
        self.assertEqual(
            build_founder_inbox(ws).snapshot.bills_credit_safe_inr, Decimal("180.00")
        )

    # 31
    def test_31_what_is_due_in_the_next_days_comes_first(self) -> None:
        self._save_month("#1", "2026-12-05", state="")
        ws = self.store.get_workspace_state()
        december = build_founder_inbox(ws, as_of=date(2026, 12, 23)).items
        january = build_founder_inbox(ws, as_of=date(2027, 1, 17)).items
        self.assertEqual(december[0].id, "sales-state-122026")
        self.assertEqual(
            [item.id for item in january[:2]], ["deadline-GST-GSTR3B-122026", "sales-state-122026"]
        )
        for items in (december, january):
            urgent = [item.urgency.value == "high" for item in items]
            self.assertEqual(urgent, sorted(urgent, reverse=True))
            self.assertIn(False, urgent)

    # 29
    def test_29_deadlines_open_the_month_they_are_for(self) -> None:
        inbox = build_founder_inbox(_workspace(), as_of=date(2027, 1, 9))
        months = {
            item.id: item.action_payload["return_period"]
            for item in inbox.items
            if item.action_kind == "open_filing"
        }
        self.assertEqual(months["deadline-GST-GSTR1-122026"], "122026")
        self.assertEqual(months["deadline-GST-GSTR3B-122026"], "122026")
        shown = {item.id: (item.title, item.rupee_impact_label) for item in inbox.items}
        self.assertEqual(
            shown["deadline-GST-GSTR1-122026"],
            ("File your sales return, GSTR-1 (Dec 2026)", "11 Jan 2027, in 2 days"),
        )
        self.assertEqual(
            shown["deadline-GST-IMS-122026"][0], "Check your supplier bills (Dec 2026)"
        )
        last_day = build_founder_inbox(_workspace(), as_of=date(2027, 1, 11))
        self.assertIn(
            "11 Jan 2027, today", [item.rupee_impact_label for item in last_day.items]
        )

    # 30
    def test_30_month_with_only_marketplace_sales_can_be_selected(self) -> None:
        report = amazon_csv([amazon_row(invoice="A-1", invoice_date="05/09/2026")])
        resp = self.client.post(
            "/api/v1/multichannel/import-csv",
            headers=self.headers,
            json={"channel": "amazon_in", "tax_report_csv": report, "brand_name": "Audit Brand"},
        )
        self.assertIn(resp.status_code, (200, 422), resp.text)
        state = self.client.get("/api/v1/workspace/state").json()
        self.assertEqual(state["available_return_periods"], ["092026"])

    # 23
    def test_23_only_problems_that_change_the_return_are_urgent(self) -> None:
        codes = {
            "MISSING_BUYER_STATE": "high",
            "ILLEGAL_GST_RATE_SLAB": "high",
            "PREPAID_UNSETTLED": "normal",
            "SHIPPING_WITHOUT_GST": "normal",
        }
        inbox = build_founder_inbox(
            _workspace(
                exceptions=tuple(_exception(code, order_id=f"#{code}") for code in codes),
                brand_name="",
                brand_gstin="",
            )
        )
        cards = {item.action_payload["code"]: item for item in _sales_cards(inbox.items)}
        self.assertEqual({code: card.urgency.value for code, card in cards.items()}, codes)
        self.assertIn("This does not change your GST.", cards["PREPAID_UNSETTLED"].plain_reason)
        self.assertNotIn("does not change", cards["SHIPPING_WITHOUT_GST"].plain_reason)

    def test_risk_without_order_ids_counts_once_per_awb_payment_or_narration(self) -> None:
        exceptions = (
            _exception("COD_SHORT_REMITTANCE", amount="100.00", awb="AWB1", narration="Short 1"),
            _exception("COD_SHORT_REMITTANCE", amount="120.00", awb="AWB1", narration="Short 1b"),
            _exception("COD_SHORT_REMITTANCE", amount="80.00", awb="AWB2", narration="Short 2"),
            _exception("COD_REMITTANCE_PENDING", amount="100.00", awb="AWB3", narration="Pending"),
            _exception("UNMATCHED_RAZORPAY_SETTLEMENT", amount="60.00", entity_id="pay_1", narration="Orphan 1"),
            _exception("UNMATCHED_RAZORPAY_SETTLEMENT", amount="70.00", entity_id="pay_1", narration="Orphan 1b"),
            _exception("UTR_DATE_MISMATCH", amount="40.00", narration="Same narration"),
            _exception("UTR_DATE_MISMATCH", amount="45.00", narration="Same narration"),
        )
        ws = _workspace(
            exceptions=exceptions,
            cod_pending_total="500.00",
            brand_name="",
            brand_gstin="",
        )
        inbox = build_founder_inbox(ws)
        # 500 COD pending + max(AWB1)=120 + AWB2=80 + pay_1=70 + narration=45 = 815
        self.assertEqual(inbox.snapshot.money_at_risk_inr, Decimal("815.00"))


if __name__ == "__main__":
    unittest.main()
