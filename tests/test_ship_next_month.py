"""Ship-readiness: everything still works in the month after the books."""

from __future__ import annotations

import base64
import csv
import io
import json
import re
import tempfile
import unittest
import zipfile
from datetime import date
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from tests.ship_builders import shopify_csv, shopify_order

BRAND_GSTIN = "27AABCL1234C1Z4"
VENDOR_GSTIN = "27AABCP3322K1ZI"
ROOT = Path(__file__).resolve().parent.parent


def _domestic(bill_id: str, invoice_no: str, invoice_date: str | None) -> dict[str, object]:
    return {
        "source": "pdf_digital",
        "bill_id": bill_id,
        "vendor_name": "Test Vendor Pvt Ltd",
        "vendor_gstin": VENDOR_GSTIN,
        "invoice_no": invoice_no,
        "invoice_date": invoice_date,
        "hsn_or_sac": "6109",
        "description": "Cotton T-shirts",
        "taxable_value": "1000.00",
        "cgst": "25.00",
        "sgst": "25.00",
        "igst": "0.00",
        "total_amount": "1050.00",
        "confidence": "0.98",
        "founder_approved": True,
    }


FOREIGN = {
    "bill_id": "NM-FOREIGN",
    "vendor_name": "Shopify Inc.",
    "invoice_no": "SHP-USD-122026",
    "invoice_date": "2026-12-10",
    "currency": "USD",
    "usd_amount": "39.00",
    "fx_rate": "85.00",
    "taxable_value": "3315.00",
    "total_amount": "3315.00",
    "confidence": "0.98",
    "founder_approved": True,
}

GSTR2B_DECEMBER = json.dumps(
    {
        "data": {
            "rtnprd": "122026",
            "gstin": BRAND_GSTIN,
            "gendt": "14-01-2027",
            "docdata": {
                "b2b": [
                    {
                        "ctin": VENDOR_GSTIN,
                        "trdnm": "Test Vendor Pvt Ltd",
                        "inv": [
                            {
                                "inum": "TV/DEC", "dt": "05-12-2026", "pos": "27", "rev": "N",
                                "itcavl": "Y", "txval": "1000.00", "igst": "0.00",
                                "cgst": "25.00", "sgst": "25.00", "cess": "0.00", "val": "1050.00",
                            }
                        ],
                    }
                ]
            },
        }
    }
)


