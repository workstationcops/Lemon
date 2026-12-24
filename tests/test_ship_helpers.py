"""The Money & Tax helpers work with the founder's own facts (no invented product, rate or answer)."""

from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.schema import Reg01PreFlightRequest

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend" / "src"
HELPERS = FRONTEND / "features" / "helpers"
SELLER_GSTIN = "27AABCL1234C1Z4"


def unknown_rate_error(name: str) -> str:
    return (
        f'Lemon does not know the GST rate for "{name}". Pick the product type, '
        "or save its tax code and rate first."
    )


def item(name: str, hsn: str, price: str, *, sku: str = "", qty: str = "1") -> dict[str, str]:
    return {
        "sku": sku,
        "description": name,
        "hsn_code": hsn,
        "quantity": qty,
        "mrp_inclusive": price,
    }


class _ApiCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "helpers.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.headers = {"X-Lemon-CSRF": token}

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def _post(self, path: str, payload: dict[str, object]) -> tuple[int, dict]:
        res = self.client.post(path, json=payload, headers=self.headers)
        return res.status_code, res.json()

    def _result(self, path: str, payload: dict[str, object]) -> dict:
        _, body = self._post(path, payload)
        return body.get("result", body)

    def _invoice(self, items: list[dict[str, str]], **changes: object) -> dict:
        payload: dict[str, object] = {
            "invoice_no": "INV/001",
            "invoice_date": "2026-12-23",
            "supplier_name": "Glow Co",
            "supplier_gstin": SELLER_GSTIN,
            "supplier_address": "12 Hill Road, Bandra, Mumbai 400050",
            "supplier_state": "MH",
            "buyer_name": "Asha Rao",
            "buyer_address": "",
            "buyer_state": "MH",
            "items": items,
        }
        payload.update(changes)
        return self._result("/api/v1/invoices/generate", payload)

    def _save_code(self, sku: str, hsn: str, rate: str | None) -> None:
        status, body = self._post(
            "/api/v1/hsn/overrides",
            {"sku": sku, "hsn_code": hsn, "custom_gst_rate": rate, "description": "Night cream"},
        )
        self.assertEqual(status, 200, body)


class TestInvoiceUsesTheRealProduct(_ApiCase):
    def test_serum_inside_the_state_is_18_percent(self) -> None:
        inv = self._invoice([item("Face Serum", "330499", "1000.00")])
        self.assertEqual(inv["safe_end_state"], "auto_verified", inv)
        self.assertEqual(inv["total_taxable"], "847.46")
        self.assertEqual((inv["total_cgst"], inv["total_sgst"]), ("76.27", "76.27"))
        self.assertEqual(inv["grand_total"], "1000.00")
        self.assertEqual(Decimal(inv["items"][0]["gst_rate"]), Decimal("0.18"))

    def test_serum_to_another_state_is_one_18_percent_tax(self) -> None:
        inv = self._invoice([item("Face Serum", "330499", "1000.00")], buyer_state="KA")
        self.assertEqual(inv["safe_end_state"], "auto_verified", inv)
        self.assertEqual(inv["total_taxable"], "847.46")
        self.assertEqual(inv["total_igst"], "152.54")

    def test_unknown_and_empty_tax_code_are_blocked_without_a_preview(self) -> None:
        for hsn in ("", "999999"):
            with self.subTest(hsn=hsn):
                inv = self._invoice([item("Face Serum", hsn, "1000.00")])
                self.assertEqual(inv["safe_end_state"], "hard_integrity_block")
                self.assertEqual(inv["html_preview"], "")
                self.assertEqual(inv["validation_errors"], [unknown_rate_error("Face Serum")])
                self.assertEqual(Decimal(inv["total_igst"]) + Decimal(inv["total_cgst"]), 0)
                self.assertEqual(inv["items"], [])

    def test_own_saved_rate_is_used(self) -> None:
        self._save_code("NC-1", "999999", "0.18")
        inv = self._invoice([item("Night cream", "999999", "1000.00", sku="NC-1")])
        self.assertEqual(inv["safe_end_state"], "auto_verified", inv)
        self.assertEqual(inv["total_cgst"], "76.27")
        self.assertIn("Night cream", inv["html_preview"])

    def test_own_saved_rate_wins_over_the_code_in_the_request(self) -> None:
        self._save_code("NC-1", "330499", "0.05")
        inv = self._invoice([item("Night cream", "", "105.00", sku="nc-1")])
        self.assertEqual(Decimal(inv["items"][0]["gst_rate"]), Decimal("0.05"), inv)
        self.assertEqual(inv["total_taxable"], "100.00")

    def test_own_saved_rate_that_is_not_a_gst_rate_is_refused(self) -> None:
        self._save_code("NC-1", "330499", "0.125")
        inv = self._invoice([item("Night cream", "330499", "1000.00", sku="NC-1")])
        self.assertEqual(inv["safe_end_state"], "hard_integrity_block")
        self.assertEqual(inv["html_preview"], "")
        self.assertEqual(
            inv["validation_errors"],
            [
                'The GST rate saved for "Night cream" is 12.5%, which is not a GST rate. '
                "Correct it under Product tax codes."
            ],
        )

    def test_two_products_keep_their_own_rates(self) -> None:
        inv = self._invoice(
            [item("Face Serum", "330499", "1180.00"), item("Soap bar", "340111", "210.00", qty="2")],
            buyer_state="KA",
        )
        self.assertEqual([Decimal(i["gst_rate"]) for i in inv["items"]], [Decimal("0.18"), Decimal("0.05")])
        self.assertEqual(inv["total_igst"], "200.00")
        self.assertEqual(inv["grand_total"], "1600.00")


