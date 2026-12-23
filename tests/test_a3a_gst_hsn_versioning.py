"""Golden tests for Sprint A3a: exact CGST == SGST invariant & effective-date HSN rate engine."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.api.main import app, set_workspace_store
from src.db.migrations import LATEST_SCHEMA_VERSION, get_schema_version
from src.db.store import WorkspaceStore
from src.engine.gst import (
    GST_INCEPTION_DATE,
    HSN_CATALOG_PATH,
    UNIFORM_4DIGIT_HEADINGS,
    compute_apparel_gst,
    compute_d2c_gst,
    get_gst_state_display,
    load_hsn_catalog,
    lookup_hsn,
    resolve_hsn_for_date,
)
from src.engine.invoices import generate_rule46_invoice
from src.schema import (
    CompanyCreateRequest,
    MultiSlabCheckRequest,
    MultiSlabItemInput,
    PurchaseBillDraft,
    Rule46InvoiceRequest,
    SKUHsnOverrideUpsertRequest,
    SafeEndState,
    TaxSupplyType,
    TriageBucket,
)

ZERO = Decimal("0.00")
BANNED_SPLIT_SIBLINGS = ("340130", "330590", "220299", "481940")


def _single_item_request(
    *,
    hsn_code: str,
    mrp: str,
    supply_date: date | None = None,
    sku: str = "SKU-1",
    description: str = "Test Item",
    seller_state: str = "MH",
    buyer_state: str = "MH",
) -> MultiSlabCheckRequest:
    return MultiSlabCheckRequest(
        seller_state=seller_state,
        buyer_state=buyer_state,
        supply_date=supply_date,
        items=[
            MultiSlabItemInput(
                sku=sku,
                description=description,
                hsn_code=hsn_code,
                quantity=Decimal("1"),
                mrp_inclusive=Decimal(mrp),
            )
        ],
    )


def _contains_float(value: object) -> bool:
    if isinstance(value, float):
        return True
    if isinstance(value, dict):
        return any(_contains_float(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_float(v) for v in value)
    return False


setUpModule = hold_december_2026


class TestA3aStateNormalizationAndCGSTInvariant(unittest.TestCase):
    def test_state_normalization_names_codes_and_gst_prefixes(self) -> None:
        pairs = [
            ("Maharashtra", "MH"),
            ("27", "Maharashtra"),
            ("Karnataka", "KA"),
            ("Orissa", "OD"),
            ("Telangana", "TG"),
        ]
        for seller, buyer in pairs:
            with self.subTest(seller=seller, buyer=buyer):
                res = compute_apparel_gst(
                    Decimal("1999.00"), ZERO, seller, buyer
                )
                self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
                self.assertEqual(res.supply_type, TaxSupplyType.INTRA_STATE)
                self.assertEqual(res.igst, ZERO)
                self.assertEqual(res.cgst, res.sgst)
                self.assertEqual(
                    res.taxable_value + res.cgst + res.sgst, res.paid_amount
                )

        # 2-digit GST prefix across different states is correctly INTER_STATE.
        inter = compute_apparel_gst(Decimal("1999.00"), ZERO, "27", "29")
        self.assertEqual(inter.supply_type, TaxSupplyType.INTER_STATE)
        self.assertEqual(inter.cgst, ZERO)
        self.assertEqual(inter.sgst, ZERO)
        self.assertEqual(inter.igst, inter.total_tax)
        self.assertEqual(inter.taxable_value + inter.igst, inter.paid_amount)

        self.assertEqual(get_gst_state_display("27"), "Maharashtra (27)")

        for bad_seller, bad_buyer in (("Atlantis", "MH"), ("", "MH"), ("MH", "ZZ")):
            with self.subTest(bad_seller=bad_seller, bad_buyer=bad_buyer):
                bad = compute_apparel_gst(
                    Decimal("1999.00"), ZERO, bad_seller, bad_buyer
                )
                self.assertEqual(bad.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
                self.assertEqual(bad.triage_bucket, TriageBucket.A)
                self.assertTrue(bad.warnings)

    def test_exact_cgst_equals_sgst_on_odd_paise_boundaries_and_dead_zone(self) -> None:
        cases = [
            ("1.00", "0.00", date(2026, 1, 10)),
            ("0.01", "0.00", date(2026, 1, 10)),
            ("0.03", "0.00", date(2026, 1, 10)),
            ("99.99", "0.00", date(2026, 1, 10)),
            ("1999.00", "0.00", date(2026, 1, 10)),
            ("2799.00", "0.00", date(2026, 1, 10)),  # GST 2.0 dead zone
            ("2999.00", "449.85", date(2026, 1, 10)),  # intra-state coupon cliff
            ("1500.00", "0.00", date(2025, 8, 15)),  # pre-GST 2.0 12% slab
        ]
        for mrp, discount, supply_date in cases:
            with self.subTest(mrp=mrp, discount=discount, supply_date=supply_date):
                res = compute_apparel_gst(
                    Decimal(mrp),
                    Decimal(discount),
                    "MH",
                    "MH",
                    supply_date=supply_date,
                )
                self.assertEqual(res.cgst, res.sgst)
                self.assertEqual(res.igst, ZERO)
                self.assertEqual(
                    res.taxable_value + res.cgst + res.sgst,
                    res.paid_amount,
                )
                self.assertEqual(res.paid_amount, Decimal(mrp) - Decimal(discount))

        # 200+ consecutive paise values must NEVER violate CGST == SGST or paid decomposition.
        for offset in range(250):
            paid = Decimal("100.00") + Decimal(offset) * Decimal("0.01")
            res = compute_apparel_gst(paid, ZERO, "MH", "MH")
            self.assertEqual(res.cgst, res.sgst, f"CGST != SGST at paid={paid}")
            self.assertEqual(res.igst, ZERO, f"IGST leaked intra-state at paid={paid}")
            self.assertEqual(
                res.taxable_value + res.cgst + res.sgst,
                paid,
                f"Paid decomposition mismatch at paid={paid}",
            )

        # Inter-state taxable + IGST decomposition across consecutive paise too.
        for offset in range(60):
            paid = Decimal("50.00") + Decimal(offset) * Decimal("0.01")
            res = compute_apparel_gst(paid, ZERO, "MH", "KA")
            self.assertEqual(res.cgst, ZERO)
            self.assertEqual(res.sgst, ZERO)
            self.assertEqual(res.taxable_value + res.igst, paid)


class TestA3aEffectiveDateVersioning(unittest.TestCase):
    def test_apparel_pre_gst2_vs_gst2_rates_cliffs_and_dead_zones(self) -> None:
        # Pre-GST 2.0 (Notification 01/2017): > Rs 1,000 pre-tax -> 12%, <= Rs 1,000 -> 5%.
        pre_high = compute_apparel_gst(
            Decimal("1500.00"), ZERO, "MH", "MH", supply_date=date(2025, 8, 15)
        )
        self.assertEqual(pre_high.gst_rate, Decimal("0.12"))
        self.assertEqual(pre_high.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(pre_high.cgst, pre_high.sgst)
        self.assertEqual(pre_high.metadata.get("regime"), "pre_gst_2_0")
        self.assertEqual(pre_high.metadata.get("supply_date"), "2025-08-15")

        pre_low = compute_apparel_gst(
            Decimal("999.00"), ZERO, "MH", "MH", supply_date=date(2025, 8, 15)
        )
        self.assertEqual(pre_low.gst_rate, Decimal("0.05"))
        self.assertEqual(pre_low.safe_end_state, SafeEndState.AUTO_VERIFIED)

        pre_dead = compute_apparel_gst(
            Decimal("1099.00"), ZERO, "MH", "MH", supply_date=date(2025, 8, 15)
        )
        self.assertEqual(pre_dead.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(pre_dead.metadata.get("dead_zone"))
        self.assertEqual(pre_dead.metadata.get("regime"), "pre_gst_2_0")
        self.assertEqual(pre_dead.cgst, pre_dead.sgst)

        pre_cliff = compute_apparel_gst(
            Decimal("1299.00"), Decimal("300.00"), "MH", "MH", supply_date=date(2025, 8, 15)
        )
        self.assertEqual(pre_cliff.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(pre_cliff.metadata.get("coupon_cliff"))
        self.assertEqual(pre_cliff.gst_rate, Decimal("0.05"))
        self.assertGreater(pre_cliff.over_tax_risk, ZERO)
        self.assertEqual(pre_cliff.cgst, pre_cliff.sgst)

        # GST 2.0 effective 2025-09-22 and default supply_date=None.
        post_low = compute_apparel_gst(
            Decimal("1500.00"), ZERO, "MH", "MH", supply_date=date(2025, 9, 22)
        )
        self.assertEqual(post_low.gst_rate, Decimal("0.05"))
        self.assertEqual(post_low.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(post_low.metadata.get("regime"), "gst_2_0")
        self.assertEqual(post_low.metadata.get("supply_date"), "2025-09-22")
        default_low = compute_apparel_gst(Decimal("1500.00"), ZERO, "MH", "MH")
        self.assertEqual(default_low.gst_rate, Decimal("0.05"))
        self.assertEqual(default_low.metadata.get("regime"), "gst_2_0")
        self.assertNotIn("supply_date", default_low.metadata)

        post_dead = compute_apparel_gst(
            Decimal("2799.00"), ZERO, "MH", "MH", supply_date=date(2025, 9, 22)
        )
        self.assertEqual(post_dead.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(post_dead.metadata.get("dead_zone"))
        self.assertEqual(post_dead.metadata.get("regime"), "gst_2_0")
        self.assertEqual(post_dead.cgst, post_dead.sgst)

    def test_pre_inception_dates_hard_block_for_apparel_and_d2c(self) -> None:
        pre_day = date(2017, 6, 30)
        apparel = compute_apparel_gst(
            Decimal("1500.00"), ZERO, "MH", "MH", supply_date=pre_day
        )
        self.assertEqual(apparel.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertEqual(apparel.triage_bucket, TriageBucket.A)
        self.assertIn(
            "Supply date precedes India GST inception (2017-07-01).",
            apparel.warnings,
        )
        self.assertIsNone(lookup_hsn("610910", supply_date=pre_day))

        d2c = compute_d2c_gst(
            _single_item_request(
                hsn_code="610910", mrp="1500.00", supply_date=pre_day
            )
        )
        self.assertEqual(d2c.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("PRE_GST_SUPPLY_DATE", {e.code for e in d2c.exceptions})
        self.assertEqual(d2c.supply_date, pre_day)

    def test_lookup_hsn_and_d2c_gst_effective_rates_across_transitions(self) -> None:
        pre = date(2025, 8, 15)
        post = date(2025, 9, 22)

        # 330510 Shampoo 18% -> 5%
        self.assertEqual(lookup_hsn("330510", supply_date=pre).flat_rate, Decimal("0.18"))
        self.assertEqual(lookup_hsn("330510", supply_date=post).flat_rate, Decimal("0.05"))
        res_shampoo_pre = compute_d2c_gst(
            _single_item_request(hsn_code="330510", mrp="500.00", supply_date=pre)
        )
        self.assertEqual(res_shampoo_pre.items[0].gst_rate, Decimal("0.18"))
        self.assertEqual(res_shampoo_pre.safe_end_state, SafeEndState.AUTO_VERIFIED)
        res_shampoo_post = compute_d2c_gst(
            _single_item_request(hsn_code="330510", mrp="500.00", supply_date=post)
        )
        self.assertEqual(res_shampoo_post.items[0].gst_rate, Decimal("0.05"))
        self.assertEqual(res_shampoo_post.supply_date, post)

        # 340111 Soap 18% -> 5%
        self.assertEqual(lookup_hsn("340111", supply_date=pre).flat_rate, Decimal("0.18"))
        self.assertEqual(lookup_hsn("340111", supply_date=post).flat_rate, Decimal("0.05"))
        # 190531 Biscuits 18% -> 5%
        self.assertEqual(lookup_hsn("190531", supply_date=pre).flat_rate, Decimal("0.18"))
        self.assertEqual(lookup_hsn("190531", supply_date=post).flat_rate, Decimal("0.05"))
        # 210690 Namkeen 12% -> 5%
        self.assertEqual(lookup_hsn("210690", supply_date=pre).flat_rate, Decimal("0.12"))
        self.assertEqual(lookup_hsn("210690", supply_date=post).flat_rate, Decimal("0.05"))
        # 220210 Aerated beverages 28% -> 40%
        self.assertEqual(lookup_hsn("220210", supply_date=pre).flat_rate, Decimal("0.28"))
        self.assertEqual(lookup_hsn("220210", supply_date=post).flat_rate, Decimal("0.40"))
        res_aerated = compute_d2c_gst(
            _single_item_request(hsn_code="220210", mrp="100.00", supply_date=post)
        )
        self.assertEqual(res_aerated.items[0].gst_rate, Decimal("0.40"))

        # 481910 Cartons: 12% -> 18% -> 12% -> 5%
        carton_checks = [
            (date(2017, 7, 1), "0.12"),
            (date(2021, 9, 30), "0.12"),
            (date(2021, 10, 1), "0.18"),
            (date(2024, 7, 14), "0.18"),
            (date(2024, 7, 15), "0.12"),
            (date(2025, 9, 21), "0.12"),
            (date(2025, 9, 22), "0.05"),
            (None, "0.05"),
        ]
        for dt, expected_rate in carton_checks:
            self.assertEqual(
                lookup_hsn("481910", supply_date=dt).flat_rate,
                Decimal(expected_rate),
                f"481910 mismatch on {dt}",
            )
        res_carton_pre = compute_d2c_gst(
            _single_item_request(
                hsn_code="481910", mrp="1000.00", supply_date=date(2024, 8, 1)
            )
        )
        self.assertEqual(res_carton_pre.items[0].gst_rate, Decimal("0.12"))

        # 640299 Footwear: 5%/18% pre-2022 -> 12% flat 2022-2025 -> 5%/18% GST 2.0
        res_shoe_cheap_2020 = compute_d2c_gst(
            _single_item_request(
                hsn_code="640299", mrp="999.00", supply_date=date(2020, 1, 1)
            )
        )
        self.assertEqual(res_shoe_cheap_2020.items[0].gst_rate, Decimal("0.05"))
        res_shoe_premium_2020 = compute_d2c_gst(
            _single_item_request(
                hsn_code="640299", mrp="1500.00", supply_date=date(2020, 1, 1)
            )
        )
        self.assertEqual(res_shoe_premium_2020.items[0].gst_rate, Decimal("0.18"))
        res_shoe_2022 = compute_d2c_gst(
            _single_item_request(
                hsn_code="640299", mrp="1500.00", supply_date=date(2022, 6, 1)
            )
        )
        self.assertEqual(res_shoe_2022.items[0].gst_rate, Decimal("0.18"))
        res_shoe_2022_low = compute_d2c_gst(
            _single_item_request(
                hsn_code="640299", mrp="999.00", supply_date=date(2022, 6, 1)
            )
        )
        self.assertEqual(res_shoe_2022_low.items[0].gst_rate, Decimal("0.12"))
        res_shoe_low_2026 = compute_d2c_gst(
            _single_item_request(
                hsn_code="640299", mrp="1500.00", supply_date=date(2026, 1, 1)
            )
        )
        self.assertEqual(res_shoe_low_2026.items[0].gst_rate, Decimal("0.05"))
        res_shoe_high_2026 = compute_d2c_gst(
            _single_item_request(
                hsn_code="640299", mrp="3000.00", supply_date=date(2026, 1, 1)
            )
        )
        self.assertEqual(res_shoe_high_2026.items[0].gst_rate, Decimal("0.18"))

        # 841510 AC 28% -> 18%
        self.assertEqual(lookup_hsn("841510", supply_date=pre).flat_rate, Decimal("0.28"))
        self.assertEqual(lookup_hsn("841510", supply_date=post).flat_rate, Decimal("0.18"))
        res_ac_pre = compute_d2c_gst(
            _single_item_request(hsn_code="841510", mrp="40000.00", supply_date=pre)
        )
        self.assertEqual(res_ac_pre.items[0].gst_rate, Decimal("0.28"))

        # 961900 Sanitary napkins 12% -> 0% exempt
        self.assertEqual(
            lookup_hsn("961900", supply_date=date(2017, 8, 1)).flat_rate,
            Decimal("0.12"),
        )
        self.assertEqual(
            lookup_hsn("961900", supply_date=date(2019, 1, 1)).flat_rate,
            Decimal("0.00"),
        )
        res_sanitary = compute_d2c_gst(
            _single_item_request(
                hsn_code="961900", mrp="199.00", supply_date=date(2019, 1, 1)
            )
        )
        self.assertEqual(res_sanitary.items[0].gst_rate, Decimal("0.00"))
        self.assertEqual(res_sanitary.items[0].total_tax, ZERO)

    def test_rule46_invoice_uses_invoice_date_for_effective_rates(self) -> None:
        common = {
            "invoice_no": "LMN/2627/A3A1",
            "supplier_name": "Lemon Apparel Studio Pvt. Ltd.",
            "supplier_gstin": "27AABCL1234C1Z4",
            "supplier_address": "Lower Parel, Mumbai",
            "supplier_state": "MH",
            "buyer_name": "Aarav Sharma",
            "buyer_state": "MH",
            "items": [
                MultiSlabItemInput(
                    sku="TEE-1",
                    description="Cotton Tee",
                    hsn_code="610910",
                    quantity=Decimal("1"),
                    mrp_inclusive=Decimal("1500.00"),
                )
            ],
        }
        pre_inv = generate_rule46_invoice(
            Rule46InvoiceRequest(invoice_date=date(2025, 8, 15), **common)
        )
        post_inv = generate_rule46_invoice(
            Rule46InvoiceRequest(invoice_date=date(2025, 10, 1), **common)
        )
        self.assertEqual(pre_inv.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(post_inv.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(pre_inv.items[0].gst_rate, Decimal("0.12"))
        self.assertEqual(post_inv.items[0].gst_rate, Decimal("0.05"))
        self.assertEqual(pre_inv.total_cgst, pre_inv.total_sgst)
        self.assertEqual(post_inv.total_cgst, post_inv.total_sgst)


class TestA3aCatalogIntegrityAndExpansion(unittest.TestCase):
    def test_catalog_expansion_schedules_uniform_headings_and_unlisted_siblings(self) -> None:
        entries = load_hsn_catalog()
        self.assertGreaterEqual(len(entries), 85)
        self.assertEqual(len({e.code for e in entries}), len(entries))
        self.assertEqual(GST_INCEPTION_DATE, date(2017, 7, 1))

        raw = json.loads(HSN_CATALOG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(raw.get("schema_version"), "2.0")
        self.assertEqual(raw.get("effective_date"), "2025-09-22")
        self.assertFalse(_contains_float(raw), "HSN catalog JSON must contain zero floats")

        for entry in entries:
            self.assertTrue(entry.code.isascii() and entry.code.isdigit())
            self.assertIn(len(entry.code), (6, 8))
            self.assertTrue(entry.rate_schedules, f"{entry.code} missing rate_schedules")
            for num in (
                entry.flat_rate,
                entry.low_rate,
                entry.high_rate,
                entry.threshold_pretax,
            ):
                self.assertIsInstance(num, Decimal)

            expected_start = date(2017, 7, 1)
            for idx, schedule in enumerate(entry.rate_schedules):
                self.assertEqual(schedule.effective_from, expected_start)
                if idx < len(entry.rate_schedules) - 1:
                    self.assertIsNotNone(schedule.effective_to)
                    assert schedule.effective_to is not None
                    self.assertGreaterEqual(schedule.effective_to, schedule.effective_from)
                    expected_start = schedule.effective_to + timedelta(days=1)
                else:
                    self.assertIsNone(schedule.effective_to)

            active = resolve_hsn_for_date(entry, None)
            self.assertIsNotNone(active)
            assert active is not None
            self.assertEqual(entry.rate_rule, active.rate_rule)
            self.assertEqual(entry.flat_rate, active.flat_rate)
            self.assertEqual(entry.low_rate, active.low_rate)
            self.assertEqual(entry.high_rate, active.high_rate)
            self.assertEqual(entry.threshold_pretax, active.threshold_pretax)

        for code in BANNED_SPLIT_SIBLINGS:
            self.assertIsNone(lookup_hsn(code), f"{code} must stay unlisted")
            self.assertIsNone(lookup_hsn(code, supply_date=date(2025, 8, 15)))

        for heading in UNIFORM_4DIGIT_HEADINGS:
            group = [e for e in entries if e.code.startswith(heading)]
            self.assertTrue(group, f"No catalog entries found for uniform heading {heading}")
            signatures = {
                tuple(
                    (
                        s.effective_from,
                        s.effective_to,
                        s.rate_rule,
                        s.flat_rate,
                        s.low_rate,
                        s.high_rate,
                        s.threshold_pretax,
                    )
                    for s in e.rate_schedules
                )
                for e in group
            }
            self.assertEqual(
                len(signatures),
                1,
                f"Uniform heading {heading} has inconsistent rate schedules across entries",
            )


class TestA3aSQLiteMigrationAndSKUOverrides(unittest.TestCase):
    def test_v2_to_v3_migration_creates_table_with_snapshot_and_preserves_books(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "lemon_v2.db"
            store = WorkspaceStore(db_path)
            store.save_purchase_bill(
                PurchaseBillDraft(
                    bill_id="A3A-V2-BILL-1",
                    vendor_name="Surat Looms",
                    vendor_gstin="24ABCDE1234F1Z6",
                    invoice_no="SL-A3A-01",
                    invoice_date=date(2026, 12, 10),
                    hsn_or_sac="610910",
                    taxable_value=Decimal("10000.00"),
                    igst=Decimal("500.00"),
                    total_amount=Decimal("10500.00"),
                    confidence=Decimal("0.98"),
                ),
                booking_date=date(2026, 12, 15),
            )
            store.create_company(
                CompanyCreateRequest(
                    company_id="acme",
                    brand_name="Acme D2C Labs",
                    state_code="KA",
                    prior_fy_turnover_inr=Decimal("5000000.00"),
                )
            )

            # Downgrade fixture to an authentic v2 schema (no sku_hsn_overrides table).
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("DROP INDEX IF EXISTS idx_sku_hsn_overrides_company_sku")
                conn.execute("DROP TABLE IF EXISTS sku_hsn_overrides")
                conn.execute("DELETE FROM schema_migrations WHERE version = 3")
                conn.execute("PRAGMA user_version = 2")
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(get_schema_version(db_path), 2)

            upgraded = WorkspaceStore(db_path)
            self.assertEqual(upgraded.schema_version, LATEST_SCHEMA_VERSION)
            self.assertEqual(get_schema_version(db_path), LATEST_SCHEMA_VERSION)
            self.assertIsNotNone(upgraded.last_migration_snapshot)
            assert upgraded.last_migration_snapshot is not None
            self.assertTrue(upgraded.last_migration_snapshot.exists())
            self.assertEqual(get_schema_version(upgraded.last_migration_snapshot), 2)
            snap_conn = sqlite3.connect(str(upgraded.last_migration_snapshot))
            try:
                self.assertEqual(
                    snap_conn.execute("PRAGMA integrity_check").fetchone()[0], "ok"
                )
            finally:
                snap_conn.close()

            # Existing bills and companies survive untouched.
            self.assertEqual(len(upgraded.list_companies()), 2)
            ws = upgraded.get_workspace_state()
            self.assertEqual(ws.total_bills, 1)
            self.assertEqual(ws.verified_bills[0].bill_id, "A3A-V2-BILL-1")

            conn = sqlite3.connect(str(db_path))
            try:
                row = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='sku_hsn_overrides'"
                ).fetchone()
                self.assertIsNotNone(row)
            finally:
                conn.close()

    def test_sku_override_crud_company_isolation_validation_and_backup_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "overrides.db")
            store.create_company(
                CompanyCreateRequest(
                    company_id="acme",
                    brand_name="Acme D2C Labs",
                    state_code="KA",
                    prior_fy_turnover_inr=Decimal("5000000.00"),
                )
            )

            default_rec = store.upsert_sku_hsn_override(
                SKUHsnOverrideUpsertRequest(
                    sku="tee-1",
                    hsn_code="610910",
                    description="Cotton Tee",
                    uqc="PCS",
                    notes="Initial",
                )
            )
            self.assertEqual(default_rec.company_id, "default")
            self.assertTrue(default_rec.override_id)
            self.assertIsNotNone(default_rec.created_at)

            updated_rec = store.upsert_sku_hsn_override(
                SKUHsnOverrideUpsertRequest(
                    sku="TEE-1",
                    hsn_code="611020",
                    description="Cotton Hoodie",
                    uqc="PCS",
                    custom_gst_rate=Decimal("0.12"),
                    notes="Updated",
                )
            )
            self.assertEqual(updated_rec.override_id, default_rec.override_id)
            self.assertEqual(updated_rec.created_at, default_rec.created_at)
            self.assertEqual(updated_rec.hsn_code, "611020")
            self.assertEqual(updated_rec.custom_gst_rate, Decimal("0.12"))

            fetched = store.get_sku_hsn_override("tee-1")
            self.assertIsNotNone(fetched)
            assert fetched is not None
            self.assertEqual(fetched.hsn_code, "611020")
            self.assertEqual(len(store.list_sku_hsn_overrides(query="hoodie")), 1)

            # Same SKU in another company is isolated.
            acme_rec = store.upsert_sku_hsn_override(
                SKUHsnOverrideUpsertRequest(
                    sku="TEE-1",
                    hsn_code="620520",
                    description="Acme Shirt",
                    company_id="acme",
                )
            )
            self.assertEqual(acme_rec.company_id, "acme")
            self.assertNotEqual(acme_rec.override_id, default_rec.override_id)
            self.assertEqual(len(store.list_sku_hsn_overrides(company_id="default")), 1)
            self.assertEqual(len(store.list_sku_hsn_overrides(company_id="acme")), 1)
            self.assertEqual(
                store.get_sku_hsn_override("TEE-1", company_id="acme").hsn_code,
                "620520",
            )
            self.assertEqual(len(store.get_sku_hsn_override_map()), 1)
            self.assertEqual(len(store.get_sku_hsn_override_map(company_id="acme")), 1)

            # Validation errors reject cleanly and do not corrupt stored overrides.
            for bad_req in (
                SKUHsnOverrideUpsertRequest(sku=" ", hsn_code="610910"),
                SKUHsnOverrideUpsertRequest(sku="BAD-HSN", hsn_code="61091"),
                SKUHsnOverrideUpsertRequest(sku="BAD-HSN", hsn_code="ABCDEF"),
                SKUHsnOverrideUpsertRequest(
                    sku="BAD-DATES",
                    hsn_code="610910",
                    effective_from=date(2026, 1, 2),
                    effective_to=date(2026, 1, 1),
                ),
            ):
                with self.assertRaises(ValueError):
                    store.upsert_sku_hsn_override(bad_req)
            self.assertIsNone(store.get_sku_hsn_override("BAD-HSN"))

            # Audit trail logs save and delete actions.
            actions = {e.action for e in store.get_workspace_state().audit_events}
            self.assertIn("sku_hsn_override_saved", actions)

            zip_bytes, meta = store.create_backup_zip()
            self.assertIn("sku_hsn_overrides", meta["counts"])
            self.assertEqual(meta["counts"]["sku_hsn_overrides"], 2)
            restored = WorkspaceStore(Path(tmp) / "restored.db")
            restored.restore_from_backup_zip(
                zip_bytes, expected_sha256=str(meta["zip_sha256"])
            )
            restored_default = restored.get_sku_hsn_override("TEE-1", company_id="default")
            restored_acme = restored.get_sku_hsn_override("TEE-1", company_id="acme")
            self.assertIsNotNone(restored_default)
            self.assertIsNotNone(restored_acme)
            assert restored_default is not None and restored_acme is not None
            self.assertEqual(restored_default.hsn_code, "611020")
            self.assertEqual(restored_acme.hsn_code, "620520")

            self.assertTrue(store.delete_sku_hsn_override("tee-1", company_id="acme"))
            self.assertFalse(store.delete_sku_hsn_override("tee-1", company_id="acme"))
            self.assertIsNotNone(store.get_sku_hsn_override("TEE-1", company_id="default"))
            actions_after = {
                e.action
                for e in store.get_workspace_state(company_id="acme").audit_events
            }
            self.assertIn("sku_hsn_override_deleted", actions_after)

    def test_custom_gst_rate_precision_and_normalized_override_map_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "rate_precision.db")
            rough = store.upsert_sku_hsn_override(
                SKUHsnOverrideUpsertRequest(
                    sku="diamond-rough",
                    hsn_code="710239",
                    description="Rough diamonds",
                    custom_gst_rate=Decimal("0.0025"),
                )
            )
            cut = store.upsert_sku_hsn_override(
                SKUHsnOverrideUpsertRequest(
                    sku="diamond-cut",
                    hsn_code="710239",
                    description="Cut diamonds",
                    custom_gst_rate=Decimal("0.015"),
                )
            )
            store.upsert_sku_hsn_override(
                SKUHsnOverrideUpsertRequest(
                    sku="tee-lower",
                    hsn_code="610910",
                    description="Lowercase SKU Tee",
                )
            )
            standard = store.upsert_sku_hsn_override(
                SKUHsnOverrideUpsertRequest(
                    sku="std-rate",
                    hsn_code="330300",
                    custom_gst_rate=Decimal("0.18"),
                )
            )
            self.assertEqual(rough.custom_gst_rate, Decimal("0.0025"))
            self.assertEqual(cut.custom_gst_rate, Decimal("0.015"))
            self.assertEqual(standard.custom_gst_rate, Decimal("0.18"))

            # Persisted TEXT keeps 4-decimal precision with zero rounding or scientific notation.
            conn = sqlite3.connect(str(store.db_path))
            try:
                rows = dict(
                    conn.execute(
                        "SELECT sku_norm, custom_gst_rate FROM sku_hsn_overrides"
                    ).fetchall()
                )
            finally:
                conn.close()
            self.assertEqual(rows["DIAMOND-ROUGH"], "0.0025")
            self.assertEqual(rows["DIAMOND-CUT"], "0.015")
            self.assertEqual(rows["STD-RATE"], "0.18")
            self.assertNotEqual(rows["DIAMOND-ROUGH"], "0.00")
            self.assertNotEqual(rows["DIAMOND-CUT"], "0.02")
            self.assertNotIn("E", rows["DIAMOND-ROUGH"].upper())
            self.assertNotIn("E", rows["DIAMOND-CUT"].upper())

            # Override map keys are normalized uppercase sku_norm.
            override_map = store.get_sku_hsn_override_map()
            self.assertIn("TEE-LOWER", override_map)
            self.assertNotIn("tee-lower", override_map)
            self.assertEqual(override_map["TEE-LOWER"].hsn_code, "610910")
            self.assertIn("DIAMOND-ROUGH", override_map)
            self.assertIn("DIAMOND-CUT", override_map)

            # Engine computes exact 0.25% and 1.5% GST from loaded decimal strings.
            rough_res = compute_d2c_gst(
                _single_item_request(
                    sku="DIAMOND-ROUGH", hsn_code="", mrp="10000.00"
                ),
                sku_hsn_overrides=override_map,
            )
            self.assertEqual(rough_res.safe_end_state, SafeEndState.AUTO_VERIFIED)
            self.assertEqual(rough_res.items[0].gst_rate, Decimal("0.0025"))
            self.assertEqual(rough_res.items[0].total_tax, Decimal("24.94"))
            self.assertEqual(rough_res.items[0].cgst, rough_res.items[0].sgst)

            cut_res = compute_d2c_gst(
                _single_item_request(sku="DIAMOND-CUT", hsn_code="", mrp="10000.00"),
                sku_hsn_overrides=override_map,
            )
            self.assertEqual(cut_res.safe_end_state, SafeEndState.AUTO_VERIFIED)
            self.assertEqual(cut_res.items[0].gst_rate, Decimal("0.015"))
            self.assertEqual(cut_res.items[0].total_tax, Decimal("147.78"))
            self.assertEqual(cut_res.items[0].cgst, cut_res.items[0].sgst)

    def test_custom_sac_override_defaults_uqc_to_na(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "sac_uqc.db")
            store.upsert_sku_hsn_override(
                SKUHsnOverrideUpsertRequest(
                    sku="SAAS-1",
                    hsn_code="998314",
                    description="Shopify SaaS",
                    custom_gst_rate=Decimal("0.18"),
                )
            )
            res = compute_d2c_gst(
                _single_item_request(
                    sku="SAAS-1",
                    hsn_code="",
                    mrp="1000.00",
                    description="Shopify SaaS",
                ),
                sku_hsn_overrides=store.get_sku_hsn_override_map(),
            )
            self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
            self.assertEqual(res.items[0].hsn_code, "998314")
            self.assertEqual(res.items[0].uqc, "NA")
            self.assertEqual(len(res.table_12b_b2c), 1)
            self.assertEqual(res.table_12b_b2c[0].uqc, "NA")

    def test_pre_gst2_threshold_combo_escalates_to_12_percent_with_equal_cgst_sgst(self) -> None:
        res = compute_d2c_gst(
            MultiSlabCheckRequest(
                seller_state="MH",
                buyer_state="MH",
                supply_date=date(2025, 8, 15),
                is_combo_pack=True,
                combo_price_inclusive=Decimal("1400.00"),
                items=[
                    MultiSlabItemInput(
                        description="Kurta",
                        hsn_code="620442",
                        quantity=Decimal("1"),
                        mrp_inclusive=Decimal("799.00"),
                    ),
                    MultiSlabItemInput(
                        description="Trouser",
                        hsn_code="620342",
                        quantity=Decimal("1"),
                        mrp_inclusive=Decimal("799.00"),
                    ),
                ],
            )
        )
        self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(res.is_mixed_supply_combo)
        self.assertEqual(res.applied_combo_rate, Decimal("0.12"))
        self.assertEqual(res.total_cgst, res.total_sgst)
        self.assertEqual(res.total_paid, Decimal("1400.00"))
        self.assertIn("COMBO_THRESHOLD_18_SLAB", {e.code for e in res.exceptions})

    def test_end_to_end_override_resolution_and_rest_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "api_overrides.db")
            set_workspace_store(store)
            try:
                client = TestClient(app)

                # Catalog-linked override (330510) via REST.
                r_save_catalog = client.post(
                    "/api/v1/hsn/overrides",
                    json={
                        "sku": "BODY-WASH",
                        "hsn_code": "330510",
                        "description": "Everyday Shampoo",
                        "uqc": "PCS",
                        "notes": "Mapped to shampoo",
                    },
                )
                self.assertEqual(r_save_catalog.status_code, 200)
                self.assertEqual(r_save_catalog.json().get("status"), "saved")
                self.assertIsNone(
                    r_save_catalog.json()["override"].get("custom_gst_rate")
                )

                # Custom-rate override resolving the unlisted 340130 sibling at 18%.
                r_save_custom = client.post(
                    "/api/v1/hsn/overrides",
                    json={
                        "sku": "BODY-WASH-2",
                        "hsn_code": "340130",
                        "description": "Liquid Body Wash",
                        "uqc": "PCS",
                        "custom_gst_rate": "0.18",
                    },
                )
                self.assertEqual(r_save_custom.status_code, 200)

                # Date-bounded override.
                r_save_dated = client.post(
                    "/api/v1/hsn/overrides",
                    json={
                        "sku": "PROMO-TEE",
                        "hsn_code": "610910",
                        "description": "Promo Tee",
                        "effective_from": "2025-01-01",
                        "effective_to": "2025-12-31",
                    },
                )
                self.assertEqual(r_save_dated.status_code, 200)

                r_list = client.get("/api/v1/hsn/overrides")
                self.assertEqual(r_list.status_code, 200)
                self.assertEqual(r_list.json().get("count"), 3)

                r_bad = client.post(
                    "/api/v1/hsn/overrides",
                    json={"sku": "BAD", "hsn_code": "12"},
                )
                self.assertEqual(r_bad.status_code, 422)
                r_bad_dates = client.post(
                    "/api/v1/hsn/overrides",
                    json={
                        "sku": "BAD-DATES",
                        "hsn_code": "610910",
                        "effective_from": "2026-02-01",
                        "effective_to": "2026-01-01",
                    },
                )
                self.assertEqual(r_bad_dates.status_code, 422)

                # Catalog-linked override respects supply_date (18% pre-GST-2.0 -> 5% post).
                def _multi(
                    *,
                    sku: str,
                    hsn_code: str,
                    mrp: str,
                    supply_date: str | None = None,
                    description: str = "Item",
                ) -> dict:
                    body: dict = {
                        "seller_state": "MH",
                        "buyer_state": "MH",
                        "items": [
                            {
                                "sku": sku,
                                "description": description,
                                "hsn_code": hsn_code,
                                "quantity": "1",
                                "mrp_inclusive": mrp,
                            }
                        ],
                    }
                    if supply_date is not None:
                        body["supply_date"] = supply_date
                    return body

                r_pre = client.post(
                    "/api/v1/gst/check-multi",
                    json=_multi(
                        sku="body-wash",
                        hsn_code="",
                        mrp="500.00",
                        supply_date="2025-08-15",
                        description="Shampoo",
                    ),
                )
                self.assertEqual(r_pre.status_code, 200)
                pre_json = r_pre.json()
                self.assertEqual(pre_json.get("safe_end_state"), "auto_verified")
                self.assertEqual(pre_json["items"][0]["hsn_code"], "330510")
                self.assertEqual(pre_json["items"][0]["gst_rate"], "0.18")
                self.assertEqual(pre_json["total_cgst"], pre_json["total_sgst"])
                self.assertEqual(pre_json.get("supply_date"), "2025-08-15")

                r_post = client.post(
                    "/api/v1/gst/check-multi",
                    json=_multi(
                        sku="BODY-WASH",
                        hsn_code="",
                        mrp="500.00",
                        supply_date="2025-10-01",
                        description="Shampoo",
                    ),
                )
                self.assertEqual(r_post.status_code, 200)
                self.assertEqual(r_post.json()["items"][0]["gst_rate"], "0.05")

                r_default = client.post(
                    "/api/v1/gst/check-multi",
                    json=_multi(
                        sku="BODY-WASH",
                        hsn_code="",
                        mrp="500.00",
                        description="Shampoo",
                    ),
                )
                self.assertEqual(r_default.status_code, 200)
                self.assertEqual(r_default.json()["items"][0]["gst_rate"], "0.05")

                # Custom-rate override resolves 340130 at 18% AUTO_VERIFIED.
                r_custom = client.post(
                    "/api/v1/gst/check-multi",
                    json=_multi(
                        sku="BODY-WASH-2",
                        hsn_code="",
                        mrp="590.00",
                        supply_date="2026-01-15",
                        description="Liquid Body Wash",
                    ),
                )
                self.assertEqual(r_custom.status_code, 200)
                custom_json = r_custom.json()
                self.assertEqual(custom_json.get("safe_end_state"), "auto_verified")
                self.assertEqual(custom_json["items"][0]["hsn_code"], "340130")
                self.assertEqual(custom_json["items"][0]["gst_rate"], "0.18")
                self.assertEqual(custom_json["items"][0]["category"], "custom_override")
                self.assertNotIn(
                    "TABLE12_HSN_UNLISTED",
                    {e["code"] for e in custom_json.get("exceptions", [])},
                )

                # Date-bounded override applies inside window, ignored outside / None.
                r_dated_in = client.post(
                    "/api/v1/gst/check-multi",
                    json=_multi(
                        sku="PROMO-TEE",
                        hsn_code="330300",
                        mrp="1500.00",
                        supply_date="2025-08-15",
                        description="Promo",
                    ),
                )
                self.assertEqual(r_dated_in.status_code, 200)
                self.assertEqual(r_dated_in.json()["items"][0]["hsn_code"], "610910")
                self.assertEqual(r_dated_in.json()["items"][0]["gst_rate"], "0.12")

                r_dated_out = client.post(
                    "/api/v1/gst/check-multi",
                    json=_multi(
                        sku="PROMO-TEE",
                        hsn_code="330300",
                        mrp="1500.00",
                        supply_date="2026-01-15",
                        description="Promo",
                    ),
                )
                self.assertEqual(r_dated_out.status_code, 200)
                self.assertEqual(r_dated_out.json()["items"][0]["hsn_code"], "330300")
                self.assertEqual(r_dated_out.json()["items"][0]["gst_rate"], "0.18")

                # Direct engine call with store override map matches REST behaviour.
                override_map = store.get_sku_hsn_override_map()
                direct = compute_d2c_gst(
                    _single_item_request(
                        sku="PROMO-TEE",
                        hsn_code="330300",
                        mrp="1500.00",
                        supply_date=date(2026, 1, 15),
                    ),
                    sku_hsn_overrides=override_map,
                )
                self.assertEqual(direct.safe_end_state, SafeEndState.AUTO_VERIFIED)
                self.assertEqual(direct.items[0].hsn_code, "330300")
                self.assertEqual(direct.items[0].gst_rate, Decimal("0.18"))

                # Catalog endpoint honours supply_date.
                r_cat_hist = client.get(
                    "/api/v1/hsn/catalog",
                    params={"q": "shampoo", "supply_date": "2025-08-15"},
                )
                self.assertEqual(r_cat_hist.status_code, 200)
                cat_hist_json = r_cat_hist.json()
                self.assertEqual(cat_hist_json.get("supply_date"), "2025-08-15")
                hist_match = [
                    e for e in cat_hist_json["entries"] if e["code"] == "330510"
                ]
                self.assertEqual(hist_match[0]["flat_rate"], "0.18")

                r_cat_now = client.get("/api/v1/hsn/catalog", params={"q": "shampoo"})
                self.assertEqual(r_cat_now.status_code, 200)
                cat_now_json = r_cat_now.json()
                self.assertIsNone(cat_now_json.get("supply_date"))
                now_match = [
                    e for e in cat_now_json["entries"] if e["code"] == "330510"
                ]
                self.assertEqual(now_match[0]["flat_rate"], "0.05")

                # Audit endpoint honours supply_date + state normalization + hard blocks pre-inception.
                r_audit_pre = client.post(
                    "/api/v1/audit/gst2-check",
                    json={
                        "mrp": "1500.00",
                        "discount": "0.00",
                        "seller_state": "Maharashtra",
                        "buyer_state": "MH",
                        "supply_date": "2025-08-15",
                    },
                )
                self.assertEqual(r_audit_pre.status_code, 200)
                audit_pre_json = r_audit_pre.json()
                self.assertEqual(audit_pre_json.get("supply_type"), "intra_state")
                self.assertEqual(audit_pre_json.get("gst_rate"), "0.12")
                self.assertEqual(audit_pre_json.get("cgst"), audit_pre_json.get("sgst"))

                r_audit_bad = client.post(
                    "/api/v1/audit/gst2-check",
                    json={
                        "mrp": "1500.00",
                        "discount": "0.00",
                        "seller_state": "MH",
                        "buyer_state": "MH",
                        "supply_date": "2017-06-30",
                    },
                )
                self.assertEqual(r_audit_bad.status_code, 422)
                self.assertEqual(
                    r_audit_bad.json().get("safe_end_state"),
                    SafeEndState.HARD_INTEGRITY_BLOCK.value,
                )

                r_del = client.delete("/api/v1/hsn/overrides/BODY-WASH")
                self.assertEqual(r_del.status_code, 200)
                self.assertEqual(r_del.json().get("status"), "deleted")
                r_del_again = client.delete("/api/v1/hsn/overrides/BODY-WASH")
                self.assertEqual(r_del_again.status_code, 404)
            finally:
                set_workspace_store(None)


if __name__ == "__main__":
    unittest.main()