class _NextMonthCase(unittest.TestCase):
    today = date(2027, 1, 17)

    def setUp(self) -> None:
        clock = today_is(self.today)
        clock.__enter__()
        self.addCleanup(clock.__exit__, None, None, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = WorkspaceStore(Path(tmp.name) / "next_month.db")
        set_workspace_store(self.store)
        self.addCleanup(set_workspace_store, None)
        self.client = TestClient(app)
        self._post(
            "/api/v1/workspace/profile",
            {
                "brand_name": "Kora Botanics Pvt Ltd",
                "brand_gstin": BRAND_GSTIN,
                "brand_state": "MH",
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "15000000.00",
            },
        )

    def _post(self, path: str, payload: dict[str, object]):
        response = self.client.post(path, json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        return response

    def _save_bill(self, draft: dict[str, object]) -> None:
        self._post("/api/v1/workspace/bills/save", {"draft": draft})

    def _export(self, export_format: str, period: str, **extra: object):
        return self.client.post(
            "/api/v1/export/ca-pack",
            json={
                "export_format": export_format,
                "use_workspace_books": True,
                "return_period": period,
                **extra,
            },
        )


class TestTallyUsesBillDates(_NextMonthCase):
    def test_foreign_bill_keeps_its_date_in_the_next_month(self) -> None:
        self._save_bill(FOREIGN)
        response = self._export("tally_xml", "122026")
        self.assertEqual(response.status_code, 200, response.text)
        xml = response.json()["content"]
        self.assertEqual(xml.count("<VOUCHER "), 2)
        self.assertEqual(set(re.findall(r"<DATE>(\d+)</DATE>", xml)), {"20261210"})

    def test_bill_without_a_date_is_named(self) -> None:
        self._save_bill(FOREIGN)
        dateless = {"draft": _domestic("NM-NODATE", "TV/NODATE", None)}
        saved = self.client.post("/api/v1/workspace/bills/save", json=dateless)
        self.assertEqual(saved.json()["bill"]["safe_end_state"], "needs_review")
        for fmt in ("tally_xml", "zoho_csv"):
            body = self._export(fmt, "122026").json()
            self.assertIn("NM-NODATE", "\n".join(body["excluded_bill_notes"]), fmt)
            self.assertNotIn("TV/NODATE", body["content"], fmt)
            self.assertEqual(body["safe_end_state"], "needs_review", fmt)


class TestDownloadsHoldOnlyTheChosenMonth(_NextMonthCase):
    def setUp(self) -> None:
        super().setUp()
        self._save_bill(_domestic("NM-NOV", "TV/NOV", "2026-11-12"))
        self._save_bill(_domestic("NM-DEC", "TV/DEC", "2026-12-05"))
        self._post("/api/v1/workspace/gstr2b/save", {"gstr2b_json": GSTR2B_DECEMBER})

    def _audit_pack(self, period: str) -> zipfile.ZipFile:
        response = self.client.get(
            f"/api/v1/export/ca-audit-pack/{period}", params={"format": "json"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return zipfile.ZipFile(io.BytesIO(base64.b64decode(response.json()["zip_base64"])))

    def _error(self, export_format: str, period: str) -> str:
        response = self._export(export_format, period)
        self.assertEqual(response.status_code, 422, response.text)
        return response.json()["error"]

    def test_zoho_holds_only_the_chosen_month(self) -> None:
        for period, number in (("112026", "TV/NOV"), ("122026", "TV/DEC")):
            body = self._export("zoho_csv", period).json()
            rows = list(csv.DictReader(io.StringIO(body["content"])))
            self.assertEqual([row["Bill Number"] for row in rows], [number])
            self.assertEqual(body["vouchers_exported"], 1)

    def test_gst_files_equal_the_full_ca_pack(self) -> None:
        # A newer file of another month must not be used for December.
        newer = json.loads(GSTR2B_DECEMBER)
        newer["data"]["rtnprd"] = "012027"
        newer["data"]["docdata"] = {"b2b": []}
        self._post("/api/v1/workspace/gstr2b/save", {"gstr2b_json": json.dumps(newer)})
        pack = self._audit_pack("122026")
        single_csv = self._export("gstr2b_csv", "122026").json()["content"]
        pack_csv = pack.read("01_gst_filing/gstr2b_recon_122026.csv").decode("utf-8")
        self.assertEqual(
            list(csv.reader(io.StringIO(single_csv))), list(csv.reader(io.StringIO(pack_csv)))
        )
        self.assertIn("TV/DEC", single_csv)
        self.assertNotIn("TV/NOV", single_csv)
        single = json.loads(self._export("gstr3b_json", "122026").json()["content"])
        packed = json.loads(pack.read("01_gst_filing/gstr3b_summary_122026.json"))
        self.assertEqual(single["gstr3b_tables"], packed["gstr2b_itc_summary"]["gstr3b_tables"])
        self.assertEqual(single["gstr3b_tables"]["table_4_a_5_all_other_safe_itc"], "50.00")
        self.assertEqual(single["return_period"], "122026")

    def test_download_says_when_the_check_needs_a_look(self) -> None:
        self.assertEqual(self._export("gstr2b_csv", "122026").json()["safe_end_state"], "auto_verified")
        self._save_bill(_domestic("NM-LATE", "TV/LATE", "2026-12-20"))
        for fmt in ("gstr2b_csv", "gstr3b_json"):
            body = self._export(fmt, "122026").json()
            self.assertIn("TV/LATE" if fmt == "gstr2b_csv" else '"needs_review"', body["content"])
            self.assertEqual(body["safe_end_state"], "needs_review", fmt)

    def test_month_without_a_credit_file_is_refused(self) -> None:
        for fmt in ("gstr2b_csv", "gstr3b_json"):
            self.assertEqual(
                self._error(fmt, "112026"),
                "Your GST credit file (GSTR-2B) for November 2026 is not uploaded yet. "
                "Upload it first.",
            )

    def test_unreadable_credit_file_asks_for_a_new_upload(self) -> None:
        with patch("src.api.routers.filing.parse_gstr2b_json", side_effect=ValueError("bad")):
            message = self._error("gstr2b_csv", "122026")
        self.assertEqual(
            message,
            "Your GST credit file (GSTR-2B) for December 2026 could not be read again. "
            "Upload it once more.",
        )

    def test_month_without_bills_is_refused(self) -> None:
        for fmt in ("tally_xml", "zoho_csv"):
            self.assertEqual(self._error(fmt, "102026"), "No bills are saved for October 2026.")

    def test_month_with_no_exportable_bill_gives_the_reason(self) -> None:
        broken = _domestic("NM-OCT", "TV/OCT", "2026-10-03")
        broken["total_amount"] = "1200.00"
        saved = self.client.post("/api/v1/workspace/bills/save", json={"draft": broken})
        self.assertEqual(saved.json()["bill"]["safe_end_state"], "hard_integrity_block")
        for fmt in ("tally_xml", "zoho_csv"):
            message = self._error(fmt, "102026")
            self.assertTrue(
                message.startswith(
                    "No bill for October 2026 can be exported yet. "
                    "Test Vendor Pvt Ltd, invoice TV/OCT: "
                ),
                message,
            )
            self.assertTrue(message.endswith("Open To-Do to finish it."), message)
            self.assertNotIn("_", message)

    def test_wrong_month_text(self) -> None:
        for fmt in ("tally_xml", "zoho_csv", "gstr2b_csv", "gstr3b_json"):
            self.assertEqual(self._error(fmt, "banana"), "Choose a month first.")
        own = self.client.post(
            "/api/v1/export/ca-pack",
            json={"export_format": "zoho_csv", "return_period": "banana"},
        )
        self.assertEqual(own.status_code, 200, own.text)


class TestGstToPayEarlyInTheMonth(_NextMonthCase):
    today = date(2027, 1, 10)
    FALLBACK = (
        "No sales are saved for January 2027 yet. "
        "The GST you pay in January is for December 2026."
    )

    def _save_sales(self, day: str, period: str) -> None:
        rows = shopify_order("#NM-1", day, "1050.00", "50.00")
        self.client.post(
            "/api/v1/workspace/sales/save",
            json={
                "seller_state": "MH",
                "shopify_csv": shopify_csv(rows),
                "recon_date": day,
                "return_period": period,
            },
        )
        self.assertIsNotNone(self.store.get_latest_sales_summary(return_period=period))

    def _ask(self, question: str) -> dict:
        return self._post("/api/v1/founder/assist", {"question": question}).json()

    def test_december_is_answered_until_january_has_sales(self) -> None:
        self._save_sales("2026-12-05", "122026")
        for question in (
            "How much GST do I owe this month?",
            "iss mahine GST kitna bharna padega?",
        ):
            body = self._ask(question)
            lines = body["reply"].split("\n")
            self.assertEqual(lines[0], self.FALLBACK)
            self.assertEqual(lines[1], "For December 2026 you need to pay Rs 50.00 GST.")
            self.assertEqual(body["card_data"]["return_period"], "122026")
        chat = self._post("/api/v1/chat/ask", {"question": "How much GST do I owe this month?"})
        self.assertTrue(chat.json()["assistant_message"]["content"].startswith(self.FALLBACK))

    def test_a_named_month_is_never_replaced(self) -> None:
        self._save_sales("2026-12-05", "122026")
        for question in (
            "How much GST do I owe for January?",
            "How much GST do I owe in 012027?",
            "How much GST do I owe in 01/2027?",
        ):
            body = self._ask(question)
            self.assertEqual(body["card_data"]["return_period"], "012027", question)
            self.assertTrue(
                body["reply"].startswith("No sales are saved for January 2027 yet, so"), question
            )
        named = self._ask("How much GST do I owe in 112026?")
        self.assertEqual(named["card_data"]["return_period"], "112026")

    def test_an_open_question_is_named_as_the_reason_for_a_change(self) -> None:
        rows = shopify_order("#NM-2", "2026-12-06", "1050.00", "0.00")
        self.client.post(
            "/api/v1/workspace/sales/save",
            json={
                "seller_state": "MH",
                "shopify_csv": shopify_csv(rows),
                "recon_date": "2026-12-06",
                "return_period": "122026",
            },
        )
        body = self._ask("How much GST do I owe for December?")
        self.assertEqual(body["card_data"]["orders_included_count"], "1")
        self.assertEqual(body["card_data"]["orders_total_count"], "1")
        self.assertEqual(
            body["reply"].split("\n")[-1],
            "This can still change, because something still needs a check. "
            "Open Money & Tax to see it.",
        )

    def test_no_sales_in_either_month_keeps_the_current_month(self) -> None:
        self._save_sales("2026-10-05", "102026")
        body = self._ask("How much GST do I owe this month?")
        self.assertEqual(body["card_data"]["return_period"], "012027")
        self.assertIn("No sales are saved for January 2027 yet, so", body["reply"])


class TestTextsOnTheScreen(unittest.TestCase):
    def test_chat_answers_keep_their_line_breaks(self) -> None:
        constants = (ROOT / "frontend/src/lib/constants.ts").read_text(encoding="utf-8")
        page = (ROOT / "frontend/src/pages/AskLemonPage.tsx").read_text(encoding="utf-8")
        self.assertIn("export function answerMarkdown(text: string): string {", constants)
        self.assertIn("{answerMarkdown(readableSentence(turn.content))}", page)

    def test_every_list_of_sentences_gets_the_rupee_sign(self) -> None:
        api = (ROOT / "frontend/src/lib/api.ts").read_text(encoding="utf-8")
        names = "".join(re.findall(r"'([^']*)'", api.split("SENTENCE_FIELD = new RegExp(")[1].split(");")[0]))
        sentence_field = re.compile(names.replace("\\\\", "\\"))
        page = (ROOT / "frontend/src/pages/MonthlyFilingTab.tsx").read_text(encoding="utf-8")
        shown = set(re.findall(r"compiledFiling\?\.(\w+) \?\? \[\]", page))
        self.assertGreaterEqual(
            shown, {"open_points", "portal_steps", "money_notes", "orders_excluded_reasons"}
        )
        for field in shown:
            self.assertRegex(field, sentence_field)
        # Values that are sent back or saved as a file stay as they are.
        for field in ("content", "description", "taxable_value", "whatsapp_text"):
            self.assertNotRegex(field, sentence_field)


class TestScreensOpenOnTheMonthToFile(unittest.TestCase):
    def test_app_uses_the_filing_month(self) -> None:
        constants = (ROOT / "frontend/src/lib/constants.ts").read_text(encoding="utf-8")
        app_tsx = (ROOT / "frontend/src/App.tsx").read_text(encoding="utf-8")
        self.assertIn("export function getFilingPeriod(now = new Date()): string {", constants)
        self.assertIn("now.getDate() <= 20 ? 1 : 0", constants)
        self.assertNotIn("getDefaultRealReturnPeriod", constants)
        self.assertEqual(app_tsx.count("getFilingPeriod()"), 5)
        self.assertNotIn("getCurrentReturnPeriod", app_tsx)

    def test_every_page_says_when_bills_are_left_out(self) -> None:
        helper = (ROOT / "frontend/src/lib/caFiles.ts").read_text(encoding="utf-8")
        self.assertIn("excluded_bill_notes?.length", helper)
        self.assertIn("not in it yet. Finish them in To-Do, then download it again.", helper)
        for page in ("SetupPage", "AskLemonPage", "MonthlyFilingTab"):
            source = (ROOT / f"frontend/src/pages/{page}.tsx").read_text(encoding="utf-8")
            self.assertIn("downloadCaFile(format, activeReturnPeriod)", source, page)
            self.assertNotIn("/api/v1/export/ca-pack'", source, page)


if __name__ == "__main__":
    unittest.main()
