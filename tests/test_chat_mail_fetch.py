"""Tests for Track 2 Part B: natural-language Gmail fetch periods, quarters, ranges & chat cards."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from src.api.deps import set_gmail_client
from src.api.main import app, set_workspace_store
from src.api.routers.founder import _extract_gmail_fetch_window, _extract_gmail_search_keyword
from src.ai.gmail_connector import ComposioGmailClient
from src.db.store import WorkspaceStore


class TestGmailFetchWindowParsing(unittest.TestCase):
    def test_date_ranges_quarters_fy_and_filing_month(self) -> None:
        today = date(2026, 12, 24)

        cases = [
            (
                "Fetch bills from 1 Oct to 15 Nov",
                "",
                date(2026, 10, 1),
                date(2026, 11, 15),
                "",
            ),
            (
                "Fetch bills between 2026-10-01 and 2026-10-31",
                "",
                date(2026, 10, 1),
                date(2026, 10, 31),
                "",
            ),
            (
                "Pull Shiprocket bills since 1 Nov 2026",
                "",
                date(2026, 11, 1),
                date(2026, 12, 24),
                "shiprocket",
            ),
            (
                "Pull Q3 bills from Gmail",
                "",
                date(2026, 10, 1),
                date(2026, 12, 24),
                "",
            ),
            (
                "Fetch Q1 FY26-27 GST invoices",
                "",
                date(2026, 4, 1),
                date(2026, 6, 30),
                "",
            ),
            (
                "Fetch Q4 FY25-26 invoices from Gmail",
                "",
                date(2026, 1, 1),
                date(2026, 3, 31),
                "",
            ),
            (
                "Fetch this quarter's bills from Gmail",
                "",
                date(2026, 10, 1),
                date(2026, 12, 24),
                "",
            ),
            (
                "Fetch last quarter bills from Gmail",
                "",
                date(2026, 7, 1),
                date(2026, 9, 30),
                "",
            ),
            (
                "Fetch FY 2026-27 bills from Gmail",
                "",
                date(2026, 4, 1),
                date(2026, 12, 24),
                "",
            ),
            (
                "Pull my bills for this filing month",
                "122026",
                None,
                None,
                "",
            ),
            (
                "Fetch last month bills from Gmail",
                "112026",
                None,
                None,
                "",
            ),
            (
                "Fetch this month GST bills from Gmail",
                "122026",
                None,
                None,
                "",
            ),
            (
                "Fetch Shiprocket bills for Nov",
                "112026",
                None,
                None,
                "shiprocket",
            ),
            (
                "Fetch November GST bills",
                "112026",
                None,
                None,
                "",
            ),
            (
                "Fetch invoices from my Gmail from last 90 days",
                "",
                None,
                None,
                "",
            ),
            (
                "fetch my invoices from gmail",
                "",
                None,
                None,
                "",
            ),
        ]

        for prompt, exp_period, exp_from, exp_to, exp_kw in cases:
            with self.subTest(prompt=prompt):
                _days, rp, d_from, d_to, _label, kw_src = _extract_gmail_fetch_window(
                    prompt, today=today
                )
                self.assertEqual(rp, exp_period)
                self.assertEqual(d_from, exp_from)
                self.assertEqual(d_to, exp_to)
                self.assertEqual(_extract_gmail_search_keyword(kw_src).lower(), exp_kw)

        # Up to and including the 20th, "this filing month" resolves to the previous month.
        _days, rp_15, d_from_15, d_to_15, _label_15, _kw_15 = _extract_gmail_fetch_window(
            "Pull my bills for this filing month", today=date(2026, 12, 15)
        )
        self.assertEqual((rp_15, d_from_15, d_to_15), ("112026", None, None))


class TestChatGmailPeriodCardData(unittest.TestCase):
    def test_chat_assist_passes_date_range_and_returns_period_metadata(self) -> None:
        captured_queries: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v3.1/connected_accounts":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "ca_test_1",
                                "status": "ACTIVE",
                                "toolkit": {"slug": "gmail"},
                                "data": {"email": "bills@kora.example"},
                            }
                        ]
                    },
                )
            if path == "/api/v3.1/tools/execute/GMAIL_FETCH_EMAILS":
                import json

                body = json.loads(request.content.decode("utf-8"))
                captured_queries.append(str(body.get("arguments", {}).get("query", "")))
                return httpx.Response(200, json={"successful": True, "data": {"messages": []}})
            return httpx.Response(404, json={})

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "chat_mail.db")
            set_workspace_store(store)
            set_gmail_client(
                ComposioGmailClient(api_key="test_key", transport=httpx.MockTransport(handler))
            )
            try:
                client = TestClient(app)
                with patch(
                    "src.api.routers.founder.default_today_ist",
                    return_value=date(2026, 12, 24),
                ):
                    r = client.post(
                        "/api/v1/founder/assist",
                        json={"question": "Fetch bills from Gmail from 1 Oct to 15 Nov"},
                    )
                self.assertEqual(r.status_code, 200, r.text)
                body = r.json()
                self.assertEqual(body["card_type"], "gmail_sync_result")
                cd = body["card_data"]
                self.assertEqual(cd["date_from"], "2026-10-01")
                self.assertEqual(cd["date_to"], "2026-11-15")
                self.assertEqual(cd["period_label"], "1 Oct 2026 – 15 Nov 2026")
                self.assertEqual(cd["filing_month_label"], "December 2026")
                self.assertEqual(cd["current_month_label"], "December 2026")
                self.assertEqual(cd["prev_month_label"], "November 2026")
                self.assertTrue(captured_queries)
                self.assertIn("after:2026/09/30", captured_queries[-1])
                self.assertIn("before:2026/11/26", captured_queries[-1])
            finally:
                set_gmail_client(None)
                set_workspace_store(None)


if __name__ == "__main__":
    unittest.main()
