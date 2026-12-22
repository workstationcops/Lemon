"""Built-in GST rates must match the official chart, and unclear products must ask."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from checks.check_hsn_rates import CATALOG_PATH, REFERENCE_PATH, check_hsn_rates
from src.ai.hsn_decisions import load_hsn_master_records
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.gst import compute_d2c_gst, lookup_hsn, search_hsn_catalog
from src.engine.hsn_words import match_hsn_products
from src.schema import MultiSlabCheckRequest, MultiSlabItemInput, SafeEndState


def _rate(code: str, on: date | None = None) -> Decimal:
    entry = lookup_hsn(code, supply_date=on)
    assert entry is not None, f"{code} is not listed"
    return entry.flat_rate


def _line(hsn: str, mrp: str, description: str, on: date | None = None):
    return compute_d2c_gst(
        MultiSlabCheckRequest(
            seller_state="MH",
            buyer_state="MH",
            supply_date=on,
            items=(
                MultiSlabItemInput(
                    description=description, hsn_code=hsn, mrp_inclusive=Decimal(mrp)
                ),
            ),
        )
    )


class TestRatesMatchTheChart(unittest.TestCase):
    def test_current_rates_for_split_headings(self) -> None:
        expected = {
            "482020": "0.00",
            "482010": "0.18",
            "950691": "0.18",
            "950699": "0.05",
            "230910": "0.18",
            "230990": "0.00",
            "732393": "0.05",
            "961700": "0.18",
            "330491": "0.05",
            "330690": "0.18",
            "961900": "0.00",
            "96190010": "0.00",
            "96190030": "0.05",
            "42022210": "0.18",
            "42022220": "0.05",
            "42022230": "0.05",
            "950490": "0.05",
        }
        for code, rate in expected.items():
            with self.subTest(code=code):
                self.assertEqual(_rate(code), Decimal(rate))

    def test_dated_history_before_22_september_2025(self) -> None:
        before = date(2025, 9, 21)
        for code, rate in {
            "482020": "0.12",
            "482010": "0.18",
            "950691": "0.18",
            "950699": "0.12",
            "330491": "0.18",
            "96190030": "0.12",
        }.items():
            with self.subTest(code=code):
                self.assertEqual(_rate(code, before), Decimal(rate))

    def test_footwear_above_rs_1000_was_18_percent_before_september_2025(self) -> None:
        on = date(2023, 6, 1)
        self.assertEqual(_line("640299", "999.00", "Shoes", on).items[0].gst_rate, Decimal("0.12"))
        self.assertEqual(_line("640299", "1500.00", "Shoes", on).items[0].gst_rate, Decimal("0.18"))

    def test_split_four_digit_headings_are_not_guessed(self) -> None:
        for heading in ("3304", "1905", "2106", "6505", "9968", "9971", "9983", "4820", "9506"):
            with self.subTest(heading=heading):
                self.assertIsNone(lookup_hsn(heading))


class TestNilRatedEndToEnd(unittest.TestCase):
    def test_notebook_sale_has_no_tax_and_no_unknown_rate_warning(self) -> None:
        result = _line("482020", "200.00", "Ruled notebook")
        self.assertEqual(result.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(result.items[0].gst_rate, Decimal("0.00"))
        self.assertEqual(result.items[0].taxable_value, Decimal("200.00"))
        self.assertEqual(result.items[0].total_tax, Decimal("0.00"))
        self.assertEqual(result.exceptions, ())

    def test_missing_code_is_never_shown_as_zero(self) -> None:
        result = _line("", "200.00", "Ruled notebook")
        self.assertEqual(result.items[0].gst_rate, Decimal("0.18"))
        self.assertEqual(result.safe_end_state, SafeEndState.NEEDS_REVIEW)

    def test_ai_matcher_skips_a_record_with_no_rate_instead_of_reading_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.json"
            path.write_text(
                json.dumps(
                    {"entries": [{"code": "111111", "rate_rule": "flat", "description": "x"}]}
                ),
                encoding="utf-8",
            )
            self.assertEqual(load_hsn_master_records(path), {})


class TestWrongCodeForTheProduct(unittest.TestCase):
    def test_notebook_filed_under_the_diary_code_needs_review(self) -> None:
        result = _line("482010", "236.00", "A5 ruled notebook")
        self.assertEqual(result.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("HSN_RATE_CHECK", [e.code for e in result.exceptions])
        self.assertEqual(result.items[0].gst_rate, Decimal("0.18"))

    def test_diary_under_the_notebook_code_uses_the_higher_rate(self) -> None:
        result = _line("482020", "236.00", "Leather diary 2027")
        self.assertEqual(result.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(result.items[0].gst_rate, Decimal("0.18"))

    def test_diapers_are_not_nil_rated_like_sanitary_pads(self) -> None:
        result = _line("961900", "105.00", "Baby diapers pack")
        self.assertEqual(result.items[0].gst_rate, Decimal("0.05"))
        self.assertEqual(result.safe_end_state, SafeEndState.NEEDS_REVIEW)

    def test_matching_description_is_clean(self) -> None:
        for hsn, words in (("482010", "Leather diary"), ("330420", "Kajal pencil")):
            with self.subTest(words=words):
                self.assertEqual(_line(hsn, "236.00", words).safe_end_state, SafeEndState.AUTO_VERIFIED)


class TestProductWords(unittest.TestCase):
    def _codes(self, query: str) -> tuple[set[str], str]:
        matches, question = match_hsn_products(query, search_hsn_catalog())
        return {m.code for m in matches}, question

    def test_clear_words_find_one_rate(self) -> None:
        for query, code in {
            "notebook": "482020",
            "diary": "482010",
            "dumbbells": "950691",
            "cricket bat": "950699",
            "dog food": "230910",
            "cattle feed": "230990",
            "dog biscuits": "230910",
            "kajal pencil": "330420",
            "vacuum flask": "961700",
            "cotton tote bag": "42022220",
            "account book": "482010",
        }.items():
            with self.subTest(query=query):
                codes, question = self._codes(query)
                self.assertEqual(codes, {code})
                self.assertEqual(question, "")

    def test_unclear_words_ask(self) -> None:
        for query in ("kajal", "steel water bottle", "notebook and diary set", "tote bag", "body wash"):
            with self.subTest(query=query):
                _codes, question = self._codes(query)
                self.assertTrue(question, f"{query} should ask the founder")

    def test_catalogue_search_understands_everyday_words(self) -> None:
        self.assertIn("482010", [e.code for e in search_hsn_catalog("diary")])


class TestAskLemonRates(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        set_workspace_store(WorkspaceStore(Path(self._tmp.name) / "hsn.db"))
        self.client = TestClient(app)
        self.client.post("/api/v1/workspace/seed-sample")

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def _ask(self, question: str) -> dict:
        response = self.client.post("/api/v1/founder/assist", json={"question": question})
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_notebook_is_zero_and_diary_is_18(self) -> None:
        notebook = self._ask("What is the GST rate on a notebook?")
        self.assertIn("0%", notebook["reply"])
        self.assertEqual(notebook["safe_end_state"], "auto_verified")
        self.assertIn("18%", self._ask("What is the GST rate on a diary?")["reply"])

    def test_unclear_product_asks_instead_of_guessing(self) -> None:
        body = self._ask("What is the GST rate on kajal?")
        self.assertEqual(body["safe_end_state"], "needs_review")
        self.assertIn("0%", body["reply"])
        self.assertIn("18%", body["reply"])

    def test_price_check_on_a_nil_rated_product(self) -> None:
        body = self._ask("GST on a notebook priced ₹200")
        self.assertEqual(body["card_type"], "price_check")
        self.assertEqual(body["card_data"]["gst_rate_pct"], "0")
        self.assertEqual(body["card_data"]["total_tax"], "0.00")
        self.assertEqual(body["card_data"]["taxable_value"], "200.00")

    def test_price_check_does_not_use_clothing_slabs_for_a_diary(self) -> None:
        body = self._ask("GST on a diary priced ₹236")
        self.assertEqual(body["card_data"]["gst_rate_pct"], "18")
        self.assertEqual(body["card_data"]["total_tax"], "36.00")


class TestReferenceCheck(unittest.TestCase):
    def test_catalogue_and_reference_agree(self) -> None:
        problems, _reminder = check_hsn_rates(CATALOG_PATH, REFERENCE_PATH, date(2026, 12, 23))
        self.assertEqual(problems, [])

    def test_a_changed_rate_fails(self) -> None:
        data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        target = next(e for e in data["entries"] if e["code"] == "482020")
        for schedule in (target, target["rate_schedules"][-1]):
            schedule["flat_rate"] = schedule["low_rate"] = schedule["high_rate"] = "0.05"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            problems, _ = check_hsn_rates(path, REFERENCE_PATH, date(2026, 12, 23))
        self.assertTrue(any("482020" in p for p in problems), problems)

    def test_old_reference_reminds_but_does_not_fail(self) -> None:
        checked = date.fromisoformat(
            json.loads(REFERENCE_PATH.read_text(encoding="utf-8"))["checked_on"]
        )
        problems, reminder = check_hsn_rates(
            CATALOG_PATH, REFERENCE_PATH, checked + timedelta(days=101)
        )
        self.assertEqual(problems, [])
        self.assertIn("101 days", reminder or "")
        _, fresh = check_hsn_rates(CATALOG_PATH, REFERENCE_PATH, checked + timedelta(days=100))
        self.assertIsNone(fresh)


if __name__ == "__main__":
    unittest.main()
