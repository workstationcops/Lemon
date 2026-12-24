"""Ship-readiness acceptance scenarios for package "safety".

Covers the six end-to-end safety checks:
1. Sample exploration leaves every row of the real company untouched.
2. Confirmed reset saves a restorable backup; unconfirmed reset changes nothing.
3. Real details typed while the sample is open go to a separate empty real company.
4. A new company gets only the GSTIN the founder typed.
5. Password-protected backups hide books, open only with the right password and reject tampering.
6. A version 6 database upgrades to version 7 with the same bills and totals.
7. Erase everything opens a new company with no old data, and the safety copy brings it back.
"""

from __future__ import annotations

import io
import sqlite3
import tempfile
import zipfile
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from checks.sandbox import sandbox
from src.api.main import app, set_workspace_store
from src.db.auto_backups import list_auto_backups
from src.db.backup_crypto import (
    BackupPasswordError,
    open_protected_backup,
)
from src.db.migrations import (
    LATEST_SCHEMA_VERSION,
    MIGRATIONS,
    get_schema_version,
)
from src.db.store import WorkspaceStore
from src.engine.reconcile_sales import reconcile_d2c_sales
from src.ingest.razorpay_csv import parse_razorpay_settlement_csv
from src.ingest.shiprocket_csv import parse_shiprocket_csv
from src.ingest.shopify_csv import parse_shopify_orders
from src.schema import (
    CompanyGSTINCreateRequest,
    PurchaseBillDraft,
)

ROOT = Path(__file__).resolve().parents[2]
SAMPLE_DIR = ROOT / "datasets" / "sample_d2c_month"
REAL_NAME = "Kaveri Threads Pvt. Ltd."
REAL_GSTIN = "29AAGCB1234D1Z3"
OTHER_GSTIN = "27AABCP3322K1ZI"
DEMO_GSTIN = "27AABCL1234C1Z4"
BACKUP_PHRASE = "correct horse battery"

_COMPANY_QUERIES: dict[str, str] = {
    "audit_events": "SELECT * FROM audit_events WHERE company_id = ? ORDER BY rowid",
    "bill_documents": "SELECT * FROM bill_documents WHERE company_id = ? ORDER BY rowid",
    "browser_sessions": "SELECT * FROM browser_sessions WHERE company_id = ? ORDER BY rowid",
    "chat_messages": "SELECT * FROM chat_messages WHERE company_id = ? ORDER BY rowid",
    "companies": "SELECT * FROM companies WHERE company_id = ? ORDER BY rowid",
    "company_gstins": "SELECT * FROM company_gstins WHERE company_id = ? ORDER BY rowid",
    "credit_note_sequences": (
        "SELECT * FROM credit_note_sequences WHERE company_id = ? ORDER BY rowid"
    ),
    "electronic_credit_ledger_opening": (
        "SELECT * FROM electronic_credit_ledger_opening WHERE company_id = ? ORDER BY rowid"
    ),
    "gmail_synced_attachments": (
        "SELECT * FROM gmail_synced_attachments WHERE company_id = ? ORDER BY rowid"
    ),
    "gstr2b_recon_runs": "SELECT * FROM gstr2b_recon_runs WHERE company_id = ? ORDER BY rowid",
    "purchase_bills": "SELECT * FROM purchase_bills WHERE company_id = ? ORDER BY rowid",
    "sales_recon_runs": "SELECT * FROM sales_recon_runs WHERE company_id = ? ORDER BY rowid",
    "sku_hsn_overrides": "SELECT * FROM sku_hsn_overrides WHERE company_id = ? ORDER BY rowid",
    "tds_register_entries": (
        "SELECT * FROM tds_register_entries WHERE company_id = ? ORDER BY rowid"
    ),
    "tds_vendor_fy_totals": (
        "SELECT * FROM tds_vendor_fy_totals WHERE company_id = ? ORDER BY rowid"
    ),
}


@contextmanager
def _isolated_store(name: str):
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / f"{name}.db"
        store = WorkspaceStore(db_path)
        set_workspace_store(store)
        try:
            yield store, TestClient(app)
        finally:
            set_workspace_store(None)


