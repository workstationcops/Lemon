"""TDS limits count every bill of the year: the ones logged in the register and the saved ones."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from src.api.deps import set_workspace_store
from src.api.main import app
from src.db.store import WorkspaceStore
from src.engine.gst import compute_gstin_checksum_char
from src.engine.tds_saved_bills import _guess_section, unlogged_bills
from src.schema import BrandProfileUpdateRequest, PurchaseBillDraft


def _gstin(state: str, pan: str) -> str:
    prefix = f"{state}{pan}1Z"
    return prefix + compute_gstin_checksum_char(prefix)


COURIER = _gstin("27", "AABCD4444N")
TODAY = date(2026, 12, 24)


class _TDSCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        day = today_is(TODAY)
        day.__enter__()
        self.addCleanup(day.__exit__, None, None, None)
        self.store = WorkspaceStore(Path(tmp.name) / "tds.db")
        self.store.update_brand_profile(
            BrandProfileUpdateRequest(
                brand_name="Kaya",
                brand_state="MH",
                brand_gstin="27AABCL1234C1Z4",
                prior_fy_turnover_inr=Decimal("30000000.00"),
            )
        )
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/health").cookies.get("lemon_csrf", "")
        self.headers = {"X-Lemon-CSRF": token}

    def _save(self, vendor: str, invoice: str, day: date, taxable: str, *, gstin: str = COURIER, **over: object) -> None:
        value = Decimal(taxable)
        half = value * Decimal("0.09")
        fields: dict[str, object] = {
            "vendor_name": vendor,
            "vendor_gstin": gstin,
            "invoice_no": invoice,
            "invoice_date": day,
            "place_of_supply": "27",
            "taxable_value": value,
            "cgst": half,
            "sgst": half,
            "total_amount": value + half + half,
            "description": "courier charges",
            "buyer_gstin_on_bill": True,
            "founder_approved": True,
        }
        fields.update(over)
        self.store.save_purchase_bill(PurchaseBillDraft(**fields))  # type: ignore[arg-type]

    def _four_courier_bills(self) -> None:
        for i, month in enumerate((8, 9, 10, 11)):
            self._save("Delhi Courier Agency Pvt Ltd", f"D-{i}", date(2026, month, 5), "28000.00")

    def _check(self, amount: str = "20000", **over: object) -> dict:
        body = {
            "vendor_name": "Delhi Courier Agency",
            "section": "194C",
            "invoice_date": "2026-12-20",
            "invoice_taxable_inr": amount,
            **over,
        }
        resp = self.client.post("/api/v1/tds/pre-pay-check", headers=self.headers, json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()


class TDSSavedBillsTests(_TDSCase):
    def test_saved_bills_count_before_paying(self) -> None:
        self._four_courier_bills()
        found = self._check()
        self.assertEqual(found["warning_level"], "crossed")
        self.assertEqual(Decimal(found["prior_fy_spend_inr"]), Decimal("112000.00"))
        # 2% on the whole year of ₹1,32,000: ₹400 on this bill, ₹2,240 missed on the four before.
        self.assertEqual(Decimal(found["calculation"]["total_tds_payable"]), Decimal("400.00"))
        self.assertEqual(Decimal(found["missed_tds_inr"]), Decimal("2240.00"))
        self.assertIn("₹2,240", found["warning_headline"])
        self.assertEqual(found["saved_bill_count"], 4)
        self.assertIn("₹1,12,000", found["warning_detail"])

    def test_the_bill_itself_is_not_counted_twice(self) -> None:
        self._save("Delhi Courier Agency", "D-9", date(2026, 12, 20), "28000.00")
        found = self._check("28000", invoice_no="D-9")
        self.assertEqual(found["warning_level"], "safe")
        self.assertEqual(Decimal(found["new_fy_spend_inr"]), Decimal("28000.00"))

    def test_another_company_with_a_similar_name_is_not_counted(self) -> None:
        self._four_courier_bills()
        found = self._check(vendor_gstin=_gstin("27", "AABCX9999Z"))
        self.assertEqual(found["warning_level"], "safe")
        self.assertEqual(found["saved_bill_count"], 0)

    def test_yearly_totals_show_every_vendor_without_any_logging(self) -> None:
        self._four_courier_bills()
        self._save("Pooja Fabrics", "P-1", date(2026, 12, 1), "90000.00",
                   gstin=_gstin("27", "AABCP1111K"), description="cotton rolls", hsn_or_sac="5208")
        rows = {r["vendor_name"]: r for r in self.client.get("/api/v1/tds/overview").json()["vendor_rows"]}
        courier = rows["Delhi Courier Agency Pvt Ltd"]
        self.assertEqual(courier["warning_level"], "crossed")
        self.assertEqual(Decimal(courier["cumulative_taxable_inr"]), Decimal("112000.00"))
        self.assertEqual(courier["unlogged_bill_count"], 4)
        self.assertIn("₹1,00,000", courier["warning_message"])
        # Goods from a supplier: no TDS for a buyer under ₹10 crore.
        self.assertEqual(rows["Pooja Fabrics"]["warning_level"], "exempt")

    def test_logging_with_earlier_bills_matches_the_warning(self) -> None:
        self._four_courier_bills()
        warned = self._check()
        resp = self.client.post(
            "/api/v1/tds/register/entries",
            headers=self.headers,
            json={
                "vendor_name": "Delhi Courier Agency",
                "vendor_gstin": COURIER,
                "section": "194C",
                "invoice_date": "2026-12-20",
                "invoice_no": "D-NEW",
                "invoice_taxable_inr": "20000",
                "include_saved_bills": True,
            },
        )
        self.assertTrue(resp.json().get("entry", {}).get("entry_id"), resp.text)
        view = self.client.get("/api/v1/tds/overview").json()
        self.assertEqual(len(view["entries"]), 5)
        self.assertEqual(view["candidate_bills"], [])
        self.assertEqual(
            Decimal(view["total_tds_payable_inr"]),
            Decimal(warned["calculation"]["total_tds_payable"]) + Decimal(warned["missed_tds_inr"]),
        )
        self.assertEqual(len(view["vendor_rows"]), 1)
        self.assertEqual(view["vendor_rows"][0]["unlogged_bill_count"], 0)

    def test_correcting_the_invoice_number_keeps_the_tds_record(self) -> None:
        day = date(2026, 12, 5)
        for number in ("D-1", "D-2"):  # two real bills of one day and one amount
            self._save("Delhi Courier Agency Pvt Ltd", number, day, "40000.00")
        logged = self.client.post(
            "/api/v1/tds/register/entries",
            json={"section": "194C", "vendor_name": "Delhi Courier Agency Pvt Ltd",
                  "vendor_gstin": COURIER, "vendor_pan": "AABCD4444N", "invoice_no": "D-1",
                  "invoice_date": day.isoformat(), "invoice_taxable_inr": "40000.00"},
            headers=self.headers,
        )
        self.assertTrue(logged.json().get("entry", {}).get("entry_id"), logged.text)

        def waiting(rename: str = "") -> list[str]:
            ws = self.store.get_workspace_state()
            bills = [*ws.verified_bills, *ws.pending_bills]
            if rename:
                bills = [
                    b.model_copy(update={"draft": b.draft.model_copy(update={"invoice_no": rename})})
                    if b.draft.invoice_no == "D-1" else b
                    for b in bills
                ]
            entries = self.store.list_tds_entries(financial_year="2026-27")
            return [b.invoice_no for b in unlogged_bills(bills, entries)]

        self.assertEqual(waiting(), ["D-2"])
        self.assertEqual(len(waiting(rename="D-1/CORRECTED")), 1)

    def test_rent_counts_the_month_not_the_year(self) -> None:
        for month in (10, 11):
            self._save("Sharma Landlord", f"R-{month}", date(2026, month, 1), "40000.00",
                       gstin="", cgst=Decimal("0"), sgst=Decimal("0"), total_amount=Decimal("40000.00"),
                       description="Office rent")
        body = {"vendor_name": "Sharma Landlord", "section": "194I_LAND", "vendor_gstin": ""}
        self.assertEqual(self._check("30000", **body)["warning_level"], "safe")
        self._save("Sharma Landlord", "R-12", date(2026, 12, 1), "30000.00",
                   gstin="", cgst=Decimal("0"), sgst=Decimal("0"), total_amount=Decimal("30000.00"),
                   description="Office rent")
        self.assertEqual(self._check("40000", **body)["warning_level"], "crossed")

    def test_pan_added_later_keeps_one_yearly_total(self) -> None:
        for day, invoice, pan in (("2026-10-01", "A-1", ""), ("2026-11-01", "A-2", "AABCD4444N")):
            resp = self.client.post(
                "/api/v1/tds/register/entries",
                headers=self.headers,
                json={
                    "vendor_name": "Apex Contractors", "vendor_pan": pan, "vendor_pan_available": bool(pan),
                    "section": "194C", "invoice_date": day, "invoice_no": invoice, "invoice_taxable_inr": "60000",
                },
            )
            self.assertIn(resp.status_code, (200, 422), resp.text)
        rows = self.client.get("/api/v1/tds/overview").json()["vendor_rows"]
        self.assertEqual([Decimal(r["cumulative_taxable_inr"]) for r in rows], [Decimal("120000.00")])

    def test_one_big_bill_does_not_claim_the_yearly_limit_was_crossed(self) -> None:
        self._save("Delhi Courier Agency", "D-1", date(2026, 12, 5), "40000.00")
        row = self.client.get("/api/v1/tds/overview").json()["vendor_rows"][0]
        self.assertEqual(row["warning_level"], "crossed")
        self.assertIn("One bill was above ₹30,000", row["warning_message"])
        self.assertNotIn("every bill from this vendor", row["warning_message"])

    def test_saved_bills_of_another_year_stay_in_their_year(self) -> None:
        self._save("Delhi Courier Agency", "OLD-1", date(2026, 3, 5), "95000.00")
        self.assertEqual(self._check()["saved_bill_count"], 0)
        view = self.client.get("/api/v1/tds/overview", params={"financial_year": "2025-26"}).json()
        self.assertEqual(len(view["vendor_rows"]), 1)



class TDSWithoutLoggingTests(_TDSCase):
    """The total comes from the saved bills, and a payment is never counted twice."""

    def _overview(self) -> dict:
        view = self.client.get("/api/v1/tds/overview").json()
        # Every download says the same as the screen.
        challan = self.client.get("/api/v1/tds/export/challan-281?format=json").json()
        self.assertEqual(
            Decimal(challan["totals"]["total_tds_payable_inr"]),
            Decimal(view["total_tds_payable_inr"]),
        )
        return view

    def _total(self) -> Decimal:
        return Decimal(self._overview()["total_tds_payable_inr"])

    def _log(self, invoice: str, taxable: str, day: str, **over: object) -> str:
        body = {
            "vendor_name": "Delhi Courier Agency Pvt Ltd",
            "vendor_gstin": COURIER,
            "section": "194C",
            "invoice_no": invoice,
            "invoice_date": day,
            "invoice_taxable_inr": taxable,
            **over,
        }
        resp = self.client.post("/api/v1/tds/register/entries", headers=self.headers, json=body)
        return str(resp.json()["entry"]["entry_id"])

    def test_saved_bills_alone_give_the_total(self) -> None:
        self._save("Delhi Courier Agency Pvt Ltd", "D-1", date(2026, 12, 5), "40000.00")
        view = self._overview()
        self.assertEqual(Decimal(view["total_tds_payable_inr"]), Decimal("800.00"))
        self.assertEqual(view["entries"], [])
        self.assertEqual([line["invoice_no"] for line in view["bill_entries"]], ["D-1"])

    def test_logging_the_same_bill_changes_nothing(self) -> None:
        self._save("Delhi Courier Agency Pvt Ltd", "D-1", date(2026, 12, 5), "40000.00")
        entry = self._log("D-1", "40000.00", "2026-12-05")
        view = self._overview()
        self.assertEqual(Decimal(view["total_tds_payable_inr"]), Decimal("800.00"))
        self.assertEqual((len(view["entries"]), view["bill_entries"]), (1, []))
        # Removing the hand-made entry brings the bill's own line back.
        self.client.request(
            "DELETE", f"/api/v1/tds/register/entries/{entry}", headers=self.headers
        )
        self.assertEqual(self._total(), Decimal("800.00"))

    def test_logged_payment_without_a_bill_is_kept_and_counts_toward_the_limit(self) -> None:
        self._log("X-1", "90000.00", "2026-11-05")
        self.assertEqual(self._total(), Decimal("1800.00"))
        self._save("Delhi Courier Agency Pvt Ltd", "D-2", date(2026, 12, 5), "20000.00")
        # 20,000 alone is under every limit. With the 90,000 before it the year is over 1,00,000.
        self.assertEqual(self._total(), Decimal("2200.00"))

    def test_saved_bills_before_a_logged_payment_push_it_over_the_limit(self) -> None:
        for month in (9, 10, 11):
            self._save("Delhi Courier Agency Pvt Ltd", f"D-{month}", date(2026, month, 5), "28000")
        self._log("X-1", "28000.00", "2026-12-05")
        # 1,12,000 in the year at 2%, although no single payment needed TDS.
        self.assertEqual(self._total(), Decimal("2240.00"))
        self.assertEqual(len(self.store.list_tds_entries()), 1)

    def test_edit_and_undo_change_the_total_at_once(self) -> None:
        self._save(
            "Delhi Courier Agency Pvt Ltd", "D-1", date(2026, 12, 5), "40000.00", bill_id="D-1"
        )
        self.assertEqual(self._total(), Decimal("800.00"))
        self.store.undo_booked_bill("D-1")
        self.assertEqual(self._total(), Decimal("0.00"))

    def test_goods_foreign_software_and_gateways_add_no_amount(self) -> None:
        self._save(
            "Pooja Fabrics", "F-1", date(2026, 12, 3), "900000.00",
            gstin=_gstin("27", "AABCP5555P"), description="Cotton fabric", hsn_or_sac="520811",
        )  # fmt: skip
        self._save(
            "Shopify International", "S-1", date(2026, 12, 4), "100000.00", gstin="",
            cgst=Decimal("0"), sgst=Decimal("0"), total_amount=Decimal("100000.00"),
            currency="USD", usd_amount=Decimal("1000.00"), fx_rate=Decimal("100.00"),
            description="Subscription",
        )  # fmt: skip
        self._save(
            "Razorpay Software Private Limited", "RZ-1", date(2026, 12, 5), "60000.00",
            gstin=_gstin("29", "AAGCR4375J"), place_of_supply="29", hsn_or_sac="997159",
            cgst=Decimal("0"), sgst=Decimal("0"), igst=Decimal("10800.00"),
            total_amount=Decimal("70800.00"), description="Payment gateway fees",
        )  # fmt: skip
        view = self._overview()
        self.assertEqual(Decimal(view["total_tds_payable_inr"]), Decimal("0.00"))
        self.assertEqual(
            {line["kind"]: line["vendor_names"] for line in view["ca_checks"]},
            {
                "foreign": ["Shopify International"],
                "gateway": ["Razorpay Software Private Limited"],
            },
        )

    def test_the_code_on_the_bill_and_whole_words_decide_the_type(self) -> None:
        def section(**fields: object) -> str:
            draft = PurchaseBillDraft(vendor_gstin=COURIER, **fields)  # type: ignore[arg-type]
            found, _, doubt = _guess_section(draft, None)
            return doubt or (found.value if found else "")

        for wanted, fields in (
            ("194I_LAND", {"vendor_name": "Apex Properties", "hsn_or_sac": "997212"}),
            ("194J_PROF", {"vendor_name": "Mehta & Co", "hsn_or_sac": "998221"}),
            ("194C", {"vendor_name": "Bigfoot Retail", "hsn_or_sac": "996812"}),
            ("unsure", {"vendor_name": "Current Metal Works", "description": "Polishing"}),
            ("unsure", {"vendor_name": "Studio Prism", "description": "Photo shoot"}),
        ):
            with self.subTest(fields=fields):
                self.assertEqual(section(**fields), wanted)


if __name__ == "__main__":
    unittest.main()
