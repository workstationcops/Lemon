"""What a first real month got wrong: joined PDFs, GST in columns, receipts, GSTR-2B in Excel.

The pages here are laid out like the real ones. Every name, number and amount on them is invented.
"""

from __future__ import annotations

import json
import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pypdfium2

from checks.bill_pages import Sheet, as_pdf
from checks.evals.suites.whole_month import add_folder, empty_lemon
from checks.fixed_day import hold_december_2026
from checks.made_up_month import BRAND, BRAND_GSTIN
from checks.real_month_papers import (
    ADS,
    B2B_HEADINGS,
    PRINTER,
    dollar_at_90,
    dollar_page,
    joined,
    number,
    portal_workbook,
    print_bill,
    workbook,
)
from src.db.store import WorkspaceStore
from src.engine.gstr2b import reconcile_gstr2b
from src.ingest import file_sorter as sorter
from src.ingest.bill_layout import PrintedBill, read_pdf_bill, with_letterhead
from src.ingest.excel_xlsx import ExcelParseError
from src.ingest.gstr2b_excel import gstr2b_workbook_to_json, is_gstr2b_workbook
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.ingest.joined_bills import split_joined_bills
from src.ingest.purchase_bills import extract_text_from_pdf_bytes
from src.schema import BrandProfileUpdateRequest, GSTR2BDocument
from tests.test_gmail_intake import FakeGmail, IntakeCase, attached, mail

setUpModule = hold_december_2026

D = Decimal
def read(sheet: Sheet | bytes) -> PrintedBill:
    raw = sheet if isinstance(sheet, bytes) else as_pdf(sheet)
    found = read_pdf_bill(raw, own_name=BRAND, own_gstin=BRAND_GSTIN)
    assert found is not None
    return found


def figures(bill: PrintedBill) -> tuple[Decimal, ...]:
    return bill.taxable, bill.cgst, bill.sgst, bill.igst, bill.total


