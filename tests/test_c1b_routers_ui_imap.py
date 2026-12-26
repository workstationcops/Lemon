"""Sprint C1b tests: modular FastAPI routers, UI/OpenAPI cleanup, and direct local IMAP sync."""

from __future__ import annotations

import ast
import email
import imaplib
import tempfile
import unittest
from email.policy import default as default_email_policy
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from checks.lint_ai_boundary import find_ai_boundary_violations
from src.ai.gmail_connector import ComposioGmailClient
from src.ai.imap_connector import (
    ALLOWED_IMAP_HOSTS,
    LocalIMAPClient,
    _imap_window,
    _sanitize_attachment_filename,
    _sanitize_imap_error,
    plain_mail_error,
)
from src.api.main import (
    _build_approved_sample_drafts,
    _build_initial_sample_drafts,
    _compile_period_filing_context,
    app,
    clear_workspace_store_cache,
    get_browser_runtime,
    get_gmail_client,
    get_imap_client,
    get_workspace_store,
    set_browser_runtime,
    set_gmail_client,
    set_imap_client,
    set_workspace_store,
)
from src.api.routers.bills import _sync_summary
from src.db.store import WorkspaceStore

ROOT = Path(__file__).resolve().parents[1]
ROUTER_MODULES = (
    "workspace",
    "founder",
    "sales",
    "bills",
    "gstr2b",
    "filing",
    "exports",
    "banking",
    "tds",
    "roc",
    "browser",
)


def _flatten_routes(routes: object) -> set[str]:
    paths: set[str] = set()
    for route in routes or ():
        path = getattr(route, "path", "")
        if isinstance(path, str) and path:
            paths.add(path)
        original = getattr(route, "original_router", None)
        if original is not None:
            paths |= _flatten_routes(getattr(original, "routes", ()))
        nested = getattr(route, "routes", None)
        if nested and isinstance(nested, (list, tuple)):
            paths |= _flatten_routes(nested)
    return paths


def _build_mime_message(
    *,
    sender: str,
    subject: str,
    filename: str,
    mime_type: str,
    payload: bytes,
) -> bytes:
    msg = email.message.EmailMessage(policy=default_email_policy)
    msg["From"] = sender
    msg["To"] = "founder@lemonapparel.in"
    msg["Subject"] = subject
    msg["Date"] = "Mon, 14 Dec 2026 10:00:00 +0000"
    maintype, subtype = mime_type.split("/", 1)
    msg.add_attachment(payload, maintype=maintype, subtype=subtype, filename=filename)
    return msg.as_bytes()


setUpModule = hold_december_2026


class _FakeIMAPConnection:
    def __init__(self, messages: dict[str, bytes]) -> None:
        self.messages = messages
        self.login_calls: list[tuple[str, str]] = []
        self.select_calls: list[tuple[str, bool]] = []
        self.uid_calls: list[tuple[str, tuple[object, ...]]] = []
        self.logout_calls = 0

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self.login_calls.append((user, password))
        return ("OK", [b"Logged in"])

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        self.select_calls.append((mailbox, readonly))
        return ("OK", [str(len(self.messages)).encode("ascii")])

    def uid(self, command: str, *args: object) -> tuple[str, list[object]]:
        self.uid_calls.append((command, args))
        if command == "SEARCH":
            uids = " ".join(sorted(self.messages.keys())).encode("ascii")
            return ("OK", [uids])
        if command == "FETCH":
            uid_str = str(args[0])
            raw = self.messages[uid_str]
            return (
                "OK",
                [(f'1 (BODY[] {{{len(raw)}}}'.encode("ascii"), raw), b")"],
            )
        return ("OK", [b""])

    def logout(self) -> tuple[str, list[bytes]]:
        self.logout_calls += 1
        return ("BYE", [b"Logged out"])


