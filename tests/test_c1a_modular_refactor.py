"""Sprint C1a regression tests: modular src/schemas/ package and src/db/ repositories."""

from __future__ import annotations

import ast
import hashlib
import importlib
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel

from checks.lint_ai_boundary import find_ai_boundary_violations
from checks.lint_decimal_money import find_decimal_money_violations
from src.api.main import _build_initial_sample_drafts
from src.db import (
    BillsRepository,
    CompanyRepository,
    DatabaseCore,
    FilingRepository,
    IntegrationsRepository,
    TDSRepository,
    WorkspaceRepository,
    WorkspaceStore,
)
from src.engine.reconcile_sales import reconcile_d2c_sales
from src.ingest.gstr2b_json import load_sample_gstr2b_json
from src.ingest.razorpay_csv import parse_razorpay_settlement_csv
from src.ingest.shiprocket_csv import parse_shiprocket_csv
from src.ingest.shopify_csv import parse_shopify_orders
from src.schema import (
    BrandProfile,
    BrandProfileUpdateRequest,
    BrowserPortalType,
    BrowserSessionState,
    CompanyCreateRequest,
    CompanyGSTINCreateRequest,
    EntityType,
    PurchaseBillDraft,
    SafeEndState,
    SKUHsnOverrideUpsertRequest,
    TDSDeducteeType,
    TDSRegisterCreateRequest,
    TDSSection,
    WorkspaceBillApproveRequest,
)

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = ROOT / "datasets" / "sample_d2c_month"
SCHEMA_DOMAINS = (
    "common",
    "gst",
    "tds",
    "bills",
    "gstr2b",
    "workspace",
    "launch",
    "shopify",
    "filing",
    "compliance",
    "banking",
    "multichannel",
    "roc",
    "gmail",
    "browser",
    "founder",
)


def _seed_workspace(store: WorkspaceStore) -> None:
    recon_dt = date(2026, 12, 14)
    shopify_csv = (SAMPLE_DIR / "shopify_orders.csv").read_text(encoding="utf-8")
    shiprocket_csv = (SAMPLE_DIR / "shiprocket_shipments.csv").read_text(encoding="utf-8")
    razorpay_csv = (SAMPLE_DIR / "razorpay_settlements.csv").read_text(encoding="utf-8")
    sales_summary = reconcile_d2c_sales(
        orders=parse_shopify_orders(shopify_csv, default_date=recon_dt),
        shipments=parse_shiprocket_csv(shiprocket_csv, default_date=recon_dt),
        settlements=parse_razorpay_settlement_csv(razorpay_csv, default_date=recon_dt),
        seller_state="MH",
        recon_date=recon_dt,
    )
    store.seed_workspace(
        brand_profile=BrandProfile(),
        bills=_build_initial_sample_drafts("27AABCL1234C1Z4"),
        sales_summary=sales_summary,
        sales_recon_date=recon_dt,
        gstr2b_json=load_sample_gstr2b_json(),
        booking_date=recon_dt,
    )