class TestAmounts(unittest.TestCase):
    def test_gst_in_columns_and_a_total_that_was_rounded_by_itself(self) -> None:
        found = read(print_bill())
        self.assertEqual(
            figures(found), (D("1263.00"), D("31.58"), D("31.58"), D("0.00"), D("1326.15"))
        )
        self.assertEqual((found.doubts, found.rates_proven), ((), True))

    def test_what_stands_below_the_table_is_not_part_of_it(self) -> None:
        """The amounts below stand nearer to the SGST column than to their own."""
        found = read(print_bill(taxable="86.00", gst="7.74", both="15.48", total="101.48", rate="9%"))
        self.assertEqual(figures(found), (D("86.00"), D("7.74"), D("7.74"), D("0.00"), D("101.48")))
        self.assertTrue(found.proven)

    def test_a_table_that_does_not_fit_the_total_is_not_proven(self) -> None:
        self.assertIn("amounts", read(print_bill(total="1362.15")).doubts)
        self.assertIn("amounts", read(print_bill(gst="13.58")).doubts)

    def test_a_second_page_with_the_same_sums_counts_once(self) -> None:
        def page(*rows: tuple[str, str]) -> bytes:
            sheet = Sheet()
            sheet.row((40, "Clearview Mail India Private Limited"), (400, "Invoice"), size=13)
            sheet.row((40, f"GSTIN: {ADS}"), (400, "Invoice number: 4417093"))
            sheet.row((40, "Invoice date: 30 Nov 2026"))
            sheet.text("Bill to")
            sheet.text(BRAND)
            sheet.text(f"GSTIN: {BRAND_GSTIN}")
            for label, amount in rows:
                sheet.row((298, label), (518, amount))
            return as_pdf(sheet)

        sums = (("Subtotal in INR", "412.50"), ("Integrated GST (18%)", "74.25"), ("Total in INR", "486.75"))
        found = read(joined(page(*sums), page(("Mail for 2 users", "412.50"), *sums)))
        self.assertEqual((found.igst, found.taxable, found.doubts), (D("74.25"), D("412.50"), ()))

    def test_no_word_for_the_total_and_a_seller_at_the_foot(self) -> None:
        sheet = Sheet()
        sheet.text(f"Tax invoice for {BRAND} Ads", x=50, size=15)
        sheet.text("Tax Invoice ID", x=50)
        sheet.text("AD041-1068", x=50)
        sheet.text("Document Date", x=50)
        sheet.text("Dec 8, 2026, 9:10 AM", x=50)
        sheet.text("Paid", x=523)
        sheet.text("296.59 INR", x=437, size=14)
        sheet.text("Subtotal: 251.35 INR", x=480)
        sheet.text("IGST (18%): 45.24 INR", x=473)
        sheet.text("Friendface India Online Services Pvt. Ltd.", x=50)
        sheet.text("Block N, Jacaranda Lane", x=50)
        sheet.row((50, f"GSTIN : {ADS}"), (457, f"GSTIN: {BRAND_GSTIN}"))
        found = read(sheet)
        self.assertEqual(found.vendor_name, "Friendface India Online Services Pvt. Ltd.")
        self.assertEqual((found.total, found.igst, found.doubts), (D("296.59"), D("45.24"), ()))

    def test_a_label_that_goes_on_below_and_gst_in_whole_rupees(self) -> None:
        def receipt(cgst: str) -> PrintedBill:
            sheet = Sheet()
            sheet.row((42, "PAN"), (109, ": AABCM6101K"), (278, "GSTIN"), (329, f": {PRINTER}"))
            sheet.row((42, "TDS/TAN"), (109, ": ABCD01234E"), (278, "Receipt No. : ST-127"))
            sheet.row((278, "Date"), (328, ": December 12, 2026"))
            sheet.row((298, "Address (Receiver):"))
            sheet.row((298, BRAND))
            sheet.row((298, "SR No- 22/1, Bldg No- 5, Garden Road,"))
            sheet.row((298, BRAND_GSTIN))
            sheet.row((97, "Description"), (369, "SAC"), (463, "Amount"))
            sheet.row((97, "Consulting Fees"), (373, "99"), (525, "12,607"))
            for tax in ("CGST", "SGST"):
                sheet.row((361, "(+)"), (530, cgst))
                sheet.text(f"{tax}*@", x=361)
                sheet.text("9%", x=361)
            sheet.row((361, "TOTAL"), (522, "14,877"))
            return read(sheet)

        found = receipt("1,135")
        self.assertEqual((found.cgst, found.sgst, found.taxable), (D(1135), D(1135), D(12607)))
        self.assertEqual((found.vendor_name, found.doubts), ("", ("supplier",)))
        named = with_letterhead(
            found,
            ["TAX RECEIPT", "Startwell Technologies Pvt. Ltd.", "(Formerly known as BM Services Pvt. Ltd.)"],
            own_name=BRAND,
        )
        self.assertEqual((named.vendor_name, named.doubts), ("Startwell Technologies Pvt. Ltd.", ()))
        two_firms = with_letterhead(found, ["One Works Ltd", "Two Works Ltd"], own_name=BRAND)
        self.assertEqual(two_firms, found)
        self.assertIn("amounts", receipt("1,153").doubts)

    def test_a_coupon_between_the_subtotal_and_the_total(self) -> None:
        found = read(dollar_page())
        self.assertEqual((found.currency, found.foreign_amount, found.doubts), ("USD", D("6.00"), ()))
        self.assertIn("amounts", read(dollar_page(total="$8.00")).doubts)


    def test_tds_and_an_advance_are_not_a_discount(self) -> None:
        def bill(label: str) -> PrintedBill:
            sheet = Sheet()
            sheet.row((40, "Lantern Design Studio LLP"), (400, "INVOICE"), size=13)
            sheet.row((40, "Invoice No: LD-7"), (400, "Date: 02-12-2026"))
            sheet.text("Bill To:")
            sheet.text(BRAND)
            sheet.row((40, "Logo design"), (480, "10,000.00"))
            sheet.row((300, "Subtotal"), (480, "10,000.00"))
            sheet.row((300, label), (480, "-1,000.00"))
            sheet.row((300, "Net payable"), (480, "9,000.00"))
            return read(sheet)

        self.assertEqual((bill("Discount").taxable, bill("Discount").doubts), (D("9000.00"), ()))
        for label in ("Less: TDS", "Advance paid", "Less advance"):
            with self.subTest(label):
                self.assertIn("amounts", bill(label).doubts)