def _sample_invoice_bytes() -> bytes:
    return "\n".join(
        [
            "Vendor: Shree Ganesh Packaging Works",
            "Vendor GSTIN: 27AABCP3322K1ZI",
            "Buyer GSTIN: 27AABCL1234C1Z4",
            "Invoice No: SGP/2627/993",
            "Invoice Date: 2026-12-14",
            "HSN: 481910",
            "Description: D2C Corrugated Mailer Boxes",
            "Taxable Value: 10000.00",
            "CGST: 250.00",
            "SGST: 250.00",
            "Total: 10500.00",
        ]
    ).encode("utf-8")


def _imap_messages() -> dict[str, bytes]:
    return {
        "101": _build_mime_message(
            sender="billing@ganeshpack.in",
            subject="Tax Invoice SGP/2627/993",
            filename="Arvind_Textiles.txt",
            mime_type="text/plain",
            payload=_sample_invoice_bytes(),
        ),
        "102": _build_mime_message(
            sender="accounts@vendorpack.in",
            subject="Vendor Tax Invoice Supporting Packet",
            filename="Archive.zip",
            mime_type="application/zip",
            payload=b"PK\x03\x04archive-bytes",
        ),
        "103": _build_mime_message(
            sender="alerts@bank.example",
            subject="Your Monthly Credit Card Statement",
            filename="statement.pdf",
            mime_type="application/pdf",
            payload=b"%PDF-1.4\nbank statement\n",
        ),
    }


