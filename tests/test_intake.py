"""Drop anything: every file is sorted by what is inside it, whatever it is called."""

from __future__ import annotations

import json
import unittest
from datetime import date
from unittest.mock import patch

from checks.evals.suites.whole_month import add_folder, empty_lemon, run_messy_folder
from checks.fixed_day import hold_december_2026
from checks.made_up_month import (
    BLINKIT_PAYOUT,
    BLINKIT_SALES,
    BRAND,
    BRAND_GSTIN,
    MEESHO_RETURNS,
    MEESHO_SALES,
    TwoInboxes,
    messy_folder,
    pages,
    pdf,
    recorded_answers,
)
from src.ai.gateway import AIGateway
from src.api import intake
from src.ingest import file_sorter as sorter

setUpModule = hold_december_2026


def sort(name: str, data: bytes | str) -> sorter.SortedFile:
    raw = data.encode() if isinstance(data, str) else data
    return sorter.sort_file(name, raw, brand_name=BRAND, brand_gstin=BRAND_GSTIN)


class TestSorter(unittest.TestCase):
    def test_the_contents_decide_and_not_the_name(self) -> None:
        files = messy_folder()
        wanted = {
            "fabric.pdf": sorter.BILL,
            "quote.pdf": sorter.NOT_NEEDED,
            "sale_1.pdf": sorter.OWN_SALES_INVOICE,
            "orders_export.csv": sorter.SHOPIFY_ORDERS,
            "shipments.csv": sorter.COURIER,
            "settlements.csv": sorter.GATEWAY_PAYOUT,
            "vendor report.csv": sorter.MARKETPLACE_SALES,
            "tcs_sales_return.csv": sorter.MARKETPLACE_SALES,
            "products.json": sorter.SHOPIFY_CATALOG,
            "returns_file.json": sorter.GSTR2B,
            "account statement.csv": sorter.BANK,
        }
        for name, kind in wanted.items():
            ending = name.rsplit(".", 1)[1]
            with self.subTest(name=name):
                self.assertEqual(sort(f"file.{ending}", files[name][0]).kind, kind)

    def test_marketplace_reports_need_no_edited_headers(self) -> None:
        self.assertEqual(sort("a.csv", BLINKIT_SALES).channel, "blinkit_b2b_po")
        self.assertEqual(sort("b.csv", MEESHO_SALES).channel, "meesho")
        self.assertEqual(sort("c.csv", MEESHO_RETURNS).channel, "meesho")
        # A payout that names no marketplace is never guessed.
        payout = sort("d.csv", BLINKIT_PAYOUT)
        self.assertEqual((payout.channel, payout.group), ("", sorter.CHECK))

    def test_useful_files_lemon_cannot_read_are_not_hidden(self) -> None:
        locked_or_strange = {
            "statement.pdf": pdf(["HDFC BANK Account Statement", "Opening balance 1000.00"]),
            "notes.csv": b"a,b\n1,2\n",
            "data.json": json.dumps({"hello": 1}).encode(),
            "broken.json": b"{not json",
        }
        for name, data in locked_or_strange.items():
            with self.subTest(name=name):
                found = sort(name, data)
                self.assertEqual(found.group, sorter.CHECK)
                self.assertTrue(found.reason)


class TestIntake(unittest.TestCase):
    def test_messy_folder_matches_the_answers_worked_out_by_hand(self) -> None:
        figures, wrong = run_messy_folder()
        self.assertEqual(wrong, [])
        self.assertEqual(figures["red_errors"], 0)

    def test_more_than_a_hundred_files(self) -> None:
        bills = {
            f"{number}.pdf": pdf(
                [line.replace("ML/2612/841", f"ML/{number}") for line in pages()[0].lines]
            )
            for number in range(130)
        }
        with empty_lemon() as (store, client, _), recorded_answers([]):
            files = add_folder(client, bills)
            self.assertEqual({one["group"] for one in files}, {"added"})
            self.assertEqual(len(store.get_workspace_state().verified_bills), 130)

    def test_one_file_that_goes_wrong_never_stops_the_others(self) -> None:
        found = {page.name: page.data for page in pages()[:3]}
        with empty_lemon() as (store, client, _), recorded_answers([]):
            real = intake.read_bill_file

            def fails_once(raw: bytes, **asked: str) -> object:
                if asked["filename"] == "boxes.pdf":
                    raise RuntimeError("made-up fault")
                return real(raw, **asked)

            with patch.object(intake, "read_bill_file", fails_once), self.assertLogs(
                "lemon.intake", "ERROR"
            ):
                files = {one["filename"]: one for one in add_folder(client, found)}
            self.assertEqual(files["boxes.pdf"]["group"], "check")
            self.assertEqual(files["ads.pdf"]["group"], "added")
            self.assertEqual(len(store.get_workspace_state().verified_bills), 2)

    def test_a_photo_is_paid_for_once_even_after_it_was_removed(self) -> None:
        photo = next(page for page in pages() if page.name == "tape.png")
        with empty_lemon() as (store, client, _), recorded_answers([photo]) as paid:
            for _ in range(2):
                (one,) = add_folder(client, {photo.name: photo.data})
                self.assertEqual(one["group"], "added")
                store.delete_purchase_bill(one["bill_id"])
            self.assertEqual(paid, ["tape.png:fast"])

    def test_two_readings_that_differ_are_asked_about(self) -> None:
        large = next(page for page in pages() if page.name == "prints.png")
        with empty_lemon() as (_, client, _), recorded_answers([large]):
            first = AIGateway.read_bill_file

            def second_differs(self: AIGateway, data: bytes, *, mode: str, **asked: str) -> object:
                answer = first(self, data, mode=mode, **asked)  # type: ignore[arg-type]
                if mode == "balanced" and answer is not None:
                    fields = answer[0].fields
                    fields.update(taxable_value="69000.00", igst="3450.00", total_amount="72450.00")
                return answer

            with patch.object(AIGateway, "read_bill_file", second_differs):
                (one,) = add_folder(client, {large.name: large.data})
        self.assertEqual((one["group"], one["in_todo"]), ("check", True))

    def test_unknown_batch_says_so(self) -> None:
        with empty_lemon() as (_, client, _):
            self.assertEqual(client.get("/api/v1/intake/batches/none").status_code, 404)


class TestMadeUpInbox(unittest.TestCase):
    def test_there_are_eighteen_emails(self) -> None:
        self.assertEqual(TwoInboxes(pages(), on=date(2026, 12, 20)).count, 18)


if __name__ == "__main__":
    unittest.main()
