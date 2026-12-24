"""Unit, security, and FastAPI API tests for Composio 1-Click Gmail Invoice Connector."""

from __future__ import annotations

import base64
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.ai.gmail_connector import ComposioGmailClient
from src.api.main import app, set_gmail_client, set_workspace_store
from src.db.store import WorkspaceStore


setUpModule = hold_december_2026


class TestComposioGmailConnector(unittest.TestCase):
    def setUp(self) -> None:
        self._env_patch = patch.dict(os.environ, {"LEMON_OFFLINE_MODE": "1"})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def test_unconfigured_status_returns_setup_steps_without_crash(self) -> None:
        client = ComposioGmailClient(api_key="", auth_config_id="")
        status = client.get_connection_status()
        self.assertFalse(status.configured)
        self.assertFalse(status.connected)
        self.assertEqual(status.mode, "composio_key_missing")
        self.assertEqual(len(status.setup_steps), 3)

        link_resp = client.create_connect_link()
        self.assertEqual(link_resp.safe_end_state.value, "needs_review")
        self.assertEqual(link_resp.redirect_url, "")
        self.assertEqual(len(link_resp.setup_steps), 3)

    def test_security_blocks_ssrf_and_write_tools(self) -> None:
        with self.assertRaises(ValueError):
            ComposioGmailClient(api_key="test_key", base_url="http://127.0.0.1:8080")
        with self.assertRaises(ValueError):
            ComposioGmailClient(api_key="test_key", base_url="https://evil.example.com")

        client = ComposioGmailClient(api_key="test_key")
        with self.assertRaises(ValueError):
            client._execute_tool(
                "GMAIL_SEND_EMAIL",
                user_id="u1",
                connected_account_id="ca_1",
                arguments={"to": "someone@example.com"},
            )
        with self.assertRaises(ValueError):
            client._execute_tool(
                "GMAIL_DELETE_MESSAGE",
                user_id="u1",
                connected_account_id="ca_1",
                arguments={"message_id": "m1"},
            )

    def test_mocked_composio_auth_link_and_live_fetch(self) -> None:
        invoice_bytes = "\n".join(
            [
                "Vendor: Shree Ganesh Packaging Works",
                "Vendor GSTIN: 27AABCP3322K1ZI",
                "Buyer GSTIN: 27AABCL1234C1Z4",
                "Invoice No: SGP/2627/991",
                "Invoice Date: 2026-12-14",
                "HSN: 481910",
                "Description: D2C Corrugated Mailer Boxes",
                "Taxable Value: 10000.00",
                "CGST: 250.00",
                "SGST: 250.00",
                "Total: 10500.00",
            ]
        ).encode("utf-8")
        invoice_b64 = base64.urlsafe_b64encode(invoice_bytes).decode("ascii")

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v3.1/auth_configs" and request.method == "GET":
                return httpx.Response(200, json={"items": []})
            if path == "/api/v3.1/auth_configs" and request.method == "POST":
                return httpx.Response(201, json={"id": "ac_gmail_test_01"})
            if path == "/api/v3.1/connected_accounts/link" and request.method == "POST":
                return httpx.Response(
                    201,
                    json={
                        "redirect_url": "https://backend.composio.dev/api/v3.1/oauth/mock-consent",
                        "connected_account_id": "ca_gmail_01",
                        "expires_at": "2026-12-15T12:00:00Z",
                    },
                )
            if path == "/api/v3.1/connected_accounts" and request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "ca_gmail_01",
                                "status": "ACTIVE",
                                "toolkit": {"slug": "gmail"},
                                "data": {"email": "founder@lemonapparel.in"},
                            }
                        ]
                    },
                )
            if path == "/api/v3.1/tools/execute/GMAIL_FETCH_EMAILS":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "messages": [
                                {
                                    "messageId": "msg-live-01",
                                    "sender": "billing@ganeshpack.in",
                                    "subject": "Invoice SGP/2627/991",
                                    "messageTimestamp": "2026-12-14T10:00:00Z",
                                    "attachments": [
                                        {
                                            "attachmentId": "att-live-01",
                                            "filename": "SGP_991.txt",
                                            "mimeType": "text/plain",
                                        },
                                        {
                                            "attachmentId": "att-zip-02",
                                            "filename": "archive.zip",
                                            "mimeType": "application/zip",
                                        },
                                    ],
                                }
                            ]
                        },
                    },
                )
            if path == "/api/v3.1/tools/execute/GMAIL_GET_ATTACHMENT":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "name": "SGP_991.txt",
                            "mimetype": "text/plain",
                            "base64": invoice_b64,
                        },
                    },
                )
            return httpx.Response(404, json={"error": f"Unexpected {request.method} {path}"})

        transport = httpx.MockTransport(handler)
        client = ComposioGmailClient(
            api_key="composio_live_test_token",
            user_id="founder-test-1",
            transport=transport,
        )

        link = client.create_connect_link(callback_url="http://127.0.0.1:8000/?gmail_connected=1")
        self.assertEqual(link.safe_end_state.value, "auto_verified")
        self.assertEqual(link.auth_config_id, "ac_gmail_test_01")
        self.assertIn("oauth/mock-consent", link.redirect_url)

        status = client.get_connection_status()
        self.assertTrue(status.configured)
        self.assertTrue(status.connected)
        self.assertEqual(status.email_address, "founder@lemonapparel.in")

        mode, query_used, accts_synced, scanned, atts, skipped = client.fetch_invoice_attachments(
            days_back=30, max_emails=10, demo_mode=False
        )
        self.assertEqual(mode, "live_composio")
        self.assertIn("has:attachment", query_used)
        self.assertEqual(accts_synced, 1)
        self.assertEqual(scanned, 1)
        self.assertEqual(len(atts), 1)
        self.assertEqual(atts[0].filename, "SGP_991.txt")
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0][4], "archive.zip")

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "gmail_live_test.db")
            set_workspace_store(store)
            set_gmail_client(client)
            try:
                api = TestClient(app)
                r_status = api.get("/api/v1/gmail/status")
                self.assertEqual(r_status.status_code, 200)
                self.assertTrue(r_status.json()["connected"])

                r_connect = api.post("/api/v1/gmail/connect", json={})
                self.assertEqual(r_connect.status_code, 200)
                self.assertIn("oauth/mock-consent", r_connect.json()["redirect_url"])

                r_sync = api.post("/api/v1/gmail/sync", json={"days_back": 30, "demo_mode": False})
                self.assertEqual(r_sync.status_code, 200)
                payload = r_sync.json()
                self.assertEqual(payload["safe_end_state"], "auto_verified")
                self.assertEqual(payload["mode"], "live_composio")
                self.assertEqual(payload["imported_count"], 1)
                self.assertEqual(payload["unsupported_skipped_count"], 1)
                self.assertEqual(payload["auto_verified_count"], 1)
                self.assertEqual(payload["items"][1]["vendor_name"], "Shree Ganesh Packaging Works")
            finally:
                set_gmail_client(None)
                set_workspace_store(None)

    def test_demo_gmail_sync_persists_to_sqlite_and_skips_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "gmail_demo_test.db")
            client = ComposioGmailClient(api_key="", auth_config_id="")
            set_workspace_store(store)
            set_gmail_client(client)
            try:
                api = TestClient(app)
                r1 = api.post("/api/v1/gmail/sync", json={"days_back": 30, "demo_mode": True})
                self.assertEqual(r1.status_code, 422)
                body1 = r1.json()["result"]
                self.assertEqual(body1["safe_end_state"], "needs_review")
                self.assertEqual(body1["mode"], "demo_preview")
                self.assertEqual(body1["accounts_synced"], 2)
                self.assertEqual(body1["emails_scanned"], 4)
                self.assertEqual(body1["imported_count"], 3)
                self.assertEqual(body1["auto_verified_count"], 1)
                self.assertEqual(body1["needs_review_count"], 2)
                self.assertEqual(body1["duplicate_skipped_count"], 1)
                self.assertEqual(body1["cross_inbox_duplicate_count"], 1)
                self.assertEqual(body1["batch"]["verified_goods_itc"], "800.00")

                ws = api.get("/api/v1/workspace/state").json()
                self.assertEqual(ws["total_bills"], 3)
                self.assertEqual(ws["verified_goods_itc"], "800.00")
                self.assertTrue(ws["books_balanced"])

                r_status = api.get("/api/v1/gmail/status").json()
                self.assertEqual(r_status["synced_emails_count"], 4)

                # Re-syncing identical emails must skip all 4 without double booking.
                r2 = api.post("/api/v1/gmail/sync", json={"days_back": 30, "demo_mode": True})
                self.assertEqual(r2.status_code, 200)
                body2 = r2.json()
                self.assertEqual(body2["safe_end_state"], "auto_verified")
                self.assertEqual(body2["imported_count"], 0)
                self.assertEqual(body2["duplicate_skipped_count"], 4)
                self.assertTrue(
                    all(item["status"] == "skipped_duplicate" for item in body2["items"])
                )

                # Reset workspace also clears Gmail dedup tracking so preview works again.
                api.post("/api/v1/workspace/reset", json={"confirm": True})
                r3 = api.post("/api/v1/gmail/sync", json={"days_back": 30, "demo_mode": True})
                self.assertEqual(r3.json()["result"]["imported_count"], 3)
            finally:
                set_gmail_client(None)
                set_workspace_store(None)

    def test_multi_gmail_sync_disconnect_and_cross_inbox_dedup(self) -> None:
        bill_text = "\n".join(
            [
                "Vendor: Arvind Textile Mills Ltd",
                "Vendor GSTIN: 27AABCA4410R1ZK",
                "Buyer GSTIN: 27AABCL1234C1Z4",
                "Invoice No: AT/2627/888",
                "Invoice Date: 2026-12-14",
                "HSN: 600622",
                "Description: Cotton Terry Knitted Fabric",
                "Taxable Value: 20000.00",
                "CGST: 500.00",
                "SGST: 500.00",
                "Total: 21000.00",
            ]
        ).encode("utf-8")
        bill_b64 = base64.urlsafe_b64encode(bill_text).decode("ascii")
        deleted_ids: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v3.1/connected_accounts" and request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "ca_acct_01",
                                "status": "ACTIVE",
                                "alias": "accounts",
                                "toolkit": {"slug": "gmail"},
                                "data": {"email": "accounts@lemonapparel.in"},
                            },
                            {
                                "id": "ca_founder_02",
                                "status": "ACTIVE",
                                "alias": "founder",
                                "toolkit": {"slug": "gmail"},
                                "data": {"email": "founder@lemonapparel.in"},
                            },
                        ]
                    },
                )
            if path.startswith("/api/v3.1/connected_accounts/") and request.method == "DELETE":
                deleted_ids.append(path.rsplit("/", 1)[-1])
                return httpx.Response(200, json={"deleted": True})
            if path == "/api/v3.1/tools/execute/GMAIL_FETCH_EMAILS":
                body = request.read().decode("utf-8")
                is_founder = "ca_founder_02" in body
                msg_id = "msg-fnd-01" if is_founder else "msg-acc-01"
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "messages": [
                                {
                                    "messageId": msg_id,
                                    "sender": "billing@arvindtextiles.in",
                                    "subject": "Invoice AT/2627/888",
                                    "attachments": [
                                        {
                                            "attachmentId": "att-888",
                                            "filename": "AT_888.txt",
                                            "mimeType": "text/plain",
                                            "base64": bill_b64,
                                        }
                                    ],
                                }
                            ]
                        }
                    },
                )
            return httpx.Response(404, json={})

        client = ComposioGmailClient(
            api_key="composio_live_multi_key",
            user_id="founder-multi",
            transport=httpx.MockTransport(handler),
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "gmail_multi_test.db")
            set_workspace_store(store)
            set_gmail_client(client)
            try:
                api = TestClient(app)
                st = api.get("/api/v1/gmail/status").json()
                self.assertEqual(st["connected_accounts_count"], 2)
                self.assertEqual(len(st["connected_accounts"]), 2)

                sync_res = api.post(
                    "/api/v1/gmail/sync", json={"days_back": 30, "demo_mode": False}
                )
                self.assertEqual(sync_res.status_code, 200)
                data = sync_res.json()
                self.assertEqual(data["accounts_synced"], 2)
                self.assertEqual(data["emails_scanned"], 2)
                self.assertEqual(data["imported_count"], 1)
                self.assertEqual(data["cross_inbox_duplicate_count"], 1)
                self.assertEqual(data["items"][0]["account_label"], "accounts@lemonapparel.in")
                self.assertEqual(data["items"][1]["account_label"], "founder@lemonapparel.in")
                self.assertIn("is already saved", data["items"][1]["plain_english_note"])

                # Path-traversal / invalid ID blocked cleanly on disconnect
                bad_disc = api.delete("/api/v1/gmail/accounts/bad;id")
                self.assertEqual(bad_disc.status_code, 422)
                self.assertEqual(bad_disc.json()["safe_end_state"], "hard_integrity_block")

                # Valid disconnect succeeds
                ok_disc = api.delete("/api/v1/gmail/accounts/ca_founder_02")
                self.assertEqual(ok_disc.status_code, 200)
                self.assertTrue(ok_disc.json()["disconnected"])
                self.assertEqual(deleted_ids, ["ca_founder_02"])
            finally:
                set_gmail_client(None)
                set_workspace_store(None)

    def test_gmail_s3url_rejects_private_network_hosts(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v3.1/connected_accounts":
                return httpx.Response(
                    200,
                    json={"items": [{"id": "ca_1", "status": "ACTIVE", "toolkit": {"slug": "gmail"}}]},
                )
            if path == "/api/v3.1/tools/execute/GMAIL_FETCH_EMAILS":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "messages": [
                                {
                                    "messageId": "m1",
                                    "sender": "bad@example.com",
                                    "subject": "SSRF attempt",
                                    "attachments": [
                                        {
                                            "attachmentId": "a1",
                                            "filename": "inv.pdf",
                                            "mimeType": "application/pdf",
                                        }
                                    ],
                                }
                            ]
                        }
                    },
                )
            if path == "/api/v3.1/tools/execute/GMAIL_GET_ATTACHMENT":
                return httpx.Response(
                    200,
                    json={"data": {"s3url": "http://169.254.169.254/latest/meta-data/"}},
                )
            return httpx.Response(404, json={})

        client = ComposioGmailClient(
            api_key="test_key",
            transport=httpx.MockTransport(handler),
        )
        with self.assertRaises(ValueError):
            client.fetch_invoice_attachments(demo_mode=False)

    def test_create_connect_link_allows_multiple_and_deduplicates_alias(self) -> None:
        import json as _json

        captured_bodies: list[dict[str, object]] = []
        deleted_stale: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v3.1/connected_accounts" and request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "ca_active_1",
                                "status": "ACTIVE",
                                "alias": "Work-Gmail",
                                "toolkit": {"slug": "gmail"},
                            },
                            {
                                "id": "ca_stale_2",
                                "status": "INITIATED",
                                "alias": "Work-Gmail",
                                "toolkit": {"slug": "gmail"},
                            },
                        ]
                    },
                )
            if path == "/api/v3.1/connected_accounts/ca_stale_2" and request.method == "DELETE":
                deleted_stale.append("ca_stale_2")
                return httpx.Response(200, json={"success": True})
            if path == "/api/v3.1/connected_accounts/link" and request.method == "POST":
                body = _json.loads(request.content.decode("utf-8"))
                captured_bodies.append(body)
                if body.get("alias") == "Force-Err":
                    return httpx.Response(
                        400,
                        json={"error": {"message": "Multiple connected accounts disallowed"}},
                    )
                return httpx.Response(
                    201,
                    json={
                        "redirect_url": "https://backend.composio.dev/connect/test2",
                        "connected_account_id": "ca_new_2",
                    },
                )
            return httpx.Response(404, json={})

        client = ComposioGmailClient(
            api_key="test_key",
            auth_config_id="ac_gmail_1",
            transport=httpx.MockTransport(handler),
        )
        res = client.create_connect_link(alias="Work Gmail")
        self.assertEqual(res.safe_end_state.value, "auto_verified")
        self.assertEqual(deleted_stale, ["ca_stale_2"])
        self.assertEqual(len(captured_bodies), 1)
        self.assertNotIn("allow_multiple", captured_bodies[0])  # not part of the v3.1 request
        self.assertEqual(captured_bodies[0]["alias"], "Work-Gmail-2")

        err_res = client.create_connect_link(alias="Force Err")
        self.assertEqual(err_res.mode, "composio_error")
        self.assertIn("Multiple connected accounts disallowed", err_res.plain_english_message)

    def test_live_composio_v3_attachment_list_and_r2_download(self) -> None:
        import json as _json

        invoice_bytes = "\n".join(
            [
                "Vendor: Shree Ganesh Packaging Works",
                "Vendor GSTIN: 27AABCP3322K1ZI",
                "Invoice No: SGP/2627/992",
                "Invoice Date: 2026-12-14",
                "HSN: 481910",
                "Description: D2C Corrugated Mailer Boxes",
                "Taxable Value: 10000.00",
                "CGST: 250.00",
                "SGST: 250.00",
                "Total: 10500.00",
            ]
        ).encode("utf-8")
        captured_fetch_args: list[dict[str, object]] = []
        captured_att_args: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "temp.abc123.r2.cloudflarestorage.com":
                return httpx.Response(200, content=invoice_bytes)
            path = request.url.path
            if path == "/api/v3.1/connected_accounts":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "ca_v3_1",
                                "status": "ACTIVE",
                                "alias": "Accounts-Gmail",
                                "toolkit": {"slug": "gmail"},
                            }
                        ]
                    },
                )
            if path == "/api/v3.1/tools/execute/GMAIL_FETCH_EMAILS":
                body = _json.loads(request.content.decode("utf-8"))
                captured_fetch_args.append(body.get("arguments", {}))
                return httpx.Response(
                    200,
                    json={
                        "successful": True,
                        "data": {
                            "messages": [
                                {
                                    "messageId": "msg-v3-01",
                                    "sender": "billing@ganeshpack.in",
                                    "subject": "Invoice SGP/2627/992",
                                    "messageTimestamp": "2026-12-14T10:00:00Z",
                                    "attachmentList": [
                                        {
                                            "attachmentId": "att-v3-01",
                                            "filename": "inv.txt",
                                            "mimeType": "application/octet-stream",
                                        }
                                    ],
                                }
                            ]
                        },
                    },
                )
            if path == "/api/v3.1/tools/execute/GMAIL_GET_ATTACHMENT":
                body = _json.loads(request.content.decode("utf-8"))
                captured_att_args.append(body.get("arguments", {}))
                return httpx.Response(
                    200,
                    json={
                        "successful": True,
                        "data": {
                            "file": {
                                "name": "inv.txt",
                                "mimetype": "text/plain",
                                "s3url": "https://temp.abc123.r2.cloudflarestorage.com/att/inv.txt",
                            }
                        },
                    },
                )
            return httpx.Response(404, json={})

        self.assertEqual(
            ComposioGmailClient.build_invoice_query(days_back=90, custom_query="Amazon"),
            "has:attachment newer_than:90d (Amazon) "
            "-category:promotions -category:social -category:forums -in:spam -in:trash",
        )
        self.assertEqual(
            ComposioGmailClient.build_invoice_query(custom_query="from:billing@vendor.com"),
            "from:billing@vendor.com",
        )

        client = ComposioGmailClient(
            api_key="test_key",
            transport=httpx.MockTransport(handler),
        )
        mode, query_used, accts_synced, scanned, atts, skipped = client.fetch_invoice_attachments(
            days_back=30, max_emails=10, demo_mode=False
        )
        self.assertEqual(mode, "live_composio")
        self.assertIn("has:attachment", query_used)
        self.assertEqual(accts_synced, 1)
        self.assertEqual(scanned, 1)
        self.assertEqual(len(skipped), 0)
        self.assertEqual(len(captured_fetch_args), 1)
        self.assertIn("query", captured_fetch_args[0])
        self.assertNotIn("q", captured_fetch_args[0])
        self.assertEqual(len(captured_att_args), 1)
        self.assertEqual(captured_att_args[0].get("file_name"), "inv.txt")
        self.assertEqual(len(atts), 1)
        self.assertEqual(atts[0].filename, "inv.txt")
        self.assertEqual(atts[0].mime_type, "text/plain")
        self.assertEqual(atts[0].file_bytes, invoice_bytes)

    def test_gmail_gst_screening_encrypted_pdf_and_document_viewer(self) -> None:
        from src.ai.bill_extractor import screen_document_for_gst_relevance

        self.assertFalse(
            screen_document_for_gst_relevance(
                filename="slice_statement_Nov_2026.pdf",
                is_encrypted=True,
                brand_name="SOTBY LLP",
                brand_gstin="27AGBFS4205J1ZZ",
            ).is_relevant_gst_invoice
        )
        self.assertFalse(
            screen_document_for_gst_relevance(
                filename="Sanction Letter.pdf",
                subject="The loan has been disbursed",
                raw_text="North East Hire Purchase Company Loan Sanction Letter EMI Rs 16099.20",
                brand_name="SOTBY LLP",
                brand_gstin="27AGBFS4205J1ZZ",
            ).is_relevant_gst_invoice
        )
        self.assertFalse(
            screen_document_for_gst_relevance(
                filename="Startup India Registration.pdf",
                subject="Proposal for SOTBY LLP",
                raw_text="Gold Standard Legal Facilitation Proposal Fee Rs 5499",
                brand_name="SOTBY LLP",
                brand_gstin="27AGBFS4205J1ZZ",
            ).is_relevant_gst_invoice
        )
        self.assertFalse(
            screen_document_for_gst_relevance(
                filename="swiggy.pdf",
                subject="You are now a Swiggy One member!",
                raw_text="Tax Invoice for Swiggy One personal membership Rs 99",
                brand_name="SOTBY LLP",
                brand_gstin="27AGBFS4205J1ZZ",
            ).is_relevant_gst_invoice
        )
        self.assertFalse(
            screen_document_for_gst_relevance(
                filename="other_co.txt",
                raw_text=(
                    "Tax Invoice\nVendor GSTIN: 27AABCP3322K1ZI\n"
                    "Billed To GSTIN: 29AABCK1234F1Z5\nTotal: 1180.00"
                ),
                brand_name="SOTBY LLP",
                brand_gstin="27AGBFS4205J1ZZ",
            ).is_relevant_gst_invoice
        )
        self.assertTrue(
            screen_document_for_gst_relevance(
                filename="valid_bill.txt",
                raw_text=(
                    "Tax Invoice\nVendor: Arvind Mills\nVendor GSTIN: 27AABCA4410R1ZK\n"
                    "Buyer GSTIN: 27AGBFS4205J1ZZ\nCGST: 250.00\nSGST: 250.00\nTotal: 10500.00"
                ),
                brand_name="SOTBY LLP",
                brand_gstin="27AGBFS4205J1ZZ",
            ).is_relevant_gst_invoice
        )

        valid_invoice = "\n".join(
            [
                "Vendor: Shree Ganesh Packaging Works",
                "Vendor GSTIN: 27AABCP3322K1ZI",
                "Buyer GSTIN: 27AGBFS4205J1ZZ",
                "Invoice No: SGP/2627/998",
                "Invoice Date: 2026-12-14",
                "HSN: 481910",
                "Description: Corrugated Boxes",
                "Taxable Value: 10000.00",
                "CGST: 250.00",
                "SGST: 250.00",
                "Total: 10500.00",
            ]
        ).encode("utf-8")
        encrypted_pdf = b"%PDF-1.4\n1 0 obj << /Encrypt 2 0 R >> endobj\n"
        sanction_txt = b"Sanction Letter for personal loan disbursement Rs 16099.20"
        proposal_txt = b"Proposal for Startup India Legal Facilitation Rs 5499.00"

        rotated_att_id = ["att-valid-v1"]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v3.1/connected_accounts":
                return httpx.Response(
                    200,
                    json={"items": [{"id": "ca_scr_1", "status": "ACTIVE", "alias": "Work", "toolkit": {"slug": "gmail"}}]},
                )
            if request.url.path == "/api/v3.1/tools/execute/GMAIL_FETCH_EMAILS":
                return httpx.Response(
                    200,
                    json={
                        "successful": True,
                        "data": {
                            "messages": [
                                {
                                    "messageId": "msg-scr-01",
                                    "sender": "billing@ganeshpack.in",
                                    "subject": "Tax Invoice SGP/2627/998",
                                    "attachmentList": [
                                        {
                                            "attachmentId": rotated_att_id[0],
                                            "filename": "SGP_998.txt",
                                            "mimeType": "text/plain",
                                            "base64": base64.urlsafe_b64encode(valid_invoice).decode("ascii"),
                                        },
                                        {
                                            "attachmentId": "att-enc-1",
                                            "filename": "slice_statement.pdf",
                                            "mimeType": "application/pdf",
                                            "base64": base64.urlsafe_b64encode(encrypted_pdf).decode("ascii"),
                                        },
                                        {
                                            "attachmentId": "att-loan-1",
                                            "filename": "Sanction Letter.txt",
                                            "mimeType": "text/plain",
                                            "base64": base64.urlsafe_b64encode(sanction_txt).decode("ascii"),
                                        },
                                        {
                                            "attachmentId": "att-prop-1",
                                            "filename": "Startup Proposal.txt",
                                            "mimeType": "text/plain",
                                            "base64": base64.urlsafe_b64encode(proposal_txt).decode("ascii"),
                                        },
                                    ],
                                }
                            ]
                        },
                    },
                )
            return httpx.Response(404, json={})

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "screen_doc.db")
            set_workspace_store(store)
            set_gmail_client(
                ComposioGmailClient(
                    api_key="test_key",
                    transport=httpx.MockTransport(handler),
                )
            )
            try:
                api = TestClient(app)
                api.post(
                    "/api/v1/workspace/profile",
                    json={
                        "brand_name": "SOTBY LLP",
                        "brand_state": "MH",
                        "brand_gstin": "27AGBFS4205J1ZZ",
                        "entity_type": "llp",
                        "prior_fy_turnover_inr": "1200000.00",
                    },
                )
                r1 = api.post("/api/v1/gmail/sync", json={"days_back": 30, "demo_mode": False})
                self.assertEqual(r1.status_code, 200)
                body = r1.json()
                self.assertEqual(body["imported_count"], 1)
                self.assertEqual(body["filtered_out_count"], 3)

                ws = api.get("/api/v1/workspace/state").json()
                self.assertEqual(ws["total_bills"], 1)
                bill_rec = ws["verified_bills"][0]
                self.assertTrue(bill_rec["has_document"])

                doc_res = api.get(f"/api/v1/workspace/bills/{bill_rec['bill_id']}/document")
                self.assertEqual(doc_res.status_code, 200)
                self.assertIn("inline", doc_res.headers.get("content-disposition", ""))
                self.assertEqual(doc_res.content, valid_invoice)

                # Rotate Gmail's attachmentId on same message + filename -> still deduplicated
                rotated_att_id[0] = "att-valid-v2-rotated"
                r2 = api.post("/api/v1/gmail/sync", json={"days_back": 30, "demo_mode": False})
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.json()["imported_count"], 0)
                self.assertEqual(r2.json()["duplicate_skipped_count"], 1)
            finally:
                set_gmail_client(None)
                set_workspace_store(None)

    def test_strict_company_gstin_own_sales_and_usd_saas_normalization(self) -> None:
        from decimal import Decimal
        from src.ai.bill_extractor import _draft_from_gemini_json, screen_document_for_gst_relevance
        from src.schema import PurchaseBillSource

        # 1. Bharti Airtel monthly broadband statement without company GSTIN -> rejected
        airtel_txt = (
            "Wi-Fi+TV Monthly Statement\nSnehil Parashar\n"
            "Registered Email: leonmatrix5@gmail.com\nTaxes 191.66\nTotal: 3143.28"
        )
        self.assertFalse(
            screen_document_for_gst_relevance(
                filename="10101034090474_Nov2026.pdf",
                raw_text=airtel_txt,
                brand_name="SOTBY LLP",
                brand_gstin="27AGBFS4205J1ZZ",
            ).is_relevant_gst_invoice
        )

        # 2. Personal Runway B2C bill without company GSTIN -> rejected
        personal_runway = (
            "Invoice\nInvoice number I7V7IKMP-0001\nRunway AI, Inc. Bill to\n"
            "Snehil Parashar\nFlat 104, Swaraj Building\nGST - India -18% $8.55\nTotal $56.05 USD"
        )
        self.assertFalse(
            screen_document_for_gst_relevance(
                filename="Invoice-I7V7IKMP-0001.pdf",
                sender="invoice+statements@runwayml.com",
                raw_text=personal_runway,
                brand_name="SOTBY LLP",
                brand_gstin="27AGBFS4205J1ZZ",
            ).is_relevant_gst_invoice
        )

        # 3. Own outward sales invoice (SOTBY LLP as seller) -> rejected
        own_sales = (
            "Tax Invoice\nORIGINAL FOR RECIPIENT\nSOTBY LLP (Darenz)\n"
            "Bldg No. 8 WeWork Raheja Woods\nGSTIN: 27AGBFS4205J1ZZ\n"
            "Bill to / Ship to: Yash, Kondhwa Budruk, Pune 411060\nTotal: 5596.20\n"
            "For SOTBY LLP\nAuthorised Signatory"
        )
        self.assertFalse(
            screen_document_for_gst_relevance(
                filename="DZ-26-27-0001_Yash_Tax_Invoice.pdf",
                raw_text=own_sales,
                brand_name="SOTBY LLP",
                brand_gstin="27AGBFS4205J1ZZ",
            ).is_relevant_gst_invoice
        )

        # 4. Valid UNITEE purchase invoice with SOTBY LLP as Bill To GSTIN -> accepted
        unitee_bill = "\n".join(
            [
                "Vendor: UNITEE STUDIOS PRIVATE LIMITED",
                "Vendor GSTIN: 27AADCU3575G1Z5",
                "Buyer GSTIN: 27AGBFS4205J1ZZ",
                "Invoice No: UC/PRD/09830",
                "Invoice Date: 2026-10-26",
                "HSN: 610910",
                "Description: Cotton Oversized Tees",
                "Taxable Value: 4540.00",
                "CGST: 113.50",
                "SGST: 113.50",
                "Total: 4767.00",
            ]
        )
        self.assertTrue(
            screen_document_for_gst_relevance(
                filename="UC-PRD-09830_Unitee_Product_Invoice.pdf",
                raw_text=unitee_bill,
                brand_name="SOTBY LLP",
                brand_gstin="27AGBFS4205J1ZZ",
            ).is_relevant_gst_invoice
        )

        # 5. Legitimate Runway B2B SaaS invoice: strip EU372077818 VAT & convert $5 USD -> ₹425.00
        b2b_runway = (
            "Invoice\nInvoice number I7V7IKMP-0024\nRunway AI, Inc. @runwayml Bill to\n"
            "228 Park Ave S SOTBY LLP\nPune Maharashtra India\n"
            "EU OSS VAT EU372077818\nIN GST 27AGBFS4205J1ZZ\n$5.00 USD due November 23, 2026"
        )
        self.assertTrue(
            screen_document_for_gst_relevance(
                filename="Invoice-I7V7IKMP-0024.pdf",
                sender="invoice+statements@runwayml.com",
                raw_text=b2b_runway,
                brand_name="SOTBY LLP",
                brand_gstin="27AGBFS4205J1ZZ",
            ).is_relevant_gst_invoice
        )
        ai_draft = _draft_from_gemini_json(
            {
                "vendor_name": "Runway AI, Inc.",
                "vendor_gstin": "EU372077818",
                "invoice_no": "I7V7IKMP-0024",
                "currency": "USD",
                "usd_amount": "5.00",
                "fx_rate": "85.00",
                "taxable_value": "5.00",
                "total_amount": "5.00",
                "confidence": "0.96",
            },
            source=PurchaseBillSource.GMAIL_SYNC,
            filename="Invoice-I7V7IKMP-0024.pdf",
            bill_id="GMAIL-RUNWAY-24",
            ai_cost_inr=Decimal("0.01"),
            raw_excerpt=b2b_runway,
        )
        self.assertEqual(ai_draft.vendor_gstin, "")
        self.assertEqual(ai_draft.usd_amount, Decimal("5.00"))
        self.assertEqual(ai_draft.taxable_value, Decimal("425.00"))
        self.assertEqual(ai_draft.total_amount, Decimal("425.00"))

        # 6. Companion Receipt-*.pdf in same email as Invoice-*.pdf is skipped cleanly
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v3.1/connected_accounts":
                return httpx.Response(
                    200,
                    json={"items": [{"id": "ca_rw_1", "status": "ACTIVE", "alias": "Work", "toolkit": {"slug": "gmail"}}]},
                )
            if request.url.path == "/api/v3.1/tools/execute/GMAIL_FETCH_EMAILS":
                return httpx.Response(
                    200,
                    json={
                        "successful": True,
                        "data": {
                            "messages": [
                                {
                                    "messageId": "msg-rw-24",
                                    "sender": "invoice+statements@runwayml.com",
                                    "subject": "Your receipt from Runway AI #2420",
                                    "attachmentList": [
                                        {
                                            "attachmentId": "att-inv-24",
                                            "filename": "Invoice-I7V7IKMP-0024.pdf",
                                            "mimeType": "text/plain",
                                            "base64": base64.urlsafe_b64encode(unitee_bill.encode("utf-8")).decode("ascii"),
                                        },
                                        {
                                            "attachmentId": "att-rec-24",
                                            "filename": "Receipt-2420-4473.pdf",
                                            "mimeType": "text/plain",
                                            "base64": base64.urlsafe_b64encode(unitee_bill.encode("utf-8")).decode("ascii"),
                                        },
                                    ],
                                }
                            ]
                        },
                    },
                )
            return httpx.Response(404, json={})

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "companion_receipt.db")
            set_workspace_store(store)
            set_gmail_client(ComposioGmailClient(api_key="test_key", transport=httpx.MockTransport(handler)))
            try:
                api = TestClient(app)
                api.post(
                    "/api/v1/workspace/profile",
                    json={
                        "brand_name": "SOTBY LLP",
                        "brand_state": "MH",
                        "brand_gstin": "27AGBFS4205J1ZZ",
                        "entity_type": "llp",
                        "prior_fy_turnover_inr": "1200000.00",
                    },
                )
                r = api.post("/api/v1/gmail/sync", json={"days_back": 30, "demo_mode": False})
                self.assertEqual(r.status_code, 200)
                body = r.json()
                self.assertEqual(body["imported_count"], 1)
                # The receipt is left out. It was never saved, so it is no "already saved" file.
                self.assertEqual(body["filtered_out_count"], 1)
                self.assertEqual(body["duplicate_skipped_count"], 0)
            finally:
                set_gmail_client(None)
                set_workspace_store(None)

        # 7. Even when brand_gstin is blank (brand_name='SOTBY LLP'), Airtel/personal Runway/own sales
        # are still strictly rejected while SOTBY LLP purchase invoices pass.
        self.assertFalse(
            screen_document_for_gst_relevance(
                filename="10101034090474_Nov2026.pdf",
                raw_text=airtel_txt,
                brand_name="SOTBY LLP",
                brand_gstin="",
            ).is_relevant_gst_invoice
        )
        self.assertFalse(
            screen_document_for_gst_relevance(
                filename="Invoice-I7V7IKMP-0001.pdf",
                sender="invoice+statements@runwayml.com",
                raw_text=personal_runway,
                brand_name="SOTBY LLP",
                brand_gstin="",
            ).is_relevant_gst_invoice
        )
        self.assertFalse(
            screen_document_for_gst_relevance(
                filename="DZ-26-27-0001_Yash_Tax_Invoice.pdf",
                raw_text=own_sales,
                brand_name="SOTBY LLP",
                brand_gstin="",
            ).is_relevant_gst_invoice
        )
        self.assertTrue(
            screen_document_for_gst_relevance(
                filename="UC-PRD-09830_Unitee_Product_Invoice.pdf",
                raw_text=f"{unitee_bill}\nBill to: SOTBY LLP",
                brand_name="SOTBY LLP",
                brand_gstin="",
            ).is_relevant_gst_invoice
        )
        self.assertTrue(
            screen_document_for_gst_relevance(
                filename="Invoice-I7V7IKMP-0024.pdf",
                sender="invoice+statements@runwayml.com",
                raw_text=b2b_runway,
                brand_name="SOTBY LLP",
                brand_gstin="",
            ).is_relevant_gst_invoice
        )


if __name__ == "__main__":
    unittest.main()