def _company_rows(db_path: Path, company_id: str) -> dict[str, list[tuple[Any, ...]]]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = {
            table: conn.execute(query, (company_id,)).fetchall()
            for table, query in _COMPANY_QUERIES.items()
        }
        meta_key = "sample_mode" if company_id == "default" else f"sample_mode:{company_id}"
        rows["workspace_meta"] = conn.execute(
            "SELECT * FROM workspace_meta WHERE meta_key = ?", (meta_key,)
        ).fetchall()
        rows["brand_profile"] = conn.execute(
            "SELECT * FROM brand_profile WHERE brand_id = ? ORDER BY rowid",
            (company_id,),
        ).fetchall()
        return rows
    finally:
        conn.close()


def _scalar(db_path: Path, query: str, params: tuple[Any, ...] = ()) -> Any:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(query, params).fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


def _real_bill(number: int) -> PurchaseBillDraft:
    return PurchaseBillDraft(
        bill_id=f"REAL-{number}",
        vendor_name="Surat Looms",
        vendor_gstin="24AABCK5678D1ZL",
        invoice_no=f"SL-REAL-{number}",
        invoice_date=date(2026, 12, 10),
        hsn_or_sac="610910",
        taxable_value=Decimal("10000.00"),
        igst=Decimal("500.00"),
        total_amount=Decimal("10500.00"),
        confidence=Decimal("0.98"),
    )


def _save_sales(store: WorkspaceStore) -> None:
    day = date(2026, 12, 14)
    summary = reconcile_d2c_sales(
        orders=parse_shopify_orders(
            (SAMPLE_DIR / "shopify_orders.csv").read_text(encoding="utf-8"),
            default_date=day,
        ),
        shipments=parse_shiprocket_csv(
            (SAMPLE_DIR / "shiprocket_shipments.csv").read_text(encoding="utf-8"),
            default_date=day,
        ),
        settlements=parse_razorpay_settlement_csv(
            (SAMPLE_DIR / "razorpay_settlements.csv").read_text(encoding="utf-8"),
            default_date=day,
        ),
        seller_state="KA",
        recon_date=day,
    )
    store.save_sales_recon(summary, seller_state="KA", recon_date=day)


def _make_real_business(client: TestClient, store: WorkspaceStore) -> str:
    response = client.post(
        "/api/v1/workspace/profile",
        json={
            "brand_name": REAL_NAME,
            "brand_gstin": REAL_GSTIN,
            "brand_state": "KA",
            "entity_type": "private_limited",
            "prior_fy_turnover_inr": "4000000.00",
        },
    )
    if response.status_code != 200:
        raise RuntimeError(f"profile setup failed: {response.status_code} {response.text}")
    for number in (1, 2, 3):
        store.save_purchase_bill(_real_bill(number), booking_date=date(2026, 12, 15))
    store.save_bill_document(
        "REAL-1", filename="sl1.pdf", mime_type="application/pdf", file_bytes=b"%PDF-real"
    )
    _save_sales(store)
    store.append_chat_exchange("How much GST?", "Here is your saved total.")
    return store.get_active_company_id()


def _outcome(
    scenario_id: str,
    title: str,
    passed: bool,
    detail: str,
    metrics: dict[str, Any],
    safe_end_state: str = "auto_verified",
) -> Any:
    from checks.scenario_types import ScenarioOutcome

    return ScenarioOutcome(
        feature_id="F13",
        scenario_id=scenario_id,
        title=title,
        passed=passed,
        safe_end_state=safe_end_state if passed else "hard_integrity_block",
        books_balanced=passed,
        metrics=metrics,
        alerts=(),
        detail=detail,
    )


