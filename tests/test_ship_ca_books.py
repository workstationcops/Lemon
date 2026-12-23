"""Ship-readiness: the books in the CA pack say the same as the return of the month."""

from __future__ import annotations

import base64
import csv
import io
import json
import tempfile
import unittest
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from src.api.main import app, set_workspace_store
from src.api.routers.filing import _compile_period_filing_context
from src.db.store import WorkspaceStore
from src.export.ca_audit_pack import build_complete_ca_audit_pack_zip
from src.schema import UnifiedFilingPrepareRequest
from tests.ship_builders import payment, razorpay_csv, shipment, shiprocket_csv, shopify_csv, shopify_order
from tests.test_ship_marketplace_sales import _amazon_csv, _amazon_row

BRAND_GSTIN = "27AABCL1234C1Z4"
ZERO = Decimal("0.00")
HEADS = {"iamt": "Output_IGST", "camt": "Output_CGST", "samt": "Output_SGST"}


def _bill(bill_id: str, invoice_no: str, taxable: str = "1000.00") -> dict[str, object]:
    half = (Decimal(taxable) * Decimal("0.09")).quantize(Decimal("0.01"))
    return {
        "source": "pdf_digital",
        "bill_id": bill_id,
        "vendor_name": "Box House Pvt Ltd",
        "vendor_gstin": "27AABCP3322K1ZI",
        "invoice_no": invoice_no,
        "invoice_date": "2026-12-04",
        "hsn_or_sac": "4819",
        "description": "Cartons",
        "taxable_value": taxable,
        "cgst": str(half),
        "sgst": str(half),
        "igst": "0.00",
        "total_amount": str(Decimal(taxable) + 2 * half),
        "confidence": "0.98",
        "founder_approved": True,
    }