class TestC1bRoutersUiAndImap(unittest.TestCase):
    def test_main_py_is_slim_and_all_domain_routers_mounted(self) -> None:
        main_path = ROOT / "src" / "api" / "main.py"
        source = main_path.read_text(encoding="utf-8")
        self.assertLess(len(source.splitlines()), 200)
        tree = ast.parse(source)
        direct_route_decorators = 0
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr in {"get", "post", "put", "delete"}
                    and isinstance(decorator.func.value, ast.Name)
                    and decorator.func.value.id == "app"
                ):
                    direct_route_decorators += 1
        self.assertEqual(direct_route_decorators, 0)

        routers_dir = ROOT / "src" / "api" / "routers"
        for mod in ROUTER_MODULES:
            self.assertTrue((routers_dir / f"{mod}.py").exists(), mod)
        self.assertTrue((ROOT / "src" / "api" / "deps.py").exists())

        mounted_paths = _flatten_routes(app.routes)
        for required_path in (
            "/health",
            "/api/v1/status",
            "/api/v1/workspace/state",
            "/api/v1/reconcile/sales",
            "/api/v1/bills/verify",
            "/api/v1/gmail/status",
            "/api/v1/gmail/imap/status",
            "/api/v1/gmail/imap/test",
            "/api/v1/gmail/imap/sync",
            "/api/v1/gstr2b/reconcile",
            "/api/v1/filing/prepare/{return_period}",
            "/api/v1/export/ca-audit-pack/{return_period}",
            "/api/v1/banking/reconcile",
            "/api/v1/tds/calculate",
            "/api/v1/roc/evaluate",
            "/api/v1/browser/playbooks",
            "/api/v1/founder/assist",
        ):
            self.assertIn(required_path, mounted_paths)

        for symbol in (
            "app",
            "get_workspace_store",
            "set_workspace_store",
            "set_gmail_client",
            "set_imap_client",
            "set_browser_runtime",
            "_build_initial_sample_drafts",
            "_compile_period_filing_context",
            "clear_workspace_store_cache",
            "get_gmail_client",
            "get_imap_client",
            "get_browser_runtime",
            "_build_approved_sample_drafts",
        ):
            import src.api.main as main_module

            self.assertTrue(hasattr(main_module, symbol), symbol)
        self.assertTrue(callable(_build_initial_sample_drafts))
        self.assertTrue(callable(_build_approved_sample_drafts))
        self.assertTrue(callable(_compile_period_filing_context))
        self.assertIsNotNone(get_workspace_store)
        self.assertIsNotNone(set_workspace_store)
        self.assertIsNotNone(set_gmail_client)
        self.assertIsNotNone(set_imap_client)
        self.assertIsNotNone(set_browser_runtime)
        self.assertIsNotNone(get_workspace_store)
        self.assertIsNotNone(get_gmail_client)
        self.assertIsNotNone(get_imap_client)
        self.assertIsNotNone(get_browser_runtime)
        self.assertIsNotNone(clear_workspace_store_cache)

    def test_global_exception_handler_returns_safe_500_without_leaking_secrets(self) -> None:
        canary = "LEMON_SECRET_CANARY_987654"
        safe_client = TestClient(app, raise_server_exceptions=False)
        with patch(
            "src.api.routers.workspace.get_workspace_store",
            side_effect=RuntimeError(f"DB failure {canary}"),
        ):
            resp = safe_client.get("/api/v1/workspace/state")
        self.assertEqual(resp.status_code, 500)
        body = resp.json()
        self.assertEqual(body["status"], "internal_error")
        self.assertEqual(body["code"], "INTERNAL_SERVER_ERROR")
        self.assertEqual(body["safe_end_state"], "hard_integrity_block")
        self.assertTrue(body["error_id"])
        self.assertNotIn(canary, resp.text)
        self.assertNotIn("Traceback", resp.text)
        self.assertNotIn("DB failure", resp.text)

        validation = TestClient(app).post("/api/v1/audit/gst2-check", json={})
        self.assertEqual(validation.status_code, 422)
        self.assertIn("detail", validation.json())

    def test_internal_saas_calculators_removed_from_customer_ui_and_openapi(self) -> None:
        client = TestClient(app)
        openapi = client.get("/openapi.json")
        self.assertEqual(openapi.status_code, 200)
        paths = openapi.json()["paths"]
        self.assertNotIn("/api/v1/pod/evaluate", paths)
        self.assertNotIn("/api/v1/pod/policy-121-check", paths)

        legacy = client.post(
            "/api/v1/pod/policy-121-check",
            json={"surface": "shopify_embedded_app", "plan_tier": "tier_1_saas"},
        )
        self.assertEqual(legacy.status_code, 200)

        forbidden = ("GST team pod", "GSTP Pod", "Policy 1.2.1", "policy_1_2_1", "/api/v1/pod/")
        frontend_src = ROOT / "frontend" / "src"
        for path in sorted(frontend_src.rglob("*")):
            if path.suffix.lower() not in {".ts", ".tsx"} or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            for token in forbidden:
                self.assertNotIn(
                    token,
                    text,
                    msg=f"Forbidden internal UI token '{token}' found in {path}",
                )

    def test_local_imap_ssrf_port_crlf_and_secret_scrubbing(self) -> None:
        for bad_host in ("127.0.0.1", "localhost", "169.254.169.254", "evil.example.com"):
            with self.assertRaises(ValueError, msg=bad_host):
                LocalIMAPClient(
                    email_address="founder@example.com",
                    app_password="pw",
                    host=bad_host,
                    port=993,
                )
        with self.assertRaises(ValueError):
            LocalIMAPClient(
                email_address="founder@example.com",
                app_password="pw",
                host="imap.gmail.com",
                port=143,
            )
        with self.assertRaises(ValueError):
            LocalIMAPClient(
                email_address="founder@example.com",
                app_password="pw",
                host="imap.gmail.com",
                port=993,
                folder="INBOX\r\nSELECT evil",
            )
        with self.assertRaises(ValueError):
            LocalIMAPClient(
                email_address="founder@example.com\r\nBODY[]",
                app_password="pw",
                host="imap.gmail.com",
                port=993,
            )
        self.assertIn("imap.gmail.com", ALLOWED_IMAP_HOSTS)

        class _AuthFailConnection(_FakeIMAPConnection):
            def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
                self.login_calls.append((user, password))
                raise imaplib.IMAP4.error(f"AUTHENTICATIONFAILED pass={password}")

        created: list[_FakeIMAPConnection] = []

        def _factory(host: str, port: int, ctx: object, timeout: float) -> _FakeIMAPConnection:
            conn = _AuthFailConnection({})
            created.append(conn)
            return conn

        client = LocalIMAPClient(
            email_address="founder@example.com",
            app_password="my secret app pw",
            host="imap.gmail.com",
            port=993,
            imap_factory=_factory,
        )
        res = client.test_connection()
        self.assertEqual(res.safe_end_state.value, "needs_review")
        self.assertFalse(res.connected)
        self.assertNotIn("my secret app pw", res.plain_english_message)
        self.assertNotIn("mysecretapppw", res.plain_english_message)
        self.assertIn("did not accept the email address", res.plain_english_message)
        self.assertEqual(created[0].logout_calls, 1)

        for error, expected in (
            (imaplib.IMAP4.error("SELECT failed near mysecretapppw"), "error: SELECT failed near [redacted]"),
            (imaplib.IMAP4.abort("command: LOGIN => socket error: EOF"), "could not reach the mail server"),
            (TimeoutError("timed out"), "could not reach the mail server"),
        ):
            with self.subTest(error=str(error)):
                self.assertIn(expected, plain_mail_error(error, secret="my secret app pw"))

        self.assertEqual(
            _imap_window(1, None, today=__import__("datetime").date(2026, 11, 18))[0],
            "17-Nov-2026",
        )
        self.assertEqual(
            _sanitize_attachment_filename("../../etc/passwd\x00.txt"), "passwd.txt"
        )
        self.assertNotIn(
            "supersecretpw",
            _sanitize_imap_error(
                RuntimeError("login failed supersecretpw"), secret="supersecretpw"
            ),
        )

        with tempfile.TemporaryDirectory() as tmp:
            src_root = Path(tmp) / "src"
            (src_root / "engine").mkdir(parents=True)
            (src_root / "api").mkdir(parents=True)
            (src_root / "ai").mkdir(parents=True)
            (src_root / "engine" / "bad_engine.py").write_text(
                "import imaplib\n", encoding="utf-8"
            )
            (src_root / "api" / "bad_api.py").write_text(
                "import imaplib\n", encoding="utf-8"
            )
            (src_root / "ai" / "good_ai.py").write_text(
                "import imaplib\n", encoding="utf-8"
            )
            violations = find_ai_boundary_violations(src_root)
            self.assertEqual(len(violations), 2)
            joined = "\n".join(violations)
            self.assertIn("bad_engine.py", joined)
            self.assertIn("bad_api.py", joined)
            self.assertNotIn("good_ai.py", joined)

    def test_local_imap_readonly_fetch_sync_dedup_and_sqlite_balance(self) -> None:
        raw_password = "abcd efgh ijkl mnop"
        normalized_password = "abcdefghijklmnop"
        messages = _imap_messages()
        created_conns: list[_FakeIMAPConnection] = []

        def _factory(host: str, port: int, ctx: object, timeout: float) -> _FakeIMAPConnection:
            conn = _FakeIMAPConnection(messages)
            created_conns.append(conn)
            return conn

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "c1b_imap_sync.db"
            store = WorkspaceStore(db_path)
            set_workspace_store(store)
            set_gmail_client(ComposioGmailClient(api_key="", auth_config_id=""))
            set_imap_client(
                LocalIMAPClient(
                    email_address="founder@lemonapparel.in",
                    app_password=raw_password,
                    host="imap.gmail.com",
                    port=993,
                    imap_factory=_factory,
                )
            )
            try:
                api = TestClient(app)

                r_imap_status = api.get("/api/v1/gmail/imap/status")
                self.assertEqual(r_imap_status.status_code, 200)
                imap_status = r_imap_status.json()
                self.assertTrue(imap_status["configured"])
                self.assertEqual(imap_status["host"], "imap.gmail.com")
                self.assertEqual(imap_status["port"], 993)
                self.assertEqual(imap_status["folder"], "INBOX")
                self.assertEqual(imap_status["email_address"], "founder@lemonapparel.in")
                self.assertNotIn(normalized_password, r_imap_status.text)
                self.assertNotIn(raw_password, r_imap_status.text)

                r_test = api.post("/api/v1/gmail/imap/test", json={})
                self.assertEqual(r_test.status_code, 200)
                test_body = r_test.json()
                self.assertEqual(test_body["safe_end_state"], "auto_verified")
                self.assertTrue(test_body["connected"])
                self.assertEqual(test_body["message_count"], 3)
                self.assertNotIn(normalized_password, r_test.text)

                r_status = api.get("/api/v1/gmail/status")
                self.assertEqual(r_status.status_code, 200)
                combined = r_status.json()
                self.assertEqual(combined["provider"], "imap")
                self.assertEqual(combined["mode"], "live_imap")
                self.assertTrue(combined["configured"])
                self.assertTrue(combined["connected"])
                self.assertTrue(combined["imap_configured"])
                self.assertEqual(combined["imap_host"], "imap.gmail.com")
                self.assertEqual(combined["imap_email"], "founder@lemonapparel.in")
                self.assertIn("imap", combined["available_providers"])
                self.assertEqual(combined["connected_accounts_count"], 1)

                r1 = api.post(
                    "/api/v1/gmail/imap/sync",
                    json={"days_back": 30, "max_emails": 15, "save_to_workspace": True},
                )
                self.assertEqual(r1.status_code, 200)
                body1 = r1.json()
                self.assertEqual(body1["mode"], "live_imap")
                self.assertEqual(body1["safe_end_state"], "auto_verified")
                self.assertEqual(body1["imported_count"], 1)
                self.assertEqual(body1["unsupported_skipped_count"], 1)
                self.assertEqual(body1["auto_verified_count"], 1)
                self.assertIn("IMAP SINCE", body1["query_used"])
                self.assertEqual(
                    body1["plain_english_summary"],
                    "Lemon looked at 2 emails of the last 30 days and added 1 bill: 1 booked. "
                    "1 file could not be read. Lemon reads PDF, photo and text files up to 10 MB.",
                )

                ws = api.get("/api/v1/workspace/state").json()
                self.assertEqual(ws["total_bills"], 1)
                self.assertTrue(ws["books_balanced"])
                self.assertEqual(ws["verified_goods_itc"], "500.00")

                r2 = api.post(
                    "/api/v1/gmail/imap/sync",
                    json={"days_back": 30, "max_emails": 15, "save_to_workspace": True},
                )
                body2 = r2.json()
                res2 = body2.get("result", body2)
                self.assertEqual(res2["mode"], "live_imap")
                self.assertEqual(res2["imported_count"], 0)
                self.assertEqual(res2["duplicate_skipped_count"], 1)
                self.assertEqual(ws["total_bills"], 1)

                december = api.post(
                    "/api/v1/gmail/imap/sync",
                    json={"return_period": "122026", "save_to_workspace": False},
                ).json()
                december = december.get("result", december)
                self.assertEqual(december["date_to"], "2026-12-31")
                searched = [
                    args for command, args in created_conns[-1].uid_calls if command == "SEARCH"
                ][0]
                self.assertEqual(
                    searched[:5], (None, "SINCE", "30-Nov-2026", "BEFORE", "11-Jan-2027")
                )
                self.assertIn(('NOT', 'SUBJECT', '"bank statement"'), [
                    searched[i : i + 3] for i in range(len(searched))
                ])

                r_generic = api.post(
                    "/api/v1/gmail/sync",
                    json={
                        "provider": "imap",
                        "days_back": 30,
                        "max_emails": 15,
                        "save_to_workspace": True,
                    },
                )
                generic_body = r_generic.json()
                generic_res = generic_body.get("result", generic_body)
                self.assertEqual(generic_res["mode"], "live_imap")
                self.assertEqual(generic_res["imported_count"], 0)
                self.assertEqual(generic_res["duplicate_skipped_count"], 1)

                r_assist = api.post(
                    "/api/v1/founder/assist",
                    json={"question": "Fetch invoices from my email"},
                )
                self.assertEqual(r_assist.status_code, 200)
                assist = r_assist.json()
                self.assertEqual(assist["mode"], "deterministic_gmail_sync")
                self.assertEqual(assist["card_type"], "gmail_sync_result")
                self.assertIn("Direct read-only TLS IMAP sync", assist["ca_details"])
                self.assertIn("IMAP SINCE", assist["card_data"]["query_used"])

                self.assertTrue(created_conns)
                self.assertTrue(
                    all(call[1] is True for conn in created_conns for call in conn.select_calls)
                )
                fetch_calls = [
                    (command, args)
                    for conn in created_conns
                    for command, args in conn.uid_calls
                    if command == "FETCH"
                ]
                self.assertTrue(fetch_calls)
                for _, args in fetch_calls:
                    self.assertIn("(BODY.PEEK[])", args)
                    self.assertNotIn("RFC822", " ".join(str(a) for a in args))
                    self.assertNotIn("BODY[]", " ".join(str(a) for a in args))
                self.assertTrue(all(conn.logout_calls >= 1 for conn in created_conns))
                self.assertTrue(
                    all(conn.login_calls for conn in created_conns)
                )

                ws_final = api.get("/api/v1/workspace/state").json()
                audit_blob = "\n".join(ev["detail"] for ev in ws_final["audit_events"])
                self.assertNotIn(normalized_password, audit_blob)
                self.assertNotIn(raw_password, audit_blob)
                self.assertNotIn(normalized_password, db_path.read_bytes().decode("latin-1"))
                self.assertNotIn(raw_password, db_path.read_bytes().decode("latin-1"))
                self.assertTrue(ws_final["books_balanced"])
            finally:
                set_imap_client(None)
                set_gmail_client(None)
                set_workspace_store(None)

    def test_imap_sync_rejects_host_and_port_overrides_without_credentials(self) -> None:
        opened_conns: list[_FakeIMAPConnection] = []

        def _factory(host: str, port: int, ctx: object, timeout: float) -> _FakeIMAPConnection:
            conn = _FakeIMAPConnection({})
            opened_conns.append(conn)
            return conn

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "c1b_override_block.db")
            set_workspace_store(store)
            set_gmail_client(ComposioGmailClient(api_key="", auth_config_id=""))
            set_imap_client(
                LocalIMAPClient(
                    email_address="founder@lemonapparel.in",
                    app_password="abcd efgh ijkl mnop",
                    host="imap.gmail.com",
                    port=993,
                    imap_factory=_factory,
                )
            )
            try:
                api = TestClient(app)
                for bad_payload in (
                    {"days_back": 30, "host": "127.0.0.1"},
                    {"days_back": 30, "port": 143},
                    {"days_back": 30, "folder": "INBOX\r\nEVIL"},
                ):
                    resp = api.post("/api/v1/gmail/imap/sync", json=bad_payload)
                    self.assertEqual(resp.status_code, 422, bad_payload)
                    body = resp.json()
                    self.assertEqual(body["safe_end_state"], "hard_integrity_block", bad_payload)
                    self.assertNotIn("abcd efgh ijkl mnop", resp.text)
                    self.assertNotIn("abcdefghijklmnop", resp.text)
                self.assertEqual(opened_conns, [])
            finally:
                set_imap_client(None)
                set_gmail_client(None)
                set_workspace_store(None)

    def test_imap_sync_preserves_configured_non_gmail_host_when_omitted(self) -> None:
        connect_hosts: list[tuple[str, int]] = []

        def _factory(host: str, port: int, ctx: object, timeout: float) -> _FakeIMAPConnection:
            connect_hosts.append((host, port))
            return _FakeIMAPConnection({})

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "c1b_zoho_default.db")
            set_workspace_store(store)
            set_gmail_client(ComposioGmailClient(api_key="", auth_config_id=""))
            set_imap_client(
                LocalIMAPClient(
                    email_address="accounts@yourbrand.in",
                    app_password="zohosecretpass12",
                    host="imap.zoho.in",
                    port=993,
                    imap_factory=_factory,
                )
            )
            try:
                api = TestClient(app)
                resp = api.post("/api/v1/gmail/imap/sync", json={"days_back": 30})
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                self.assertEqual(body["mode"], "live_imap")
                self.assertTrue(connect_hosts)
                self.assertTrue(all(host == "imap.zoho.in" for host, _ in connect_hosts))
                self.assertNotIn(("imap.gmail.com", 993), connect_hosts)
            finally:
                set_imap_client(None)
                set_gmail_client(None)
                set_workspace_store(None)

    def test_the_summary_of_an_inbox_search_counts_in_plain_words(self) -> None:
        nothing = dict.fromkeys(
            ("added", "booked", "waiting", "with_error", "already_saved", "left_out", "unreadable"), 0
        )
        for counts, expected in (
            (
                {"emails": 1},
                "Lemon looked at 1 email of the last 90 days and found no bill. Try a longer time, "
                "or search for a supplier's name.",
            ),
            (
                {"emails": 9, "added": 6, "booked": 3, "waiting": 2, "with_error": 1},
                "Lemon looked at 9 emails of the last 90 days and added 6 bills: 3 booked, "
                "2 waiting for your OK in To-Do, 1 with an error in To-Do.",
            ),
            (
                {"emails": 4, "already_saved": 1, "left_out": 1},
                "Lemon looked at 4 emails of the last 90 days. No new bill was found. 1 file was "
                "already saved. 1 file was left out, because Lemon found no GST bill for your "
                "company in it.",
            ),
            (
                {"emails": 4, "already_saved": 2, "left_out": 3},
                "Lemon looked at 4 emails of the last 90 days. No new bill was found. 2 files were "
                "already saved. 3 files were left out, because Lemon found no GST bill for your "
                "company in them.",
            ),
        ):
            with self.subTest(counts=counts):
                self.assertEqual(_sync_summary(days_back=90, **{**nothing, **counts}), expected)

    def test_imap_sync_auth_failure_scrubs_password_and_reports_sync_error(self) -> None:
        secret = "my-secret-app-pw"

        class _AuthFailIMAPConnection(_FakeIMAPConnection):
            def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
                self.login_calls.append((user, password))
                raise imaplib.IMAP4.error(f"AUTHENTICATIONFAILED pass={password}")

        created: list[_AuthFailIMAPConnection] = []

        def _factory(host: str, port: int, ctx: object, timeout: float) -> _AuthFailIMAPConnection:
            conn = _AuthFailIMAPConnection({})
            created.append(conn)
            return conn

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "c1b_auth_fail.db")
            set_workspace_store(store)
            set_gmail_client(ComposioGmailClient(api_key="", auth_config_id=""))
            set_imap_client(
                LocalIMAPClient(
                    email_address="founder@lemonapparel.in",
                    app_password=secret,
                    host="imap.gmail.com",
                    port=993,
                    imap_factory=_factory,
                )
            )
            try:
                api = TestClient(app)
                resp = api.post("/api/v1/gmail/imap/sync", json={"days_back": 30})
                self.assertEqual(resp.status_code, 422)
                body = resp.json()
                self.assertEqual(body["safe_end_state"], "needs_review")
                result = body.get("result", body)
                self.assertEqual(result["mode"], "sync_error")
                summary = result["plain_english_summary"]
                self.assertIn("did not accept the email address or the app password", summary)
                self.assertNotIn(secret, summary)
                self.assertNotIn(secret, resp.text)
                self.assertTrue(created)
                self.assertEqual(created[0].logout_calls, 1)
            finally:
                set_imap_client(None)
                set_gmail_client(None)
                set_workspace_store(None)


if __name__ == "__main__":
    unittest.main()