class TestC1aModularRefactor(unittest.TestCase):
    def test_schema_shim_parity_and_identity(self) -> None:
        import src.schema as schema_mod
        import src.schemas as schemas_pkg

        self.assertEqual(schema_mod.__all__, schemas_pkg.__all__)
        self.assertGreaterEqual(len(schema_mod.__all__), 240)
        for symbol in schema_mod.__all__:
            self.assertIs(
                getattr(schema_mod, symbol),
                getattr(schemas_pkg, symbol),
                msg=f"identity mismatch for {symbol}",
            )
        shim_source = (ROOT / "src" / "schema.py").read_text(encoding="utf-8")
        self.assertNotIn("class ", shim_source)
        shim_tree = ast.parse(shim_source)
        self.assertEqual(
            [node for node in shim_tree.body if isinstance(node, ast.ClassDef)],
            [],
        )

    def test_all_schema_submodules_import_and_build_json_schema(self) -> None:
        for domain in SCHEMA_DOMAINS:
            module = importlib.import_module(f"src.schemas.{domain}")
            self.assertTrue(hasattr(module, "__all__"), domain)
            for symbol in module.__all__:
                self.assertTrue(hasattr(module, symbol), f"{domain}.{symbol}")

        import src.schemas as schemas_pkg

        model_count = 0
        for symbol in schemas_pkg.__all__:
            obj = getattr(schemas_pkg, symbol)
            if isinstance(obj, type) and issubclass(obj, BaseModel) and obj is not BaseModel:
                payload = obj.model_json_schema()
                self.assertIsInstance(payload, dict, msg=symbol)
                model_count += 1
        self.assertGreaterEqual(model_count, 150)

    def test_workspace_store_facade_and_repositories_structure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "facade.db")
            self.assertIsInstance(store._db, DatabaseCore)
            self.assertIsInstance(store.workspace, WorkspaceRepository)
            self.assertIsInstance(store.bills, BillsRepository)
            self.assertIsInstance(store.companies, CompanyRepository)
            self.assertIsInstance(store.filing, FilingRepository)
            self.assertIsInstance(store.tds, TDSRepository)
            self.assertIsInstance(store.integrations, IntegrationsRepository)
            self.assertEqual(store.workspace._db, store._db)
            self.assertEqual(store.bills._workspace, store.workspace)
            self.assertEqual(store.companies._bills, store.bills)
            self.assertEqual(store.companies._workspace, store.workspace)
            self.assertEqual(store.db_path, Path(tmp) / "facade.db")
            self.assertIsNotNone(store._write_lock)
            self.assertGreaterEqual(store.schema_version, 1)

        facade_source = (ROOT / "src" / "db" / "store.py").read_text(encoding="utf-8")
        for method_name in (
            "get_workspace_state",
            "seed_workspace",
            "reset_workspace",
            "create_company",
            "add_company_gstin",
            "set_primary_company_gstin",
            "update_brand_profile",
            "save_purchase_bill",
            "save_bill_document",
            "approve_or_update_bill",
            "record_tds_entry",
            "list_tds_entries",
            "upsert_sku_hsn_override",
            "next_credit_note_number",
            "save_opening_credit_ledger",
            "append_chat_exchange",
            "record_gmail_synced_attachment",
            "save_browser_session",
            "create_backup_zip",
            "restore_from_backup_zip",
        ):
            self.assertTrue(hasattr(WorkspaceStore, method_name), method_name)
        for needle in ("SELECT ", "INSERT ", "UPDATE ", "DELETE "):
            self.assertNotIn(needle, facade_source)
        self.assertLess(len(facade_source.splitlines()), 700)
        self.assertLess(len(facade_source.splitlines()), 650)

    def test_cross_repository_sqlite_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "c1a_roundtrip.db"
            store = WorkspaceStore(db_path)

            # Workspace + company/GSTIN/brand profile chain.
            _seed_workspace(store)
            self.assertTrue(store.get_workspace_state().seeded)

            company = store.create_company(
                CompanyCreateRequest(
                    company_id="c1a-co",
                    brand_name="C1a Threads",
                    state_code="MH",
                    gstin="27AABCL1234C1Z4",
                    entity_type=EntityType.PRIVATE_LIMITED,
                    prior_fy_turnover_inr=Decimal("5000000.00"),
                )
            )
            self.assertEqual(company.company_id, "c1a-co")
            gstin2 = store.add_company_gstin(
                "c1a-co",
                CompanyGSTINCreateRequest(
                    gstin="06AABCG1234R1ZI",
                    label="Gurgaon Warehouse",
                    is_primary=False,
                ),
            )
            self.assertEqual(gstin2.state_code, "HR")
            primary = store.set_primary_company_gstin("c1a-co", gstin2.gstin_id)
            self.assertTrue(primary.is_primary)
            self.assertEqual(primary.gstin, "06AABCG1234R1ZI")
            updated_profile = store.update_brand_profile(
                BrandProfileUpdateRequest(
                    brand_name="C1a Threads Pvt Ltd",
                    brand_state="HR",
                    brand_gstin="06AABCG1234R1ZI",
                    entity_type=EntityType.PRIVATE_LIMITED,
                    prior_fy_turnover_inr=Decimal("7000000.00"),
                ),
                company_id="c1a-co",
            )
            self.assertEqual(updated_profile.brand_profile.brand_name, "C1a Threads Pvt Ltd")
            self.assertEqual(len(store.list_company_gstins("c1a-co")), 2)

            # Bills + original document + SHA dedupe + approval.
            bill_res, _ = store.save_purchase_bill(
                PurchaseBillDraft(
                    bill_id="C1A-BILL-1",
                    vendor_name="Surat Looms",
                    vendor_gstin="24ABCDE1234F1Z6",
                    invoice_no="C1A-INV-001",
                    invoice_date=date(2026, 12, 5),
                    hsn_or_sac="5208",
                    taxable_value=Decimal("10000.00"),
                    igst=Decimal("500.00"),
                    total_amount=Decimal("10500.00"),
                    confidence=Decimal("0.98"),
                ),
                booking_date=date(2026, 12, 15),
                return_period="122026",
                company_id="default",
            )
            self.assertEqual(bill_res.bill_id, "C1A-BILL-1")
            doc_bytes = b"%PDF-1.4\nC1a original bill bytes\n%%EOF\n"
            sha = store.save_bill_document(
                "C1A-BILL-1",
                filename="c1a-invoice.pdf",
                mime_type="application/pdf",
                file_bytes=doc_bytes,
                company_id="default",
            )
            self.assertEqual(sha, hashlib.sha256(doc_bytes).hexdigest())
            self.assertEqual(
                store.get_bill_document("C1A-BILL-1", company_id="default"),
                ("c1a-invoice.pdf", "application/pdf", doc_bytes),
            )
            self.assertEqual(
                store.find_existing_bill_by_sha256(sha, company_id="default"),
                "C1A-BILL-1",
            )
            approved, _, err = store.approve_or_update_bill(
                "C1A-BILL-1",
                WorkspaceBillApproveRequest(founder_approved=True),
                company_id="default",
            )
            self.assertIsNone(err)
            self.assertIsNotNone(approved)
            self.assertEqual(approved.safe_end_state, SafeEndState.AUTO_VERIFIED)

            # TDS register + vendor FY totals.
            tds_record, _ = store.record_tds_entry(
                TDSRegisterCreateRequest(
                    section=TDSSection.SEC_194C,
                    vendor_name="C1a Packaging Pvt Ltd",
                    vendor_pan="AABCP1234C",
                    deductee_type=TDSDeducteeType.COMPANY,
                    invoice_no="C1A-TDS-1",
                    invoice_date=date(2026, 12, 14),
                    invoice_taxable_inr=Decimal("50000.00"),
                )
            )
            self.assertTrue(tds_record.entry_id)
            entries = store.list_tds_entries()
            self.assertTrue(any(e.entry_id == tds_record.entry_id for e in entries))
            tds_total = store.get_tds_vendor_fy_total(
                vendor_name="C1a Packaging Pvt Ltd",
                section=TDSSection.SEC_194C,
                financial_year="2026-27",
                vendor_pan="AABCP1234C",
            )
            self.assertIsNotNone(tds_total)
            assert tds_total is not None
            self.assertEqual(tds_total.cumulative_taxable_inr, Decimal("50000.00"))

            # Filing repo: SKU override, credit note sequence, opening credit ledger.
            override = store.upsert_sku_hsn_override(
                SKUHsnOverrideUpsertRequest(
                    sku="C1A-SKU",
                    hsn_code="610910",
                    description="Cotton Tee",
                    uqc="PCS",
                )
            )
            override_map = store.get_sku_hsn_override_map()
            self.assertEqual(len(override_map), 1)
            first_override = next(iter(override_map.values()))
            self.assertEqual(first_override.override_id, override.override_id)
            cn_number = store.next_credit_note_number(cn_date=date(2026, 12, 15))
            self.assertRegex(cn_number, r"^CN-2627-\d{4}$")
            ledger = store.save_opening_credit_ledger(
                "122026",
                opening_itc_igst=Decimal("500.00"),
                opening_itc_cgst=Decimal("1000.00"),
                opening_itc_sgst=Decimal("1000.00"),
            )
            self.assertEqual(ledger.opening_itc_igst, Decimal("500.00"))
            fetched_ledger = store.get_opening_credit_ledger("122026")
            self.assertEqual(fetched_ledger.opening_itc_cgst, Decimal("1000.00"))

            # Integrations repo: chat, Gmail sync dedupe, browser session.
            user_msg, assistant_msg = store.append_chat_exchange(
                "What is my GST status?",
                "Your workspace is reconciled.",
            )
            self.assertEqual(user_msg.role, "user")
            self.assertEqual(assistant_msg.role, "assistant")
            store.record_gmail_synced_attachment(
                gmail_message_id="msg-c1a",
                gmail_attachment_id="att-c1a",
                sender="vendor@example.com",
                subject="Invoice C1A-INV-001",
                filename="c1a-invoice.pdf",
                bill_id="C1A-BILL-1",
            )
            gmail_count, gmail_last_ts = store.get_gmail_sync_stats()
            self.assertGreaterEqual(gmail_count, 1)
            self.assertTrue(gmail_last_ts)
            session_state = BrowserSessionState(
                session_id="c1a-browser-1",
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                portal_type=BrowserPortalType.GST_GSTR2B_DOWNLOAD,
                portal_title="GSTR-2B Download",
                portal_url="https://www.gst.gov.in/",
                mode="guided_preview",
                session_status="ready_to_prefill",
                plain_english_summary="Ready for founder review.",
            )
            saved_session = store.save_browser_session(session_state)
            self.assertEqual(saved_session.session_id, "c1a-browser-1")
            fetched_session = store.get_browser_session("c1a-browser-1")
            self.assertIsNotNone(fetched_session)
            assert fetched_session is not None
            self.assertEqual(fetched_session.portal_title, "GSTR-2B Download")

            # Backup -> reset -> restore with full schema_version consistency.
            schema_version_before = store.schema_version
            zip_bytes, meta = store.create_backup_zip()
            self.assertEqual(meta["schema_version"], schema_version_before)
            reset_ws = store.reset_workspace(company_id="default")
            self.assertFalse(reset_ws.seeded)
            self.assertIsNone(store.get_sku_hsn_override("C1A-SKU"))
            self.assertEqual(store.list_tds_entries(), [])

            restored_meta = store.restore_from_backup_zip(
                zip_bytes, expected_sha256=str(meta["zip_sha256"])
            )
            self.assertEqual(restored_meta["integrity_check"], "ok")
            self.assertEqual(store.schema_version, schema_version_before)
            self.assertEqual(store._db.schema_version, schema_version_before)
            self.assertEqual(store.get_workspace_state().schema_version, schema_version_before)

            self.assertIsNotNone(store.get_company("c1a-co"))
            self.assertEqual(len(store.list_company_gstins("c1a-co")), 2)
            self.assertEqual(
                store.get_brand_profile(company_id="c1a-co").brand_name,
                "C1a Threads Pvt Ltd",
            )
            restored_state = store.get_workspace_state(company_id="default")
            self.assertTrue(restored_state.seeded)
            self.assertGreaterEqual(restored_state.total_bills, 1)
            restored_doc = store.get_bill_document("C1A-BILL-1", company_id="default")
            self.assertIsNotNone(restored_doc)
            assert restored_doc is not None
            self.assertEqual(restored_doc[2], doc_bytes)
            self.assertIsNotNone(
                store.get_tds_vendor_fy_total(
                    vendor_name="C1a Packaging Pvt Ltd",
                    section=TDSSection.SEC_194C,
                    financial_year="2026-27",
                    vendor_pan="AABCP1234C",
                )
            )
            restored_override = store.get_sku_hsn_override("C1A-SKU")
            self.assertIsNotNone(restored_override)
            assert restored_override is not None
            self.assertEqual(restored_override.override_id, override.override_id)
            self.assertEqual(store.get_opening_credit_ledger("122026").opening_itc_igst, Decimal("500.00"))
            self.assertGreaterEqual(store.get_gmail_sync_stats()[0], 1)
            restored_session = store.get_browser_session("c1a-browser-1")
            self.assertIsNotNone(restored_session)
            assert restored_session is not None
            self.assertEqual(restored_session.portal_title, "GSTR-2B Download")

    def test_ast_sensors_cover_schemas_and_db_packages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_root = root / "src"
            (src_root / "schemas" / "nested").mkdir(parents=True)
            (src_root / "db" / "nested").mkdir(parents=True)
            (src_root / "schemas" / "bad_direct.py").write_text(
                "from src.ai import gateway\nrate = 0.18\n", encoding="utf-8"
            )
            (src_root / "schemas" / "nested" / "bad_deep.py").write_text(
                "import httpx\nratio = float('1.0')\n", encoding="utf-8"
            )
            (src_root / "schema.py").write_text(
                "from src.ai import founder_chat\nrate = 0.05\n", encoding="utf-8"
            )
            (src_root / "db" / "bad_direct.py").write_text(
                "from ...ai import gateway\nvalue = 10.0\n", encoding="utf-8"
            )
            (src_root / "db" / "nested" / "bad_deep.py").write_text(
                "x = float('2.5')\n", encoding="utf-8"
            )

            ai_violations = find_ai_boundary_violations(src_root)
            decimal_violations = find_decimal_money_violations(root)

            ai_joined = "\n".join(ai_violations)
            decimal_joined = "\n".join(decimal_violations)
            self.assertIn("schemas/bad_direct.py", ai_joined)
            self.assertIn("schemas/nested/bad_deep.py", ai_joined)
            self.assertIn("schema.py", ai_joined)
            self.assertIn("db/bad_direct.py", ai_joined)
            self.assertIn("schemas/bad_direct.py", decimal_joined)
            self.assertIn("schemas/nested/bad_deep.py", decimal_joined)
            self.assertIn("schema.py", decimal_joined)
            self.assertIn("db/bad_direct.py", decimal_joined)
            self.assertIn("db/nested/bad_deep.py", decimal_joined)

        self.assertEqual(find_ai_boundary_violations(ROOT / "src"), [])
        self.assertEqual(find_decimal_money_violations(ROOT), [])


if __name__ == "__main__":
    unittest.main()