def _scenario_safety_1_sample_leaves_real_books_untouched() -> Any:
    try:
        with _isolated_store("safety_sample") as (store, client):
            real_id = _make_real_business(client, store)
            before = _company_rows(store.db_path, real_id)
            r_seed = client.post("/api/v1/workspace/seed-sample")
            sample_body = r_seed.json()
            sample_id = sample_body.get("active_company_id", "")
            seeded_ok = (
                r_seed.status_code == 200
                and sample_id != real_id
                and sample_body.get("is_sample_company") is True
                and sample_body.get("total_bills") == 6
                and _company_rows(store.db_path, real_id) == before
            )
            r_again = client.post("/api/v1/workspace/seed-sample")
            again_body = r_again.json()
            again_ok = (
                r_again.status_code == 200
                and again_body.get("active_company_id") == sample_id
                and again_body.get("total_bills") == 6
                and _company_rows(store.db_path, real_id) == before
            )
            r_back = client.post("/api/v1/workspace/leave-sample")
            back_body = r_back.json()
            back_ok = (
                r_back.status_code == 200
                and back_body.get("active_company_id") == real_id
                and back_body.get("is_sample_company") is False
                and back_body.get("total_bills") == 3
                and back_body.get("brand_profile", {}).get("brand_name") == REAL_NAME
                and _company_rows(store.db_path, real_id) == before
                and _scalar(
                    store.db_path,
                    "SELECT COUNT(*) FROM purchase_bills WHERE company_id = ?",
                    (sample_id,),
                )
                == 6
            )
            passed = seeded_ok and again_ok and back_ok
            metrics = {
                "real_id": real_id,
                "sample_id": sample_id,
                "real_rows_identical": str(_company_rows(store.db_path, real_id) == before),
            }
    except Exception as exc:  # pragma: no cover - surfaced in scenario detail
        passed = False
        metrics = {"error": f"{type(exc).__name__}: {exc}"}
    return _outcome(
        "SAFETY-1",
        "Sample exploration leaves every row of the real company byte-for-byte untouched",
        passed,
        "Real company with 3 bills, sales and audit history stayed identical across sample seed, reload and leave."
        if passed
        else "Sample exploration changed or lost real company rows.",
        metrics,
    )


def _scenario_safety_2_confirmed_reset_backup_and_restore() -> Any:
    try:
        with _isolated_store("safety_reset") as (store, client):
            real_id = _make_real_business(client, store)
            before = _company_rows(store.db_path, real_id)
            r_no = client.post("/api/v1/workspace/reset")
            r_empty = client.post("/api/v1/workspace/reset", json={})
            unconfirmed_ok = (
                r_no.status_code == 422
                and r_empty.status_code == 422
                and "Nothing was changed" in r_no.json().get("error", "")
                and _company_rows(store.db_path, real_id) == before
                and list_auto_backups(store.db_path) == []
            )
            r_reset = client.post("/api/v1/workspace/reset", json={"confirm": True})
            reset_body = r_reset.json()
            backups = list_auto_backups(store.db_path)
            backup_ok = (
                r_reset.status_code == 200
                and reset_body.get("total_bills") == 0
                and len(backups) >= 1
                and backups[0].reason == "before_reset"
                and _scalar(
                    backups[0].path,
                    "SELECT COUNT(*) FROM purchase_bills WHERE company_id = ?",
                    (real_id,),
                )
                == 3
            )
            r_restore = client.post(
                f"/api/v1/workspace/backups/{backups[0].name}/restore",
                json={"confirm": True},
            )
            restore_body = r_restore.json()
            restore_ok = (
                r_restore.status_code == 200
                and restore_body.get("workspace", {}).get("total_bills") == 3
                and _company_rows(store.db_path, real_id)["purchase_bills"]
                == before["purchase_bills"]
                and "pre_restore" in {b.reason for b in list_auto_backups(store.db_path)}
            )
            passed = unconfirmed_ok and backup_ok and restore_ok
            metrics = {
                "backup_count": len(backups),
                "restored_total_bills": restore_body.get("workspace", {}).get("total_bills"),
            }
    except Exception as exc:  # pragma: no cover
        passed = False
        metrics = {"error": f"{type(exc).__name__}: {exc}"}
    return _outcome(
        "SAFETY-2",
        "Confirmed reset saves a backup containing all 3 bills and restores them; no confirmation changes nothing",
        passed,
        "Reset required explicit confirmation, saved before_reset backup with 3 bills, and restored all books."
        if passed
        else "Reset confirmation, backup or restore check failed.",
        metrics,
    )