class TestInvoicePaper(_ApiCase):
    def test_preview_is_a_clean_tax_invoice(self) -> None:
        inv = self._invoice([item("Face Serum", "330499", "61728.00", qty="2.00")], buyer_address="Pune")
        html = inv["html_preview"]
        self.assertIn("Tax invoice", html)
        self.assertIn("23 Dec 2026", html)
        self.assertIn("₹1,23,456.00", html)
        self.assertIn("For Glow Co · Authorised signatory", html)
        self.assertIn(">2 NOS<", html)
        self.assertIn("class='r46-invoice'", html)
        for banned in ("Rs ", "Rule 46", "RULE 46", "2026-12-23", "2.00 NOS"):
            self.assertNotIn(banned, html)

    def test_typed_text_is_escaped(self) -> None:
        inv = self._invoice(
            [item("<script>a()</script>", "330499", "100.00")],
            buyer_name="<img src=x onerror=b()>",
            supplier_address="<b>Road</b>",
        )
        html = inv["html_preview"]
        self.assertNotIn("<script>", html)
        self.assertNotIn("<img", html)
        self.assertNotIn("<b>Road", html)
        self.assertIn("&lt;script&gt;", html)


class TestInvoiceWords(_ApiCase):
    def test_long_and_empty_invoice_numbers(self) -> None:
        long_no = self._invoice([item("Serum", "330499", "100.00")], invoice_no="INV/2026-27/000001")
        self.assertEqual(long_no["safe_end_state"], "hard_integrity_block")
        self.assertEqual(
            long_no["validation_errors"],
            [
                'Invoice number "INV/2026-27/000001" cannot be used. Use at most 16 characters: '
                "letters, numbers, / and - only."
            ],
        )
        empty = self._invoice([item("Serum", "330499", "100.00")], invoice_no=" ")
        self.assertEqual(empty["validation_errors"], ["Write an invoice number, for example INV/001."])

    def test_address_warnings_are_plain(self) -> None:
        big = self._invoice([item("Serum", "330499", "50000.00")])
        self.assertEqual(big["safe_end_state"], "needs_review")
        self.assertEqual(
            big["warnings"],
            ["Add the customer's full address. A bill of ₹50,000 or more needs it."],
        )
        b2b = self._invoice(
            [item("Serum", "330499", "100.00")], buyer_gstin="24AABCK5678D1ZL", buyer_state="GJ"
        )
        self.assertEqual(
            b2b["warnings"],
            ["Add the customer's address. A bill to a business with a GST number needs it."],
        )

    def test_blank_product_name_and_bad_gst_number_are_plain(self) -> None:
        blank = self._invoice([item("  ", "330499", "100.00")])
        self.assertEqual(blank["safe_end_state"], "hard_integrity_block")
        self.assertIn("Write the name of each product.", blank["validation_errors"])
        bad = self._invoice([item("Serum", "330499", "100.00")], buyer_gstin="24AABCK5678D1ZZ")
        self.assertIn(
            "The customer's GST number is not valid. Check it, or leave it empty for a "
            "customer without GST.",
            bad["validation_errors"],
        )