class TestNamesAndDates(unittest.TestCase):
    def test_the_firm_a_shop_works_for_is_not_the_supplier(self) -> None:
        sheet = Sheet()
        sheet.text("Rang Mahal", size=16)
        sheet.text("Authorised dealer of Bright Paints Ltd")
        sheet.row((40, f"GSTIN: {PRINTER}"), (400, "Invoice No: RM-7"))
        sheet.row((400, "Date: 02-12-2026"))
        self.assertEqual(read(sheet).vendor_name, "Rang Mahal")

    def test_a_shop_name_in_large_letters_is_not_the_supplier(self) -> None:
        sheet = Sheet()
        sheet.row((40, "Bill #481903"), (153, "Billing cycle"))
        sheet.text("Storefront Commerce Singapore Pte. Ltd.", x=400)
        sheet.text("TOTAL DUE", x=43)
        sheet.text("₹27.00 INR", x=43, size=14)
        sheet.text("MY LITTLE SHOP", x=43, size=16)
        sheet.row((43, "Subscription"), (497, "₹27.00 INR"))
        sheet.row((298, "Subtotal"), (509, "₹27.00 INR"))
        sheet.row((298, "Total"), (485, "₹27.00 INR"))
        sheet.row((43, "Account billed"), (303, "Payment status"))
        sheet.row((43, BRAND), (303, "Bill created Dec 14, 2026"))
        found = read(sheet)
        self.assertEqual(found.vendor_name, "Storefront Commerce Singapore Pte. Ltd.")
        self.assertEqual((found.invoice_date, found.doubts), (date(2026, 12, 14), ()))

    def test_words_printed_over_a_row_of_dots(self) -> None:
        sheet = Sheet()
        sheet.row((40, "Clearview Mail India Private Limited"), size=13)
        for label, value in (("Invoice number", "4417093"), ("Invoice date", "30 Nov 2026")):
            for dot in range(60):
                sheet.words.append((41 + dot * 3.0, sheet.y, ".", 8.2))
            sheet.row((40, label), (165, value), size=8.2)
        sheet.text("Wait ... more below")
        raw = as_pdf(sheet)
        found = read(raw)
        self.assertEqual((found.invoice_no, found.invoice_date), ("4417093", date(2026, 11, 30)))
        text = extract_text_from_pdf_bytes(raw)[0]
        self.assertIn("Invoice date", text)
        self.assertIn("Wait ... more", text)

    def test_a_refund_is_a_credit_note_for_what_came_back(self) -> None:
        sheet = dollar_page("Refund", paid="4418-7706", total="$6.00")
        sheet.row((306, "Credited subtotal"), (549, "-$2.00"))
        sheet.row((306, "Credited total"), (549, "-$2.00"))
        sheet.row((306, "Adjusted invoice total"), (557, "$4.00"))
        found = read(sheet)
        self.assertTrue(found.is_credit_note)
        self.assertEqual((found.invoice_no, found.against), ("4418-7706", "QX7-0041"))
        self.assertEqual((found.foreign_amount, found.doubts), (D("2.00"), ()))