class _BooksCase(unittest.TestCase):
    """17 January 2027: October, December and an Amazon file are uploaded in January."""

    def setUp(self) -> None:
        clock = today_is(date(2027, 1, 17))
        clock.__enter__()
        self.addCleanup(clock.__exit__, None, None, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = WorkspaceStore(Path(tmp.name) / "books.db")
        set_workspace_store(self.store)
        self.addCleanup(set_workspace_store, None)
        self.client = TestClient(app)
        self._post(
            "/api/v1/workspace/profile",
            brand_name="Kora Botanics Pvt Ltd",
            brand_gstin=BRAND_GSTIN,
            brand_state="MH",
            entity_type="private_limited",
            prior_fy_turnover_inr="15000000.00",
        )

    def _post(self, path: str, **payload: object) -> dict:
        response = self.client.post(path, json=payload)
        self.assertIn(response.status_code, (200, 422), response.text)
        return response.json()

    def _save_sales(self, period: str, rows: list, ships: list, pays: list) -> None:
        self._post(
            "/api/v1/workspace/sales/save",
            seller_state="MH",
            shopify_csv=shopify_csv(rows),
            shiprocket_csv=shiprocket_csv(ships) if ships else "",
            razorpay_csv=razorpay_csv(pays) if pays else "",
            return_period=period,
        )
        self.assertIsNotNone(self.store.get_latest_sales_summary(return_period=period))

    def _save_october_and_december(self) -> None:
        # October: 2,360 to Karnataka (360 IGST) and 1,050 in Maharashtra (25 + 25).
        # The first one comes back on 10 December, so its credit note is December's.
        self._save_sales(
            "102026",
            shopify_order("#O-1", "2026-10-05", "2360.00", "360.00", state="KA")
            + shopify_order("#O-2", "2026-10-06", "1050.00", "50.00"),
            [
                shipment(
                    "#O-1",
                    "2360.00",
                    status="RTO Delivered",
                    shipped="2026-10-06",
                    RTO_Delivered_Date="2026-12-10",
                ),
                shipment("#O-2", "1050.00", shipped="2026-10-07"),
            ],
            [payment("#O-1", "2360.00"), payment("#O-2", "1050.00")],
        )
        # December: 5,250 in Maharashtra (125 + 125).
        self._save_sales(
            "122026",
            shopify_order("#D-1", "2026-12-05", "5250.00", "250.00"),
            [shipment("#D-1", "5250.00")],
            [payment("#D-1", "5250.00")],
        )

    def _save_amazon(self) -> None:
        # 2,000 + 100 IGST sold to Delhi, 1,000 + 50 of it returned; 1,000 + 50 in Maharashtra.
        rows = [
            _amazon_row(
                invoice="AZ-1", invoice_date="06/12/2026", taxable="2000.00",
                cgst="0.00", sgst="0.00", igst="100.00", ship_to="DL",
            ),
            _amazon_row(
                invoice="AZ-1", invoice_date="06/12/2026", txn="Refund", taxable="-1000.00",
                cgst="0.00", sgst="0.00", igst="-50.00", ship_to="DL",
                credit_note_no="AZ-CN-1", credit_note_date="12/12/2026",
            ),
            _amazon_row(invoice="AZ-2", invoice_date="07/12/2026"),
        ]
        self._post(
            "/api/v1/multichannel/import-csv",
            channel="amazon_in",
            tax_report_csv=_amazon_csv(rows),
            brand_name="Kora Botanics Pvt Ltd",
        )

    def _pack(self, period: str) -> zipfile.ZipFile:
        response = self.client.get(
            f"/api/v1/export/ca-audit-pack/{period}", params={"format": "json"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return zipfile.ZipFile(io.BytesIO(base64.b64decode(response.json()["zip_base64"])))

    def _return_gst(self, pack: zipfile.ZipFile, period: str) -> dict[str, Decimal]:
        raw = pack.read(f"01_gst_filing/gstr3b_offline_{period}.json").decode("utf-8")
        table = json.loads(raw, parse_float=Decimal)["sup_details"]["osup_det"]
        return {account: Decimal(table[head]) for head, account in HEADS.items()}

    def _balances(self, pack: zipfile.ZipFile, period: str) -> dict[str, Decimal]:
        """Credit minus debit per account in the trial balance."""
        text = pack.read(f"03_books_and_tally/trial_balance_{period}.csv").decode("utf-8")
        return {
            row["account"]: Decimal(row["credit_inr"]) - Decimal(row["debit_inr"])
            for row in csv.DictReader(io.StringIO(text))
        }

    def _tally(self, xml: str) -> list[ET.Element]:
        return ET.fromstring(xml).findall(".//VOUCHER")  # noqa: S314 - our own file

    def _tally_balances(self, vouchers: list[ET.Element]) -> dict[str, Decimal]:
        totals: dict[str, Decimal] = {}
        for voucher in vouchers:
            for line in voucher.findall("ALLLEDGERENTRIES.LIST"):
                name = line.findtext("LEDGERNAME") or ""
                totals[name] = totals.get(name, ZERO) + Decimal(line.findtext("AMOUNT") or "0")
        return totals


class TestBooksMatchTheReturn(_BooksCase):
    def test_gst_on_sales_is_the_same_in_books_tally_and_return(self) -> None:
        self._save_october_and_december()
        self._save_amazon()
        expected = {
            "102026": {"Output_IGST": "360.00", "Output_CGST": "25.00", "Output_SGST": "25.00"},
            # IGST: 100 - 50 from Amazon, - 360 for the order that came back in December.
            "122026": {"Output_IGST": "-310.00", "Output_CGST": "150.00", "Output_SGST": "150.00"},
        }
        for period, by_hand in expected.items():
            pack = self._pack(period)
            wanted = {account: Decimal(value) for account, value in by_hand.items()}
            self.assertEqual(self._return_gst(pack, period), wanted, period)
            books = self._balances(pack, period)
            self.assertEqual({a: books.get(a, ZERO) for a in wanted}, wanted, period)
            xml = pack.read(f"03_books_and_tally/tally_prime_vouchers_{period}.xml").decode("utf-8")
            tally = self._tally_balances(self._tally(xml))
            self.assertEqual({a: tally.get(a, ZERO) for a in wanted}, wanted, period)
            note = json.loads(pack.read(f"03_books_and_tally/trial_balance_{period}.json"))
            self.assertEqual(note["gst_on_sales_in_books_inr"], note["gst_on_sales_in_return_inr"])

    def test_sales_value_and_open_amounts(self) -> None:
        self._save_october_and_december()
        self._save_amazon()
        october = self._balances(self._pack("102026"), "102026")
        december = self._balances(self._pack("122026"), "122026")
        self.assertEqual(october["Sales_Revenue"], Decimal("3000.00"))
        self.assertNotIn("Sales_Returns_RTO", october)
        self.assertEqual(december["Sales_Revenue"], Decimal("8000.00"))
        self.assertEqual(december["Sales_Returns_RTO"], Decimal("-3000.00"))
        # Amazon still owes 2,100 - 1,050 + 1,050.
        self.assertEqual(december["Amazon_Clearing_Asset"], Decimal("-2100.00"))
        # The order that came back is open between the two months and closed over both.
        self.assertEqual(october["Returns_Clearing_Asset"], Decimal("-2360.00"))
        self.assertEqual(december["Returns_Clearing_Asset"], Decimal("2360.00"))

    def test_credit_note_is_in_the_register_of_its_own_month(self) -> None:
        self._save_october_and_december()
        found = {}
        for period in ("102026", "122026"):
            text = self._pack(period).read(
                f"02_registers/sales_rto_cod_razorpay_register_{period}.csv"
            ).decode("utf-8")
            found[period] = [
                (row["orig_order_id"], row["doc_date"])
                for row in csv.DictReader(io.StringIO(text))
                if "CREDIT_NOTE" in row["row_type"]
            ]
        self.assertEqual(found, {"102026": [], "122026": [("#O-1", "2026-12-10")]})

    def test_amazon_only_month_has_books_too(self) -> None:
        self._save_amazon()
        pack = self._pack("122026")
        books = self._balances(pack, "122026")
        self.assertEqual(books["Output_IGST"], Decimal("50.00"))
        self.assertEqual(books["Sales_Revenue"], Decimal("3000.00"))

    def test_gst_on_hold_is_named(self) -> None:
        # The customer's state is missing, so neither the return nor the books claim to know
        # which GST is due.
        rows = shopify_order("#D-1", "2026-12-05", "5250.00", "250.00")
        rows += shopify_order("#D-2", "2026-12-06", "1050.00", "50.00", state="")
        self._save_sales("122026", rows, [], [])
        pack = self._pack("122026")
        books = self._balances(pack, "122026")
        self.assertEqual(books["Sales_Tax_Suspense"], Decimal("50.00"))
        note = json.loads(pack.read("03_books_and_tally/trial_balance_122026.json"))
        self.assertEqual(note["gst_on_sales_in_books_inr"], "250.00")
        self.assertEqual(note["gst_on_sales_in_return_inr"], "250.00")
        self.assertTrue(any("Sales_Tax_Suspense" in text for text in note["notes"]), note["notes"])

    def test_a_difference_from_the_return_is_said(self) -> None:
        self._save_october_and_december()
        ctx = _compile_period_filing_context(
            self.store, "122026", UnifiedFilingPrepareRequest()
        )
        same = {
            "company_id": ctx["company_id"],
            "profile": ctx["profile"],
            "return_period": "122026",
            "as_of_date": date(2027, 1, 17),
            "prep": ctx["prep"],
            "gstr1_offline_text": ctx["gstr1_offline_text"],
            "gstr3b_offline_text": ctx["gstr3b_offline_text"],
            "gstr1_errors": [],
            "gstr3b_errors": [],
            "period_credit_notes": ctx["period_credit_notes"],
            "marketplace_sales": ctx["marketplace_sales"],
        }
        for summary, said in ((ctx["sales_summary"], False), (None, True)):
            raw, _ = build_complete_ca_audit_pack_zip(**same, sales_summary=summary)
            with zipfile.ZipFile(io.BytesIO(raw)) as pack:
                filing = json.loads(pack.read("01_gst_filing/gstr3b_summary_122026.json"))
            told = [w for w in filing["warnings"] if w.startswith("GST on sales is Rs ")]
            self.assertEqual(bool(told), said, filing["warnings"])


class TestSalesAfterReturns(_BooksCase):
    """A return counts in the month it came back, everywhere, as in the GST return."""

    def _page(self, period: str) -> str:
        state = self.client.get("/api/v1/workspace/state", params={"return_period": period})
        return state.json()["latest_sales_recon"]["sales_after_returns_total"]

    def _ask(self, question: str) -> str:
        return self._post("/api/v1/founder/assist", question=question)["reply"]

    def _register_total(self, period: str) -> tuple[str, str]:
        text = self._pack(period).read(
            f"02_registers/sales_rto_cod_razorpay_register_{period}.csv"
        ).decode("utf-8")
        rows = {row["row_type"]: row for row in csv.DictReader(io.StringIO(text))}
        row = rows["RECON_SUMMARY_NET_GST_SALES"]
        return row["gross_or_metric_inr"], row["notes"]

    def test_page_register_books_and_chat_agree(self) -> None:
        self._save_october_and_december()
        self._save_amazon()
        # October 2,360 + 1,050. December 5,250 less the 2,360 of October that came back then.
        self.assertEqual(self._page("102026"), "3410.00")
        self.assertEqual(self._page("122026"), "2890.00")
        self.assertEqual(
            self._register_total("102026"),
            ("3410.00", "net_gst_sales_total=3410.00;credit_notes_total=0.00"),
        )
        self.assertEqual(
            self._register_total("122026"),
            ("2890.00", "net_gst_sales_total=2890.00;credit_notes_total=2360.00"),
        )
        december = self._balances(self._pack("122026"), "122026")
        accounts = ("Sales_Revenue", "Sales_Returns_RTO", *HEADS.values())
        # The books hold Shopify and Amazon: 2,890 + 2,100.
        self.assertEqual(sum(december[name] for name in accounts), Decimal("4990.00"))

        october = self._ask("How much did I sell in October?")
        self.assertIn("your Shopify sales after returns are Rs 3,410.00", october)
        self.assertNotIn("of returns", october)
        reply = self._ask("How much did I sell in December?")
        self.assertIn("your Shopify sales after returns are Rs 2,890.00", reply)
        self.assertIn(
            "- Orders of Rs 5,250.00, less Rs 2,360.00 of returns counted in December 2026.",
            reply,
        )
        months = self._ask("sales from October to December")
        self.assertIn("your saved sales after returns are Rs 8,400.00", months)
        self.assertIn("- October 2026: Rs 3,410.00", months)
        self.assertIn("- December 2026: Rs 4,990.00 (Amazon Rs 2,100.00 of it)", months)

    def test_month_in_which_more_came_back_than_was_sold(self) -> None:
        self._save_october_and_december()
        self._save_sales(
            "122026",
            shopify_order("#D-1", "2026-12-05", "1050.00", "50.00"),
            [shipment("#D-1", "1050.00")],
            [payment("#D-1", "1050.00")],
        )
        self.assertEqual(self._page("122026"), "-1310.00")
        reply = self._ask("How much did I sell in December?")
        self.assertIn("- Orders of Rs 1,050.00, less Rs 2,360.00 of returns", reply)

    def test_the_general_state_of_the_app_does_not_name_a_month(self) -> None:
        self._save_october_and_december()
        state = self.client.get("/api/v1/workspace/state").json()
        self.assertIsNone(state["latest_sales_recon"]["sales_after_returns_total"])


class TestTallyFileOfAnEarlierMonth(_BooksCase):
    def test_sales_uploaded_in_january_are_in_decembers_file(self) -> None:
        self._save_october_and_december()
        self._post("/api/v1/workspace/bills/save", draft=_bill("CB-1", "BH/1"))
        for period, day in (("102026", "20261031"), ("122026", "20261231")):
            xml = self._pack(period).read(
                f"03_books_and_tally/tally_prime_vouchers_{period}.xml"
            ).decode("utf-8")
            vouchers = self._tally(xml)
            days = {v.findtext("DATE") for v in vouchers}
            self.assertIn(day, days, period)
            self.assertTrue(all(str(d)[:6] == day[:6] for d in days), days)
            self.assertIn("Sales_Revenue", self._tally_balances(vouchers), period)

    def test_single_tally_download_is_the_file_of_the_pack(self) -> None:
        self._save_october_and_december()
        self._save_amazon()
        self._post("/api/v1/workspace/bills/save", draft=_bill("CB-1", "BH/1"))
        pack = self._pack("122026")
        in_pack = pack.read("03_books_and_tally/tally_prime_vouchers_122026.xml").decode("utf-8")
        single = self._post(
            "/api/v1/export/ca-pack",
            export_format="tally_xml",
            use_workspace_books=True,
            return_period="122026",
        )
        self.assertEqual(single["content"], in_pack)
        self.assertEqual(single["vouchers_exported"], len(self._tally(in_pack)))
        cover = pack.read("MANIFEST.txt").decode("utf-8")
        self.assertIn("Overwrite voucher when a voucher with same GUID exists", cover)

    def test_month_with_sales_and_no_bill_is_not_refused(self) -> None:
        self._save_october_and_december()
        single = self._post(
            "/api/v1/export/ca-pack",
            export_format="tally_xml",
            use_workspace_books=True,
            return_period="102026",
        )
        self.assertIsNone(single.get("error"))
        self.assertIn("Sales_Revenue", single["content"])


class TestTallyFileFollowsTallysExamples(_BooksCase):
    """The structure of https://help.tallysolutions.com/sample-xml/ (read on 23 Dec 2026)."""

    def test_bank_money_is_a_receipt_or_a_payment_never_a_journal(self) -> None:
        # Tally keeps cash and bank accounts out of journals.
        self._save_october_and_december()
        # November: 1,050 was sold in October's file; only the refund of it is paid in November.
        rows = shopify_order(
            "#N-1", "2026-11-05", "1050.00", "50.00", status="refunded", Refunded_Amount="1050.00"
        )
        back = payment("#N-1", "1050.00", entity_id="rfnd_1", credit="0.00", type="refund")
        back.update({"debit": "1050.00", "settled_at": "2026-11-20"})
        self._save_sales("112026", rows, [], [back])
        kinds = {}
        for period in ("112026", "122026"):
            xml = self._pack(period).read(
                f"03_books_and_tally/tally_prime_vouchers_{period}.xml"
            ).decode("utf-8")
            for voucher in self._tally(xml):
                names = [x.findtext("LEDGERNAME") for x in voucher.iter("ALLLEDGERENTRIES.LIST")]
                if "Bank_Account" in names:
                    kinds[voucher.findtext("VOUCHERNUMBER")] = (
                        voucher.findtext("VOUCHERTYPENAME"),
                        voucher.findtext("PARTYLEDGERNAME"),
                    )
        self.assertEqual(
            kinds,
            {
                "BANK-112026": ("Payment", "Payouts_Clearing_Asset"),
                "BANK-122026": ("Receipt", "Payouts_Clearing_Asset"),
            },
        )

    def test_new_entries_party_line_and_bill_reference(self) -> None:
        self._save_october_and_december()
        self._post("/api/v1/workspace/bills/save", draft=_bill("CB-1", "BH/1"))
        xml = self._pack("122026").read(
            "03_books_and_tally/tally_prime_vouchers_122026.xml"
        ).decode("utf-8")
        ledgers = {x.get("NAME"): x for x in ET.fromstring(xml).iter("LEDGER")}  # noqa: S314
        self.assertEqual({x.get("ACTION") for x in ledgers.values()}, {"Create"})
        vouchers = self._tally(xml)
        self.assertGreaterEqual(len(vouchers), 3)
        for voucher in vouchers:
            self.assertEqual(voucher.get("ACTION"), "Create")
            self.assertEqual(voucher.get("OBJVIEW"), "Accounting Voucher View")
            self.assertEqual(voucher.findtext("PERSISTEDVIEW"), "Accounting Voucher View")
            self.assertEqual(voucher.findtext("ISINVOICE"), "No")
            lines = voucher.findall("ALLLEDGERENTRIES.LIST")
            party = [x for x in lines if x.findtext("ISPARTYLEDGER") == "Yes"]
            self.assertEqual(
                [x.findtext("LEDGERNAME") for x in party], [voucher.findtext("PARTYLEDGERNAME")]
            )
            for line in lines:
                by_bill = ledgers[line.findtext("LEDGERNAME")].findtext("ISBILLWISEON") == "Yes"
                references = [
                    (x.findtext("NAME"), x.findtext("BILLTYPE"), x.findtext("AMOUNT"))
                    for x in line.findall("BILLALLOCATIONS.LIST")
                ]
                expected = [
                    (voucher.findtext("VOUCHERNUMBER"), "New Ref", line.findtext("AMOUNT"))
                ]
                self.assertEqual(references, expected if by_bill else [])


class TestImportingTheTallyFileAgain(_BooksCase):
    def _ids(self, period: str) -> dict[str, str]:
        xml = self._pack(period).read(
            f"03_books_and_tally/tally_prime_vouchers_{period}.xml"
        ).decode("utf-8")
        vouchers = self._tally(xml)
        ids = {str(v.findtext("VOUCHERNUMBER")): str(v.findtext("GUID")) for v in vouchers}
        self.assertEqual(len(ids), len(vouchers))
        self.assertEqual(len(set(ids.values())), len(vouchers))
        return ids

    def test_a_corrected_amount_updates_the_same_entry(self) -> None:
        self._save_october_and_december()
        self._save_amazon()
        self._post("/api/v1/workspace/bills/save", draft=_bill("CB-1", "BH/1"))
        self._post("/api/v1/workspace/bills/save", draft=_bill("CB-2", "BH/2"))
        before = self._ids("122026")
        # One more December order and a corrected bill change the amounts, not the entries.
        self._save_sales(
            "122026", shopify_order("#D-9", "2026-12-09", "1050.00", "50.00"), [], []
        )
        self._post("/api/v1/workspace/bills/save", draft=_bill("CB-1", "BH/1", "1200.00"))
        after = self._ids("122026")
        self.assertEqual(after, before)
        self.assertEqual(
            set(before) - {"BH/1", "BH/2"},
            {"SALES-122026", "BANK-122026", "RETURNS-122026", "AMAZON-122026"},
        )


if __name__ == "__main__":
    unittest.main()