class TestPriceAndCombo(_ApiCase):
    CLIFF = (
        "With this discount the price before GST falls to ₹2,427.76, so GST is 5%, not 18%. "
        "If Shopify still charges 18%, you collect ₹267.46 too much."
    )

    def test_discount_hint_is_plain_in_both_checks(self) -> None:
        line = item("Hoodie", "611020", "2999.00")
        line["discount_amount"] = "449.85"
        multi = self._result(
            "/api/v1/gst/check-multi",
            {"seller_state": "MH", "buyer_state": "KA", "items": [line]},
        )
        self.assertIn(self.CLIFF, multi["items"][0]["warnings"])
        single = self._result(
            "/api/v1/audit/gst2-check",
            {"mrp": "2999.00", "discount": "449.85", "seller_state": "MH", "buyer_state": "KA"},
        )
        self.assertEqual(single["warnings"], [self.CLIFF])

    def test_price_in_the_gap_is_explained_in_plain_words(self) -> None:
        single = self._result(
            "/api/v1/audit/gst2-check",
            {"mrp": "2800.00", "discount": "0", "seller_state": "MH", "buyer_state": "KA"},
        )
        self.assertEqual(
            single["warnings"],
            [
                "At ₹2,800 a piece neither GST rate fits cleanly. Charge ₹2,625 or less (5% GST), "
                "or ₹2,950.01 or more (18% GST)."
            ],
        )

    def _combo(self, lines: list[dict[str, str]], buyer_state: str = "KA") -> dict:
        return self._result(
            "/api/v1/gst/check-multi",
            {
                "seller_state": "MH",
                "buyer_state": buyer_state,
                "is_combo_pack": True,
                "combo_price_inclusive": "1499.00",
                "items": lines,
            },
        )

    def test_combo_with_two_rates_takes_the_highest(self) -> None:
        res = self._combo([item("Tee", "610910", "999.00"), item("Serum", "330499", "799.00")])
        self.assertTrue(res["is_mixed_supply_combo"])
        self.assertEqual(Decimal(res["applied_combo_rate"]), Decimal("0.18"))
        self.assertEqual(res["total_tax"], "228.66")

    def test_combo_inside_the_state_shows_the_servers_own_total(self) -> None:
        # Each line's equal CGST/SGST halves round up, so the total is 2 paise more than above.
        res = self._combo(
            [item("Tee", "610910", "999.00"), item("Serum", "330499", "799.00")], "MH"
        )
        self.assertEqual(res["total_cgst"], res["total_sgst"])
        self.assertEqual(res["total_tax"], "228.68")

    def test_combo_with_one_rate(self) -> None:
        res = self._combo([item("Tee", "610910", "999.00"), item("Soap", "340111", "799.00")])
        self.assertIsNone(res["applied_combo_rate"])
        self.assertEqual({Decimal(i["gst_rate"]) for i in res["items"]}, {Decimal("0.05")})
        self.assertEqual(res["total_tax"], "71.38")


class TestOwnCodesForThePicker(_ApiCase):
    def test_saved_code_without_a_rate_says_what_the_catalogue_knows(self) -> None:
        self._save_code("SR-1", "330499", None)
        self._save_code("XX-1", "999999", None)
        rows = self.client.get("/api/v1/hsn/overrides").json()["overrides"]
        by_sku = {row["sku"]: row for row in rows}
        self.assertEqual(by_sku["SR-1"]["catalog_rate"]["flat_rate"], "0.18")
        self.assertEqual(by_sku["SR-1"]["catalog_rate"]["rate_rule"], "flat")
        self.assertIsNone(by_sku["XX-1"]["catalog_rate"])
        self.assertTrue(by_sku["SR-1"]["rate_is_valid"])

    def test_saved_rate_that_is_not_a_gst_rate_is_marked(self) -> None:
        self._save_code("SR-2", "330499", "0.125")
        self._save_code("SR-3", "330499", "0.18")
        rows = self.client.get("/api/v1/hsn/overrides").json()["overrides"]
        self.assertEqual(
            {row["sku"]: row["rate_is_valid"] for row in rows}, {"SR-2": False, "SR-3": True}
        )