class TestJoinedBills(unittest.TestCase):
    def numbers(self, *files: bytes) -> list[str]:
        return [one.invoice_no for one in split_joined_bills(joined(*files))]

    def test_every_bill_keeps_its_own_pages(self) -> None:
        more = Sheet()
        more.text(f"{BRAND} - Invoice: MP/PRD/102 (Continued)", x=28)
        first, second = as_pdf(print_bill("MP/PRD/101")), as_pdf(print_bill("MP/PRD/102"))
        whole = joined(first, second, as_pdf(more), as_pdf(print_bill("MP/PRD/103")))
        parts = split_joined_bills(whole)
        self.assertEqual([one.invoice_no for one in parts], ["MP/PRD/101", "MP/PRD/102", "MP/PRD/103"])
        self.assertEqual([len(pypdfium2.PdfDocument(one.pdf_bytes)) for one in parts], [1, 2, 1])
        self.assertEqual(parts[1].filename("All bills.PDF"), "All bills - MP-PRD-102.pdf")
        # The same file added again has to be recognised as the same bills.
        self.assertEqual(parts, split_joined_bills(whole))
        self.assertIn(b"D:20000101000000", parts[0].pdf_bytes)  # and not the time of today

    def test_one_bill_is_left_alone(self) -> None:
        bill = as_pdf(print_bill())
        terms, slip = Sheet(), Sheet()
        terms.text("Terms and conditions", x=28)
        slip.text("Packing list", x=28)
        slip.text("Document No: PK-88", x=28)
        self.assertEqual(self.numbers(bill, as_pdf(terms)), [])
        self.assertEqual(self.numbers(bill, bill), [])  # the original and its copy
        self.assertEqual(self.numbers(bill, as_pdf(slip)), [])  # another number, but no amount
        self.assertEqual(split_joined_bills(b"%PDF-broken"), [])

    def test_a_receipt_behind_its_bill_is_not_a_bill(self) -> None:
        receipt = Sheet()
        receipt.text("Payment Receipt", x=28)
        receipt.text("Receipt No: RC-5", x=28)
        receipt.text("Date: 06-12-2026", x=28)
        receipt.row((28, "Total"), (300, "1,326.15"))
        self.assertEqual(self.numbers(as_pdf(print_bill()), as_pdf(receipt)), [])

    def test_a_credit_note_behind_its_bill_is_a_paper_of_its_own(self) -> None:
        note = Sheet()
        note.text("CREDIT NOTE", x=235, size=12)
        note.text("Credit Note No: CN-7", x=28)
        note.text("Original Invoice No: MP/PRD/101", x=28)
        note.text("Date: 06-12-2026", x=28)
        note.row((28, "Total"), (300, "500.00"))
        self.assertEqual(self.numbers(as_pdf(print_bill()), as_pdf(note)), ["MP/PRD/101", "CN-7"])


class TestAddingAndFetching(unittest.TestCase):
    def test_a_joined_file_becomes_separate_bills_and_only_once(self) -> None:
        whole = joined(*(as_pdf(print_bill(f"MP/PRD/{number}")) for number in (101, 102, 103)))
        with empty_lemon() as (store, client, _):
            files = add_folder(client, {"All bills.pdf": whole})
            self.assertEqual([one["group"] for one in files], ["added"] * 3)
            self.assertEqual(files[0]["filename"], "All bills - MP-PRD-101.pdf")
            self.assertIn("₹1,326.15", files[0]["summary"])
            again = add_folder(client, {"The same again.pdf": whole})
            self.assertEqual([one["group"] for one in again], ["skipped"] * 3)
            self.assertEqual(len(store.get_saved_drafts()), 3)
            alone = client.post(
                "/api/v1/bills/upload", files={"file": ("All bills.pdf", whole, "application/pdf")}
            )
            self.assertIn("holds 3 bills", alone.json()["error"])

    def test_a_receipt_from_abroad_is_not_a_second_bill(self) -> None:
        bill, receipt = as_pdf(dollar_page()), as_pdf(dollar_page("Receipt", paid="3307-5518"))
        other = as_pdf(dollar_page("Receipt", "QX7-0042", paid="3307-5519"))
        with (
            empty_lemon() as (store, client, _),
            patch("src.api.routers.bills.look_up_rupee_rate", dollar_at_90),
        ):
            files = add_folder(client, {"a receipt.pdf": receipt, "b bill.pdf": bill, "c.pdf": other})
            told = {one["filename"]: one for one in files}
            self.assertEqual(told["b bill.pdf"]["group"], "added")
            self.assertEqual(told["a receipt.pdf"]["group"], "skipped")
            self.assertIn("already have bill QX7-0041", told["a receipt.pdf"]["summary"])
            self.assertEqual(told["c.pdf"]["group"], "added")  # no bill came with this one
            self.assertEqual(len(store.get_saved_drafts()), 2)


class TestJoinedByEmail(IntakeCase):
    def test_an_emailed_file_with_two_bills(self) -> None:
        whole = joined(as_pdf(print_bill("MP/PRD/101")), as_pdf(print_bill("MP/PRD/102")))
        self.store.update_brand_profile(
            BrandProfileUpdateRequest(brand_name=BRAND, brand_gstin=BRAND_GSTIN, brand_state="MH")
        )
        gmail = FakeGmail(mail(1, attached("bills.pdf", whole, "application/pdf")))
        self.assertEqual(self.fetch(gmail).imported_count, 2)
        self.assertEqual(self.saved(), ["MP/PRD/101", "MP/PRD/102"])
        self.assertEqual(self.fetch(gmail).imported_count, 0)
        self.assertEqual(self.saved(), ["MP/PRD/101", "MP/PRD/102"])