def _scenario_safety_3_real_gstin_while_sample_open() -> Any:
    try:
        with _isolated_store("safety_mix") as (store, client):
            r_seed = client.post("/api/v1/workspace/seed-sample")
            sample_id = r_seed.json().get("active_company_id", "")
            sample_before = _company_rows(store.db_path, sample_id)
            r_profile = client.post(
                "/api/v1/workspace/profile",
                json={
                    "brand_name": REAL_NAME,
                    "brand_gstin": REAL_GSTIN,
                    "brand_state": "KA",
                    "entity_type": "private_limited",
                    "prior_fy_turnover_inr": "4000000.00",
                },
            )
            body = r_profile.json()
            own_id = body.get("active_company_id", "")
            own_gstins = [
                g.gstin for g in store.list_company_gstins(own_id)
            ] if own_id else []
            sample_gstins = [g.gstin for g in store.list_company_gstins(sample_id)]
            passed = (
                r_profile.status_code == 200
                and own_id not in {"", sample_id}
                and body.get("is_sample_company") is False
                and body.get("total_bills") == 0
                and body.get("sample_entries_count") == 0
                and body.get("brand_profile", {}).get("brand_gstin") == REAL_GSTIN
                and own_gstins == [REAL_GSTIN]
                and sample_gstins == [DEMO_GSTIN]
                and "sample" in body.get("notice", "").lower()
                and _company_rows(store.db_path, sample_id) == sample_before
            )
            metrics = {
                "sample_id": sample_id,
                "own_id": own_id,
                "sample_still_demo_gstin": str(sample_gstins == [DEMO_GSTIN]),
                "own_gstins": ",".join(own_gstins),
            }
    except Exception as exc:  # pragma: no cover
        passed = False
        metrics = {"error": f"{type(exc).__name__}: {exc}"}
    return _outcome(
        "SAFETY-3",
        "Saving a real GSTIN while the sample is active opens a separate empty company",
        passed,
        "Real GSTIN went to a brand-new empty company with exactly one GSTIN while the sample stayed unchanged."
        if passed
        else "Real details mixed with sample data or modified the sample company.",
        metrics,
    )


def _scenario_safety_4_new_company_has_exact_typed_gstin() -> Any:
    try:
        with _isolated_store("safety_company") as (store, client):
            r_create = client.post(
                "/api/v1/workspace/companies",
                json={
                    "company_id": "second",
                    "brand_name": "Second Co",
                    "state_code": "KA",
                    "gstin": REAL_GSTIN,
                },
            )
            second_gstins = [g.gstin for g in store.list_company_gstins("second")]
            default_gstins = [g.gstin for g in store.list_company_gstins("default")]
            r_third = client.post(
                "/api/v1/workspace/companies",
                json={
                    "company_id": "third",
                    "brand_name": "Third Co",
                    "state_code": "MH",
                },
            )
            third_before = [g.gstin for g in store.list_company_gstins("third")]
            store.add_company_gstin(
                "third", CompanyGSTINCreateRequest(gstin=OTHER_GSTIN, state_code="MH")
            )
            third_after = [g.gstin for g in store.list_company_gstins("third")]
            passed = (
                r_create.status_code == 200
                and r_third.status_code == 200
                and second_gstins == [REAL_GSTIN]
                and default_gstins == []
                and third_before == []
                and third_after == [OTHER_GSTIN]
            )
            metrics = {
                "second_gstins": ",".join(second_gstins),
                "default_gstins_count": len(default_gstins),
                "third_gstins": ",".join(third_after),
            }
    except Exception as exc:  # pragma: no cover
        passed = False
        metrics = {"error": f"{type(exc).__name__}: {exc}"}
    return _outcome(
        "SAFETY-4",
        "A new company gets exactly the GSTIN typed and never the demo GSTIN",
        passed,
        "Second company had only the typed GSTIN; a company without a GSTIN stayed empty until one was added."
        if passed
        else "A new company received extra or missing GSTIN rows.",
        metrics,
    )