class TestGstChecklist(_ApiCase):
    ALL_NO = {
        "brand_state": "MH",
        "premises_type": "rented",
        "pan_number": "",
        "expected_annual_turnover_inr": "0.00",
        "ships_interstate": False,
        "sells_on_marketplace": False,
        "uses_foreign_saas_usd": False,
        "aadhaar_mobile_linked": False,
        "has_pan_and_aadhaar": False,
        "has_entity_constitution_doc": False,
        "has_premises_agreement_or_noc": False,
        "has_owner_utility_or_tax_bill": False,
        "owner_name_matches_utility_bill": False,
        "utility_bill_age_days": 0,
        "has_head_lease_or_operator_noc": False,
        "has_bank_proof_ready": False,
        "has_director_class3_dsc": False,
    }

    def _missing(self, entity_type: str) -> tuple[str, set[str]]:
        res = self._result(
            "/api/v1/launch/reg01-preflight", {"entity_type": entity_type, **self.ALL_NO}
        )
        return res["safe_end_state"], {
            c["doc_code"] for c in res["checklist"] if c["status"] != "ready"
        }

    def test_nothing_ticked_is_never_everything(self) -> None:
        state, missing = self._missing("private_limited")
        self.assertEqual(state, "hard_integrity_block")
        self.assertEqual(
            missing,
            {
                "KYC_PAN_AADHAAR",
                "ENTITY_CONSTITUTION",
                "PREMISES_CONTRACT",
                "UTILITY_BILL",
                "AADHAAR_OTP_AUTH",
                "RULE_26_1_DSC",
                "BANK_PROOF_RULE10A",
            },
        )

    def test_proprietorship_needs_no_company_papers_or_signature(self) -> None:
        _, missing = self._missing("proprietorship")
        self.assertNotIn("ENTITY_CONSTITUTION", missing)
        self.assertNotIn("RULE_26_1_DSC", missing)
        self.assertIn("KYC_PAN_AADHAAR", missing)

    def test_the_screen_sends_every_answer_itself(self) -> None:
        source = (HELPERS / "LaunchHelper.tsx").read_text(encoding="utf-8")
        for field in Reg01PreFlightRequest.model_fields:
            self.assertIn(f"{field}:", source, field)


class TestScreensDoNotInventFacts(unittest.TestCase):
    def _read(self, *parts: str) -> str:
        return FRONTEND.joinpath(*parts).read_text(encoding="utf-8")

    def test_no_made_up_values_in_the_helpers(self) -> None:
        sources = "".join(p.read_text(encoding="utf-8") for p in sorted(HELPERS.glob("*.ts*")))
        sources += self._read("pages", "HelpersTab.tsx")
        for banned in (
            "610910",
            "330499",
            "MH, India",
            "85.00",
            "120000",
            "'soap'",
            "useState('2999",
            "useState('39",
            "has_udyam_or_dpiit: true",
            "readiness_score_pct",
            "expected_approval_timeline",
            "portal_compliance_note",
        ):
            self.assertNotIn(banned, sources, banned)

    def test_invoice_says_the_sale_is_not_in_the_return(self) -> None:
        self.assertIn(
            "This sale is not in your monthly return. Lemon reads sales from your store and "
            "marketplace files. Enter it there too, or give this invoice to your CA.",
            self._read("features", "helpers", "shared.ts"),
        )
        for screen in (("features", "helpers", "InvoiceHelper.tsx"), ("components", "ChatActionCards.tsx")):
            self.assertIn("NOT_IN_RETURN", self._read(*screen))

    def test_invoice_preview_cannot_run_scripts(self) -> None:
        source = self._read("components", "InvoicePreviewFrame.tsx")
        self.assertIn('sandbox="allow-same-origin allow-modals"', source)
        self.assertNotIn("allow-scripts", source)

    def test_helper_list_uses_plain_words(self) -> None:
        source = self._read("pages", "HelpersTab.tsx")
        rows = source[source.index("const HELPER_ROWS") : source.index("export function HelpersTab")]
        for banned in ("ROC", "HSN", "E-Invoice", "high-growth"):
            self.assertNotIn(banned, rows, banned)


if __name__ == "__main__":
    unittest.main()