def parsed(raw: bytes) -> GSTR2BDocument:
    return parse_gstr2b_json(gstr2b_workbook_to_json(raw))


class TestGstr2bInExcel(unittest.TestCase):
    def test_every_sheet_ends_up_where_the_json_has_it(self) -> None:
        found = parsed(portal_workbook())
        self.assertEqual((found.recipient_gstin, found.return_period), (BRAND_GSTIN, "122026"))
        self.assertEqual((found.parse_errors, found.unknown_sections), ((), ()))
        bill, refused, amended = found.invoices
        self.assertEqual((bill.invoice_no, bill.supplier_gstin), ("AD041-1068", ADS))
        self.assertEqual((bill.igst, bill.invoice_total), (D("720.00"), D("4720.00")))
        self.assertEqual((bill.invoice_date, bill.place_of_supply), (date(2026, 12, 8), "27"))
        self.assertEqual((bill.itc_available, refused.itc_available), (True, False))
        self.assertIn("same", refused.portal_reason)
        self.assertEqual((amended.section, amended.invoice_no, amended.igst), ("b2ba", "NEW-1", D("3298.00")))
        self.assertEqual((amended.original_doc_no, amended.original_doc_date), ("OLD-1", date(2026, 12, 1)))
        (note,), (office,) = found.credit_debit_notes, found.isd_credits
        self.assertEqual((note.doc_type, note.invoice_no, note.igst), ("CN", "CN-9", D("18.00")))
        self.assertEqual((office.invoice_no, office.original_doc_no), ("HO-2", "HO-1"))
        self.assertEqual((office.cgst, office.original_doc_date), (D("50.00"), date(2026, 12, 1)))

    def test_the_governments_own_sums_catch_a_lost_row(self) -> None:
        whole = parsed(portal_workbook()).itcsumm
        self.assertEqual((whole.present, whole.verified, whole.mismatches), (True, True, ()))
        self.assertFalse(parsed(portal_workbook(bills=[])).itcsumm.verified)

    def test_credit_to_give_back_is_never_passed_over(self) -> None:
        bill = [ADS, "FRIENDFACE INDIA", "AD-1", "Regular", "01/05/2026", number("118"), "Maharashtra", "No"]
        found = parsed(portal_workbook(reversed_bills=[bill]))
        self.assertEqual(len(found.unknown_sections), 1)
        recon = reconcile_gstr2b(found, [], brand_state="MH", brand_gstin=BRAND_GSTIN)
        self.assertIn("GSTR2B_UNKNOWN_SECTION", [one.code for one in recon.exceptions])

    def test_the_file_is_recognised_whatever_it_is_called(self) -> None:
        found = sorter.sort_file("from my CA.xlsx", portal_workbook())
        self.assertEqual((found.kind, found.group), (sorter.GSTR2B, sorter.ADD))
        self.assertEqual(json.loads(found.text)["data"]["gstin"], BRAND_GSTIN)

    def test_a_workbook_that_only_looks_like_it(self) -> None:
        one_sheet = workbook([("B2B", [["GSTIN of supplier", "Trade/Legal name"], ["a", "b"]])])
        self.assertFalse(is_gstr2b_workbook(one_sheet))
        self.assertFalse(is_gstr2b_workbook(b"PK\x03\x04 broken"))
        no_owner = workbook([("B2B", [*B2B_HEADINGS]), ("ITC Available", [["S.no.", "Heading"]])])
        with self.assertRaises(ExcelParseError):
            gstr2b_workbook_to_json(no_owner)
        self.assertEqual(sorter.sort_file("2b.xlsx", no_owner).group, sorter.CHECK)

    def test_bills_you_never_got_are_named_by_supplier(self) -> None:
        with empty_lemon() as (store, client, _):
            assert isinstance(store, WorkspaceStore)
            (told,) = add_folder(client, {"2b.xlsx": portal_workbook()})
        self.assertIn("for bills you have not added yet", told["summary"])
        self.assertIn("Friendface India (", told["summary"])
        self.assertIn("Morning Print Studio (1)", told["summary"])


if __name__ == "__main__":
    unittest.main()