def _scenario_safety_5_encrypted_backup() -> Any:
    try:
        with _isolated_store("safety_crypto") as (store, client):
            real_id = _make_real_business(client, store)
            r_dl = client.post("/api/v1/workspace/backup", json={"password": BACKUP_PHRASE})
            data = r_dl.content
            magic_ok = (
                r_dl.status_code == 200
                and data.startswith(b"LEMONBKP")
                and REAL_NAME.encode("utf-8") not in data
                and not zipfile.is_zipfile(io.BytesIO(data))
            )
            right_ok = False
            if magic_ok:
                opened = open_protected_backup(data, BACKUP_PHRASE)
                right_ok = zipfile.is_zipfile(io.BytesIO(opened))
            wrong_refused = False
            try:
                open_protected_backup(data, "wrong phrase")
            except BackupPasswordError:
                wrong_refused = True
            tampered_refused = True
            for position in (12, len(data) // 2, len(data) - 1):
                tampered = bytearray(data)
                tampered[position] ^= 1
                try:
                    open_protected_backup(bytes(tampered), BACKUP_PHRASE)
                    tampered_refused = False
                except BackupPasswordError:
                    pass
            client.post("/api/v1/workspace/reset", json={"confirm": True})
            r_restore = client.post(
                "/api/v1/workspace/restore",
                files={
                    "file": (
                        "backup.lemonbak",
                        io.BytesIO(data),
                        "application/octet-stream",
                    )
                },
                data={"password": BACKUP_PHRASE},
            )
            restore_ok = (
                r_restore.status_code == 200
                and r_restore.json().get("workspace", {}).get("total_bills") == 3
            )
            password_absent = all(
                BACKUP_PHRASE.encode("utf-8") not in path.read_bytes()
                for path in store.db_path.parent.rglob("*")
                if path.is_file()
            )
            passed = (
                magic_ok
                and right_ok
                and wrong_refused
                and tampered_refused
                and restore_ok
                and password_absent
            )
            metrics = {
                "magic_ok": str(magic_ok),
                "right_password_opens": str(right_ok),
                "wrong_password_refused": str(wrong_refused),
                "tampered_refused": str(tampered_refused),
                "restore_total_bills": r_restore.json()
                .get("workspace", {})
                .get("total_bills")
                if r_restore.status_code == 200
                else 0,
                "company_id": real_id,
            }
    except Exception as exc:  # pragma: no cover
        passed = False
        metrics = {"error": f"{type(exc).__name__}: {exc}"}
    return _outcome(
        "SAFETY-5",
        "Password-protected backup hides the books, opens only with the right password and rejects tampering",
        passed,
        "Encrypted backup had LEMONBKP header, hid the brand name, opened with the right password, rejected wrong/tampered bytes and restored cleanly."
        if passed
        else "Encrypted backup or restore check failed.",
        metrics,
    )


def _build_version_6_database(path: Path) -> None:
    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        for spec in MIGRATIONS[:6]:
            conn.execute("BEGIN IMMEDIATE")
            spec.apply(conn)
            conn.execute(f"PRAGMA user_version = {spec.version}")
            conn.execute("COMMIT")
    finally:
        conn.close()


def _scenario_safety_6_version_6_upgrade() -> Any:
    copy_statements = (
        "DELETE FROM brand_profile",
        "DELETE FROM company_gstins",
        "DELETE FROM companies",
        "DELETE FROM workspace_meta",
        "INSERT INTO companies (company_id, brand_name, gstin, state_code, entity_type, "
        "prior_fy_turnover_inr, fy_start_month, is_active, created_at, updated_at) "
        "SELECT company_id, brand_name, gstin, state_code, entity_type, prior_fy_turnover_inr, "
        "fy_start_month, is_active, created_at, updated_at FROM src.companies",
        "INSERT INTO brand_profile SELECT * FROM src.brand_profile",
        "INSERT INTO company_gstins SELECT * FROM src.company_gstins",
        "INSERT INTO workspace_meta SELECT * FROM src.workspace_meta",
        "INSERT INTO purchase_bills SELECT * FROM src.purchase_bills",
        "INSERT INTO sales_recon_runs SELECT * FROM src.sales_recon_runs",
        "INSERT INTO gstr2b_recon_runs SELECT * FROM src.gstr2b_recon_runs",
        "INSERT INTO chat_messages SELECT * FROM src.chat_messages",
        "INSERT INTO audit_events SELECT * FROM src.audit_events",
    )
    bill_query = (
        "SELECT company_id, bill_id, total_amount, taxable_value, cgst, sgst, igst, safe_end_state "
        "FROM purchase_bills ORDER BY company_id, bill_id"
    )
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            source = tmpdir / "source.db"
            source_store = WorkspaceStore(source)
            set_workspace_store(source_store)
            try:
                client = TestClient(app)
                _make_real_business(client, source_store)
            finally:
                set_workspace_store(None)

            old = tmpdir / "old.db"
            _build_version_6_database(old)
            conn = sqlite3.connect(str(old), isolation_level=None)
            try:
                conn.execute("ATTACH DATABASE ? AS src", (str(source),))
                for statement in copy_statements:
                    conn.execute(statement)
            finally:
                conn.close()

            conn = sqlite3.connect(str(old))
            try:
                bills_before = conn.execute(bill_query).fetchall()
            finally:
                conn.close()
            version_before = get_schema_version(old)
            upgraded = WorkspaceStore(old)
            conn = sqlite3.connect(str(old))
            try:
                bills_after = conn.execute(bill_query).fetchall()
            finally:
                conn.close()
            totals_match = bills_after == bills_before and len(bills_after) == 3
            passed = (
                version_before == 6
                and LATEST_SCHEMA_VERSION >= 7
                and upgraded.schema_version == LATEST_SCHEMA_VERSION
                and get_schema_version(old) == LATEST_SCHEMA_VERSION
                and totals_match
                and upgraded.last_migration_snapshot is not None
                and get_schema_version(upgraded.last_migration_snapshot) == 6
            )
            metrics = {
                "version_before": version_before,
                "version_after": get_schema_version(old),
                "bills_preserved": len(bills_after),
            }
    except Exception as exc:  # pragma: no cover
        passed = False
        metrics = {"error": f"{type(exc).__name__}: {exc}"}
    return _outcome(
        "SAFETY-6",
        "A version 6 database upgrades to the latest schema with the same bills and totals",
        passed,
        "Built a version 6 database from the first six migrations, upgraded it to the latest schema with a v6 snapshot and identical bill rows/totals."
        if passed
        else "Version 6 upgrade changed bills or failed to snapshot.",
        metrics,
    )


def _scenario_safety_7_erase_everything_and_start_fresh() -> Any:
    try:
        with sandbox(), _isolated_store("safety_erase") as (store, client):
            _make_real_business(client, store)
            r_no = client.post("/api/v1/workspace/erase", json={})
            unconfirmed_ok = (
                r_no.status_code == 422
                and _scalar(store.db_path, "SELECT COUNT(*) FROM purchase_bills") == 3
            )
            r_erase = client.post("/api/v1/workspace/erase", json={"confirm": True})
            backup_name = r_erase.json().get("backup_name", "")
            inbox = client.get("/api/v1/founder/inbox").json()
            fresh_ok = (
                r_erase.status_code == 200
                and inbox.get("needs_onboarding") is True
                and inbox.get("brand_profile", {}).get("brand_gstin") == ""
                and all(
                    _scalar(store.db_path, f"SELECT COUNT(*) FROM {table}") == 0  # noqa: S608
                    for table in (
                        "purchase_bills",
                        "bill_documents",
                        "sales_recon_runs",
                        "chat_messages",
                        "company_gstins",
                    )
                )
            )
            r_restore = client.post(
                f"/api/v1/workspace/backups/{backup_name}/restore", json={"confirm": True}
            )
            restore_ok = (
                r_restore.status_code == 200
                and r_restore.json().get("workspace", {}).get("total_bills") == 3
            )
            passed = unconfirmed_ok and fresh_ok and restore_ok
            metrics = {
                "erase_status": r_erase.status_code,
                "restore_status": r_restore.status_code,
            }
    except Exception as exc:  # pragma: no cover
        passed = False
        metrics = {"error": f"{type(exc).__name__}: {exc}"}
    return _outcome(
        "SAFETY-7",
        "Erase everything leaves a new company with no old data, and the safety copy restores it",
        passed,
        "Erase needed confirmation, opened on the welcome steps with no old books, and the safety copy restored all 3 bills."
        if passed
        else "Erase confirmation, fresh start or restore check failed.",
        metrics,
    )


SCENARIOS = [
    ("F13", _scenario_safety_1_sample_leaves_real_books_untouched),
    ("F13", _scenario_safety_2_confirmed_reset_backup_and_restore),
    ("F13", _scenario_safety_3_real_gstin_while_sample_open),
    ("F13", _scenario_safety_4_new_company_has_exact_typed_gstin),
    ("F13", _scenario_safety_5_encrypted_backup),
    ("F13", _scenario_safety_6_version_6_upgrade),
    ("F13", _scenario_safety_7_erase_everything_and_start_fresh),
]
