"""Sprint A3b golden tests: IST timestamps, persistent FY CN sequences, suspense, tax audit & partial returns."""

from __future__ import annotations

import calendar
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.migrations import LATEST_SCHEMA_VERSION, get_schema_version
from src.db.store import WorkspaceStore
from src.engine.reconcile_sales import _audit_shopify_order_tax, reconcile_d2c_sales
from src.ingest.razorpay_csv import (
    parse_razorpay_recon_api_payload,
    parse_razorpay_settlement_csv,
)
from src.ingest.shiprocket_csv import parse_shiprocket_csv
from src.ingest.shopify_csv import (
    INVALID_ORDER_DATE_SENTINEL,
    parse_date_safe,
    parse_ist_date,
    parse_shopify_orders,
)
from src.schema import (
    CompanyCreateRequest,
    SafeEndState,
    SKUHsnOverrideRecord,
    TaxSupplyType,
    TriageBucket,
)

ZERO = Decimal("0.00")


class TestA3bSalesIstCnTaxPartial(unittest.TestCase):
    def _assert_balanced(self, summary) -> None:
        total_dr = sum((p.dr for p in summary.trial_balance), ZERO)
        total_cr = sum((p.cr for p in summary.trial_balance), ZERO)
        self.assertEqual(total_dr, total_cr)

    def _tb_map(self, summary) -> dict[str, tuple[Decimal, Decimal]]:
        return {p.account: (p.dr, p.cr) for p in summary.trial_balance}

    # ------------------------------------------------------------------
    # 1. IST timezone FY boundary conversions
    # ------------------------------------------------------------------
    def test_ist_timezone_fy_boundary_all_sources(self) -> None:
        self.assertEqual(parse_ist_date("2026-03-31T19:30:00Z"), date(2026, 4, 1))
        self.assertEqual(parse_ist_date("2026-03-31 19:30:00 +0000"), date(2026, 4, 1))
        self.assertEqual(parse_ist_date("2026-03-31T18:30:00Z"), date(2026, 4, 1))
        self.assertEqual(parse_ist_date("2026-03-31T18:29:59Z"), date(2026, 3, 31))
        self.assertEqual(parse_ist_date("2026-03-31 14:00:00 -0500"), date(2026, 4, 1))
        self.assertEqual(parse_ist_date("2026-03-31 19:30:00 UTC"), date(2026, 4, 1))
        self.assertEqual(parse_ist_date("2026-03-31 19:30:00 GMT"), date(2026, 4, 1))
        self.assertEqual(parse_ist_date("2026-03-31 19:30:00 IST"), date(2026, 3, 31))
        self.assertEqual(parse_ist_date("31-03-2026 19:30:00 UTC"), date(2026, 4, 1))
        self.assertEqual(parse_ist_date("31/03/2026 07:30 PM IST"), date(2026, 3, 31))
        self.assertEqual(parse_ist_date("2026-03-31T19:30:00.123Z"), date(2026, 4, 1))
        self.assertEqual(parse_ist_date("2026-03-31 19:30:00 Z"), date(2026, 4, 1))

        shopify_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency\n"
            "#TZ1,2026-03-31T19:30:00Z,paid,fulfilled,MH,1000.00,0.00,0.00,47.62,1000.00,Razorpay,INR\n"
            "#TZ2,2026-03-31 19:30:00 +0000,paid,fulfilled,MH,1000.00,0.00,0.00,47.62,1000.00,Razorpay,INR\n"
            "#TZ3,2026-03-31T18:30:00Z,paid,fulfilled,MH,1000.00,0.00,0.00,47.62,1000.00,Razorpay,INR\n"
            "#TZ4,2026-03-31T18:29:59Z,paid,fulfilled,MH,1000.00,0.00,0.00,47.62,1000.00,Razorpay,INR\n"
            "#TZ5,2026-03-31 14:00:00 -0500,paid,fulfilled,MH,1000.00,0.00,0.00,47.62,1000.00,Razorpay,INR\n"
        )
        orders = parse_shopify_orders(shopify_csv, default_date=date(2026, 4, 5))
        self.assertEqual(
            [o.order_date for o in orders],
            [
                date(2026, 4, 1),
                date(2026, 4, 1),
                date(2026, 4, 1),
                date(2026, 3, 31),
                date(2026, 4, 1),
            ],
        )
        self.assertTrue(all(o.order_date_valid for o in orders))

        shiprocket_csv = (
            "Channel Order ID,AWB Code,Status,Payment Mode,Order Total,"
            "Remittance Date,Shipped Date,RTO Delivered Date\n"
            "#TZ1,AWB1,Delivered,COD,1000.00,2026-03-31T19:30:00Z,"
            "2026-03-31 18:30:00 +0000,2026-03-31T18:29:59Z\n"
        )
        shipments = parse_shiprocket_csv(shiprocket_csv, default_date=date(2020, 1, 1))
        self.assertEqual(shipments[0].remittance_date, date(2026, 4, 1))
        self.assertEqual(shipments[0].dispatch_date, date(2026, 4, 1))
        self.assertEqual(shipments[0].rto_delivered_date, date(2026, 3, 31))
        self.assertEqual(shipments[0].date_parse_errors, ())

        razorpay_csv = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,settlement_utr,settled_at\n"
            "pay_1,#TZ1,payment,1000.00,20.00,3.60,976.40,UTR1,2026-03-31T19:30:00Z\n"
            "pay_2,#TZ2,payment,1000.00,20.00,3.60,976.40,UTR2,2026-03-31 18:30:00 +0000\n"
        )
        rzp = parse_razorpay_settlement_csv(razorpay_csv, default_date=date(2020, 1, 1))
        self.assertEqual([r.settlement_date for r in rzp], [date(2026, 4, 1), date(2026, 4, 1)])
        self.assertEqual(rzp[0].date_parse_errors, ())

        epoch_1830_utc = calendar.timegm(
            datetime(2026, 3, 31, 18, 30, tzinfo=timezone.utc).timetuple()
        )
        api_payload = {
            "items": [
                {
                    "entity_id": "pay_api_ts",
                    "type": "payment",
                    "amount": 100000,
                    "fee": 2000,
                    "tax": 360,
                    "credit": 97640,
                    "debit": 0,
                    "order_receipt": "#TZ1",
                    "settlement_utr": "UTRAPI1",
                    "settled_at": epoch_1830_utc,
                },
                {
                    "entity_id": "pay_api_iso",
                    "type": "payment",
                    "amount": 100000,
                    "fee": 2000,
                    "tax": 360,
                    "credit": 97640,
                    "debit": 0,
                    "order_receipt": "#TZ2",
                    "settlement_utr": "UTRAPI2",
                    "settled_at": "2026-03-31T18:30:00Z",
                },
            ]
        }
        api_rows = parse_razorpay_recon_api_payload(api_payload)
        self.assertEqual(
            [r.settlement_date for r in api_rows], [date(2026, 4, 1), date(2026, 4, 1)]
        )
        self.assertEqual(api_rows[0].date_parse_errors, ())

    # ------------------------------------------------------------------
    # 2. Malformed / US dates: strict rejection, no silent fallback
    # ------------------------------------------------------------------
    def test_malformed_and_us_dates_strictly_rejected(self) -> None:
        for bad in (
            "12/31/2026",
            "garbage-date",
            "2026-02-30",
            "2026-12-05garbage",
            "15-12-2026 garbage",
            "",
            "   ",
            None,
        ):
            with self.assertRaises(ValueError):
                parse_ist_date(bad)
        self.assertEqual(parse_date_safe("", date(2026, 12, 14)), date(2026, 12, 14))
        self.assertEqual(parse_date_safe(None, date(2026, 12, 14)), date(2026, 12, 14))
        with self.assertRaises(ValueError):
            parse_date_safe("12/31/2026", date(2026, 12, 14))

        bad_shopify_csv = (
            "Name,Created at,Cancelled at,Financial Status,Fulfillment Status,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,"
            "Payment Method,Currency\n"
            "#BADDT1,12/31/2026,,paid,fulfilled,MH,1050.00,0.00,0.00,50.00,1050.00,Razorpay,INR\n"
            "#BADDT2,garbage-date,,paid,fulfilled,MH,1050.00,0.00,0.00,50.00,1050.00,Razorpay,INR\n"
            "#BADDT3,2026-02-30,,paid,fulfilled,MH,1050.00,0.00,0.00,50.00,1050.00,Razorpay,INR\n"
            "#BADDT4,2026-12-05garbage,,paid,fulfilled,MH,1050.00,0.00,0.00,50.00,1050.00,Razorpay,INR\n"
            "#BADDT5,,,paid,fulfilled,MH,1050.00,0.00,0.00,50.00,1050.00,Razorpay,INR\n"
            "#BADDT6,2026-12-05,not-a-date,paid,fulfilled,MH,1050.00,0.00,0.00,50.00,1050.00,Razorpay,INR\n"
        )
        orders = parse_shopify_orders(bad_shopify_csv, default_date=date(2026, 12, 15))
        self.assertEqual(len(orders), 6)
        for order in orders:
            self.assertFalse(order.order_date_valid)
            self.assertNotEqual(order.order_date, date(2026, 12, 15))
            self.assertTrue(order.date_parse_error)
        for order in orders[:5]:
            self.assertEqual(order.order_date, INVALID_ORDER_DATE_SENTINEL)
        self.assertEqual(orders[0].raw_order_date, "12/31/2026")
        self.assertEqual(orders[5].order_date, date(2026, 12, 5))
        self.assertIsNone(orders[5].cancelled_at)

        summary = reconcile_d2c_sales(
            orders, [], [], "MH", recon_date=date(2026, 12, 15)
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertEqual(summary.vouchers_posted, 0)
        self.assertEqual(summary.trial_balance, ())
        invalid_ex = [e for e in summary.exceptions if e.code == "INVALID_ORDER_DATE"]
        self.assertEqual(len(invalid_ex), 6)
        for ex in invalid_ex:
            self.assertEqual(ex.severity, SafeEndState.HARD_INTEGRITY_BLOCK)
            self.assertEqual(ex.bucket, TriageBucket.A)

        bad_sr = parse_shiprocket_csv(
            "Channel Order ID,AWB Code,Status,Payment Mode,Order Total,"
            "Remittance Date,Shipped Date,RTO Delivered Date\n"
            "#BADDT1,AWB1,Delivered,COD,1050.00,not-a-date,garbage,12/31/2026\n"
        )
        self.assertIsNone(bad_sr[0].remittance_date)
        self.assertIsNone(bad_sr[0].dispatch_date)
        self.assertIsNone(bad_sr[0].rto_delivered_date)
        self.assertEqual(len(bad_sr[0].date_parse_errors), 3)

        bad_rzp = parse_razorpay_settlement_csv(
            "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at\n"
            "pay_bad,#BADDT1,payment,1050.00,21.00,3.78,1025.22,0.00,UTR_BAD,12/31/2026\n"
        )
        self.assertIsNone(bad_rzp[0].settlement_date)
        self.assertEqual(len(bad_rzp[0].date_parse_errors), 1)

        bad_api = parse_razorpay_recon_api_payload(
            {
                "items": [
                    {
                        "entity_id": "pay_bad_api",
                        "order_receipt": "#BADDT1",
                        "type": "payment",
                        "amount": 105000,
                        "fee": 2100,
                        "tax": 378,
                        "credit": 102522,
                        "settled_at": True,
                    },
                    {
                        "entity_id": "pay_bad_api2",
                        "order_receipt": "#BADDT1",
                        "type": "payment",
                        "amount": 105000,
                        "fee": 2100,
                        "tax": 378,
                        "credit": 102522,
                        "settled_at": "garbage-date",
                    },
                ]
            }
        )
        self.assertIsNone(bad_api[0].settlement_date)
        self.assertIsNone(bad_api[1].settlement_date)
        self.assertTrue(bad_api[0].date_parse_errors)
        self.assertTrue(bad_api[1].date_parse_errors)

        mixed_summary = reconcile_d2c_sales(
            orders=[orders[0]],
            shipments=bad_sr,
            settlements=bad_rzp,
            seller_state="MH",
            recon_date=date(2026, 12, 15),
        )
        source_codes = [
            (e.source, e.code)
            for e in mixed_summary.exceptions
            if e.code == "INVALID_ORDER_DATE"
        ]
        self.assertIn(("shopify", "INVALID_ORDER_DATE"), source_codes)
        self.assertIn(("shiprocket", "INVALID_ORDER_DATE"), source_codes)
        self.assertIn(("razorpay", "INVALID_ORDER_DATE"), source_codes)
        self.assertEqual(mixed_summary.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)

    # ------------------------------------------------------------------
    # 3. Persistent SQLite FY CN sequence counters + stateless month-scoped
    # ------------------------------------------------------------------
    def test_cn_sequence_v3_to_v4_migration_and_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cn_v3.db"
            store = WorkspaceStore(db_path)
            self.assertEqual(store.schema_version, LATEST_SCHEMA_VERSION)
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("DROP TABLE IF EXISTS credit_note_sequences")
                conn.execute("PRAGMA user_version = 3")
                conn.execute("DELETE FROM schema_migrations WHERE version = 4")
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(get_schema_version(db_path), 3)

            upgraded = WorkspaceStore(db_path)
            self.assertEqual(upgraded.schema_version, LATEST_SCHEMA_VERSION)
            self.assertEqual(get_schema_version(db_path), LATEST_SCHEMA_VERSION)
            self.assertIsNotNone(upgraded.last_migration_snapshot)
            assert upgraded.last_migration_snapshot is not None
            self.assertTrue(upgraded.last_migration_snapshot.exists())
            self.assertEqual(get_schema_version(upgraded.last_migration_snapshot), 3)

            nums = upgraded.allocate_credit_note_numbers(financial_year="2026-27", count=2)
            self.assertEqual(nums, ["CN-2627-0001", "CN-2627-0002"])
            self.assertTrue(all(len(n) <= 16 for n in nums))
            self.assertEqual(upgraded.get_credit_note_sequence(financial_year="2627"), 2)

    def test_cn_sequence_company_isolation_rollover_prefix_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "cn_seq.db")
            comp_b = store.create_company(
                CompanyCreateRequest(
                    company_id="co-b",
                    brand_name="Aura Botanics Pvt. Ltd.",
                    gstin="27AABCL1234C1Z4",
                    state_code="MH",
                )
            )

            self.assertEqual(
                store.allocate_credit_note_numbers(financial_year="2526", count=1),
                ["CN-2526-0001"],
            )
            self.assertEqual(
                store.allocate_credit_note_numbers(financial_year="2627", count=1),
                ["CN-2627-0001"],
            )
            self.assertEqual(
                store.allocate_credit_note_numbers(financial_year="2026-27", count=1),
                ["CN-2627-0002"],
            )
            self.assertEqual(
                store.allocate_credit_note_numbers(
                    financial_year="2627", count=1, company_id=comp_b.company_id
                ),
                ["CN-2627-0001"],
            )
            self.assertEqual(
                store.get_credit_note_sequence(financial_year="2627", company_id="default"),
                2,
            )
            self.assertEqual(
                store.get_credit_note_sequence(
                    financial_year="2627", company_id=comp_b.company_id
                ),
                1,
            )

            weird = store.allocate_credit_note_numbers(
                financial_year="2627",
                count=1,
                prefix="cn / very-long-prefix!",
            )
            self.assertEqual(len(weird[0]), 16)
            self.assertTrue(weird[0].endswith("-2627-0001") or "-2627-" in weird[0])
            self.assertNotIn("/", weird[0])
            self.assertNotIn(" ", weird[0])
            self.assertNotIn("!", weird[0])

            self.assertEqual(
                store.next_credit_note_number(cn_date=date(2026, 11, 15)),
                "CN-2627-0003",
            )
            allocator = store.make_credit_note_allocator(company_id=comp_b.company_id)
            self.assertEqual(allocator(date(2026, 12, 1), "CN"), "CN-2627-0002")

            with self.assertRaises(ValueError):
                store.allocate_credit_note_numbers(financial_year="2627", count=0)
            with self.assertRaises(ValueError):
                store.allocate_credit_note_numbers(financial_year="2026-2027")
            with self.assertRaises(ValueError):
                store.get_credit_note_sequence(financial_year="2628")

    def test_cn_sequence_persisted_api_nov_dec_and_12_thread_concurrency_backup(self) -> None:
        shop_nov = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency\n"
            "#2001,2026-11-10 12:00:00 +0530,pending,fulfilled,KA,"
            "1799.00,0.00,0.00,85.67,1799.00,COD,INR\n"
        )
        sr_nov = (
            "Channel Order ID,AWB Code,Courier Company,Status,Payment Method,Order Total,"
            "COD Payable Amount,Remitted Amount,UTR,Remittance Date,Freight Charges,"
            "RTO Charges,Weight Discrepancy,Shipped Date,RTO Delivered Date\n"
            "#2001,AWB_NOV,Delhivery,RTO Delivered,COD,1799.00,1799.00,0.00,,,"
            "50.00,50.00,0.00,2026-11-11,2026-11-20\n"
        )
        shop_dec = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency\n"
            "#3001,2026-12-10 12:00:00 +0530,pending,fulfilled,KA,"
            "1799.00,0.00,0.00,85.67,1799.00,COD,INR\n"
        )
        sr_dec = (
            "Channel Order ID,AWB Code,Courier Company,Status,Payment Method,Order Total,"
            "COD Payable Amount,Remitted Amount,UTR,Remittance Date,Freight Charges,"
            "RTO Charges,Weight Discrepancy,Shipped Date,RTO Delivered Date\n"
            "#3001,AWB_DEC,Delhivery,RTO Delivered,COD,1799.00,1799.00,0.00,,,"
            "50.00,50.00,0.00,2026-12-11,2026-12-20\n"
        )

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "api_cn.db"
            store = WorkspaceStore(db_path)
            set_workspace_store(store)
            try:
                client = TestClient(app)
                r_nov = client.post(
                    "/api/v1/workspace/sales/save",
                    json={
                        "seller_state": "MH",
                        "shopify_csv": shop_nov,
                        "shiprocket_csv": sr_nov,
                        "razorpay_csv": "",
                        "recon_date": "2026-11-30",
                        "return_period": "112026",
                    },
                )
                self.assertEqual(r_nov.status_code, 200, r_nov.text)
                self.assertEqual(
                    r_nov.json()["summary"]["credit_notes"][0]["credit_note_no"],
                    "CN-2627-0001",
                )
                r_dec = client.post(
                    "/api/v1/workspace/sales/save",
                    json={
                        "seller_state": "MH",
                        "shopify_csv": shop_dec,
                        "shiprocket_csv": sr_dec,
                        "razorpay_csv": "",
                        "recon_date": "2026-12-31",
                        "return_period": "122026",
                    },
                )
                self.assertEqual(r_dec.status_code, 200, r_dec.text)
                self.assertEqual(
                    r_dec.json()["summary"]["credit_notes"][0]["credit_note_no"],
                    "CN-2627-0002",
                )
                # Stateless preview endpoint must NOT consume the SQLite counter.
                r_preview = client.post(
                    "/api/v1/reconcile/sales",
                    json={
                        "seller_state": "MH",
                        "shopify_csv": shop_dec,
                        "shiprocket_csv": sr_dec,
                        "razorpay_csv": "",
                        "recon_date": "2026-12-31",
                    },
                )
                self.assertEqual(r_preview.status_code, 200, r_preview.text)
                self.assertEqual(
                    r_preview.json()["credit_notes"][0]["credit_note_no"],
                    "CN-2627-12-0001",
                )
                self.assertEqual(
                    store.get_credit_note_sequence(financial_year="2627"), 2
                )
            finally:
                set_workspace_store(None)

            # Stateless Nov vs Dec CN numbers are unique per month and <= 16 chars.
            stateless_nov = reconcile_d2c_sales(
                parse_shopify_orders(shop_nov),
                parse_shiprocket_csv(sr_nov),
                [],
                "MH",
                recon_date=date(2026, 11, 30),
            ).credit_notes[0].credit_note_no
            stateless_dec = reconcile_d2c_sales(
                parse_shopify_orders(shop_dec),
                parse_shiprocket_csv(sr_dec),
                [],
                "MH",
                recon_date=date(2026, 12, 31),
            ).credit_notes[0].credit_note_no
            self.assertEqual(stateless_nov, "CN-2627-11-0001")
            self.assertEqual(stateless_dec, "CN-2627-12-0001")
            self.assertLessEqual(len(stateless_nov), 16)
            self.assertLessEqual(len(stateless_dec), 16)

            # 12-thread concurrent allocation across independent connections: no gaps/collisions.
            stores = [WorkspaceStore(db_path) for _ in range(12)]

            def worker(idx: int) -> list[str]:
                return stores[idx].allocate_credit_note_numbers(
                    financial_year="2027-28", count=3
                )

            with ThreadPoolExecutor(max_workers=12) as pool:
                batches = list(pool.map(worker, range(12)))
            all_numbers = [n for batch in batches for n in batch]
            self.assertEqual(len(all_numbers), 36)
            self.assertEqual(len(set(all_numbers)), 36)
            seqs = sorted(int(n.rsplit("-", 1)[1]) for n in all_numbers)
            self.assertEqual(seqs, list(range(1, 37)))
            self.assertTrue(all(len(n) <= 16 for n in all_numbers))

            # Backup/restore preserves credit note sequence counters.
            prev_count = store.get_credit_note_sequence(financial_year="2627")
            zip_bytes, meta = store.create_backup_zip()
            self.assertGreaterEqual(meta["counts"]["credit_note_sequences"], 1)
            self.assertEqual(meta["schema_version"], LATEST_SCHEMA_VERSION)
            restored = WorkspaceStore(Path(tmp) / "restored_cn.db")
            restored.restore_from_backup_zip(zip_bytes)
            self.assertEqual(
                restored.get_credit_note_sequence(financial_year="2627"), prev_count
            )
            next_after_restore = restored.next_credit_note_number(
                cn_date=date(2027, 1, 5)
            )
            self.assertEqual(next_after_restore, f"CN-2627-{prev_count + 1:04d}")

    def test_corrupted_shiprocket_and_razorpay_dates_never_post_or_burn_cn(self) -> None:
        # Malformed Shiprocket RTO Delivered Date: 0 CNs and 0 persisted CN sequence consumed.
        shop = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency\n"
            "#BADSR,2026-12-05 12:00:00 +0530,pending,fulfilled,KA,"
            "1799.00,0.00,0.00,85.67,1799.00,COD,INR\n"
        )
        bad_sr = (
            "Channel Order ID,AWB Code,Courier Company,Status,Payment Method,Order Total,"
            "COD Payable Amount,Remitted Amount,UTR,Remittance Date,Freight Charges,"
            "RTO Charges,Weight Discrepancy,Shipped Date,RTO Delivered Date\n"
            "#BADSR,AWB_BADSR,Delhivery,RTO Delivered,COD,1799.00,1799.00,0.00,,,"
            "50.00,50.00,0.00,2026-12-06,not-a-date\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "bad_sr_cn.db")
            sr_summary = reconcile_d2c_sales(
                parse_shopify_orders(shop),
                parse_shiprocket_csv(bad_sr),
                [],
                "MH",
                recon_date=date(2026, 12, 15),
                cn_number_allocator=store.make_credit_note_allocator(),
            )
            self.assertEqual(sr_summary.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
            codes = {e.code for e in sr_summary.exceptions}
            self.assertIn("INVALID_ORDER_DATE", codes)
            self.assertNotIn("ORDER_MISSING_SHIPMENT", codes)
            self.assertEqual(len(sr_summary.credit_notes), 0)
            self.assertEqual(store.get_credit_note_sequence(financial_year="2627"), 0)
            self._assert_balanced(sr_summary)

        # Malformed Razorpay settled_at: INVALID_ORDER_DATE and Rs 0 Bank_Account posting.
        paid_shop = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency\n"
            "#BADRZP,2026-12-05 12:00:00 +0530,paid,fulfilled,MH,"
            "1000.00,0.00,0.00,50.00,1050.00,Razorpay,INR\n"
        )
        good_sr = (
            "Channel Order ID,AWB Code,Courier Company,Status,Payment Method,Order Total,"
            "Forward Freight\n"
            "#BADRZP,AWB_BADRZP,Delhivery,Delivered,Prepaid,1050.00,0.00\n"
        )
        bad_rzp = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at\n"
            "pay_badrzp,#BADRZP,payment,1050.00,21.00,3.78,1025.22,0.00,UTR_BADRZP,not-a-date\n"
        )
        rzp_summary = reconcile_d2c_sales(
            parse_shopify_orders(paid_shop),
            parse_shiprocket_csv(good_sr),
            parse_razorpay_settlement_csv(bad_rzp),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        rzp_tb = self._tb_map(rzp_summary)
        self.assertIn(
            "INVALID_ORDER_DATE", {e.code for e in rzp_summary.exceptions}
        )
        self.assertEqual(rzp_tb.get("Bank_Account", (ZERO, ZERO)), (ZERO, ZERO))
        self._assert_balanced(rzp_summary)

    # ------------------------------------------------------------------
    # 4. Blank / invalid buyer-state quarantine into Sales_Tax_Suspense
    # ------------------------------------------------------------------
    def test_blank_and_invalid_buyer_state_quarantine_and_rto_reversal(self) -> None:
        shopify_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Currency\n"
            "#NOSTATE,2026-12-05 12:00:00 +0530,paid,fulfilled,Razorpay,,"
            "1000.00,0.00,0.00,50.00,1050.00,INR\n"
        )
        shiprocket_csv = (
            "Channel Order ID,AWB Code,Courier Company,Status,Payment Mode,Order Total,"
            "COD Amount,Forward Freight\n"
            "#NOSTATE,AWB_NS,Delhivery,Delivered,Prepaid,1050.00,0.00,0.00\n"
        )
        razorpay_csv = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at\n"
            "pay_ns,#NOSTATE,payment,1050.00,21.00,3.78,1025.22,0.00,UTR_NS,2026-12-06\n"
        )
        summary = reconcile_d2c_sales(
            parse_shopify_orders(shopify_csv),
            parse_shiprocket_csv(shiprocket_csv),
            parse_razorpay_settlement_csv(razorpay_csv),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.NEEDS_REVIEW)
        tb = self._tb_map(summary)
        self.assertEqual(tb.get("Sales_Tax_Suspense"), (ZERO, Decimal("50.00")))
        self.assertEqual(tb.get("Output_CGST", (ZERO, ZERO)), (ZERO, ZERO))
        self.assertEqual(tb.get("Output_SGST", (ZERO, ZERO)), (ZERO, ZERO))
        self.assertEqual(tb.get("Output_IGST", (ZERO, ZERO)), (ZERO, ZERO))
        self.assertEqual(tb.get("Sales_Revenue"), (ZERO, Decimal("1000.00")))
        missing = [e for e in summary.exceptions if e.code == "MISSING_BUYER_STATE"]
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0].severity, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(missing[0].bucket, TriageBucket.C)
        self.assertEqual(missing[0].amount_diff, Decimal("50.00"))
        self.assertEqual(
            missing[0].narration,
            "Order #NOSTATE has no delivery state, so Lemon cannot tell which GST applies. "
            "It is not in the return yet. Choose the state to add it.",
        )
        self.assertNotIn("Sales_Tax_Suspense", missing[0].narration)
        self.assertNotIn("quarantined", missing[0].narration.lower())
        self._assert_balanced(summary)

        # Invalid non-blank state ('ZZ') must also be quarantined.
        invalid_state_csv = shopify_csv.replace(
            "#NOSTATE,2026-12-05 12:00:00 +0530,paid,fulfilled,Razorpay,,",
            "#BADSTATE,2026-12-05 12:00:00 +0530,paid,fulfilled,Razorpay,ZZ,",
        )
        invalid_summary = reconcile_d2c_sales(
            parse_shopify_orders(invalid_state_csv),
            parse_shiprocket_csv(shiprocket_csv.replace("#NOSTATE", "#BADSTATE")),
            parse_razorpay_settlement_csv(razorpay_csv.replace("#NOSTATE", "#BADSTATE")),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        invalid_tb = self._tb_map(invalid_summary)
        self.assertEqual(
            invalid_tb.get("Sales_Tax_Suspense"), (ZERO, Decimal("50.00"))
        )
        self.assertIn(
            "MISSING_BUYER_STATE", {e.code for e in invalid_summary.exceptions}
        )
        self.assertEqual(invalid_summary.safe_end_state, SafeEndState.NEEDS_REVIEW)

        # RTO Delivered on a blank-state order reverses Sales_Tax_Suspense cleanly.
        rto_shopify = (
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Currency\n"
            "#NSRTO,2026-12-05 12:00:00 +0530,pending,fulfilled,COD,,"
            "1000.00,0.00,0.00,50.00,1050.00,INR\n"
        )
        rto_sr = (
            "Channel Order ID,AWB Code,Courier Company,Status,Payment Mode,Order Total,"
            "COD Amount,Forward Freight,RTO Freight,RTO Delivered Date\n"
            "#NSRTO,AWB_NSRTO,Delhivery,RTO Delivered,COD,1050.00,1050.00,0.00,0.00,2026-12-11\n"
        )
        rto_summary = reconcile_d2c_sales(
            parse_shopify_orders(rto_shopify),
            parse_shiprocket_csv(rto_sr),
            [],
            "MH",
            recon_date=date(2026, 12, 15),
        )
        rto_tb = self._tb_map(rto_summary)
        self.assertEqual(rto_tb.get("Sales_Tax_Suspense", (ZERO, ZERO)), (ZERO, ZERO))
        self.assertEqual(rto_tb.get("Output_CGST", (ZERO, ZERO)), (ZERO, ZERO))
        self.assertEqual(rto_tb.get("Output_SGST", (ZERO, ZERO)), (ZERO, ZERO))
        self.assertEqual(rto_tb.get("Output_IGST", (ZERO, ZERO)), (ZERO, ZERO))
        self.assertEqual(len(rto_summary.credit_notes), 1)
        cn = rto_summary.credit_notes[0]
        self.assertEqual(cn.cgst, ZERO)
        self.assertEqual(cn.sgst, ZERO)
        self.assertEqual(cn.igst, ZERO)
        self.assertEqual(cn.buyer_state, "")
        self.assertEqual(cn.total_value, Decimal("1050.00"))
        self.assertEqual(cn.taxable_value, Decimal("1000.00"))
        self._assert_balanced(rto_summary)

    def test_api_sales_save_company_scoping_and_invalid_return_period_no_cn_burn(self) -> None:
        shop_nov = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency\n"
            "#COB1,2026-11-10 12:00:00 +0530,pending,fulfilled,KA,"
            "1799.00,0.00,0.00,85.67,1799.00,COD,INR\n"
        )
        sr_nov = (
            "Channel Order ID,AWB Code,Courier Company,Status,Payment Method,Order Total,"
            "COD Payable Amount,Remitted Amount,UTR,Remittance Date,Freight Charges,"
            "RTO Charges,Weight Discrepancy,Shipped Date,RTO Delivered Date\n"
            "#COB1,AWB_COB1,Delhivery,RTO Delivered,COD,1799.00,1799.00,0.00,,,"
            "50.00,50.00,0.00,2026-11-11,2026-11-20\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "api_company_scope.db")
            store.create_company(
                CompanyCreateRequest(
                    company_id="co-b",
                    brand_name="Aura Botanics Pvt. Ltd.",
                    gstin="27AABCL1234C1Z4",
                    state_code="MH",
                )
            )
            set_workspace_store(store)
            try:
                client = TestClient(app)
                r_ok = client.post(
                    "/api/v1/workspace/sales/save",
                    json={
                        "seller_state": "MH",
                        "shopify_csv": shop_nov,
                        "shiprocket_csv": sr_nov,
                        "razorpay_csv": "",
                        "recon_date": "2026-11-30",
                        "return_period": "112026",
                        "company_id": "co-b",
                    },
                )
                self.assertEqual(r_ok.status_code, 200, r_ok.text)
                body = r_ok.json()
                self.assertEqual(body["workspace"]["active_company_id"], "co-b")
                self.assertEqual(
                    body["summary"]["credit_notes"][0]["credit_note_no"],
                    "CN-2627-0001",
                )
                seq_before = store.get_credit_note_sequence(
                    financial_year="2627", company_id="co-b"
                )
                self.assertEqual(seq_before, 1)

                # Invalid return_period must return 422 and must NOT advance CN counters.
                r_bad_period = client.post(
                    "/api/v1/workspace/sales/save",
                    json={
                        "seller_state": "MH",
                        "shopify_csv": shop_nov,
                        "shiprocket_csv": sr_nov,
                        "razorpay_csv": "",
                        "recon_date": "2026-11-30",
                        "return_period": "999999",
                        "company_id": "co-b",
                    },
                )
                self.assertEqual(r_bad_period.status_code, 422)
                bad_body = r_bad_period.json()
                self.assertEqual(bad_body["status"], "review_draft")
                self.assertEqual(bad_body["safe_end_state"], "hard_integrity_block")
                self.assertTrue(bad_body.get("error"))
                self.assertEqual(
                    store.get_credit_note_sequence(
                        financial_year="2627", company_id="co-b"
                    ),
                    seq_before,
                )
                self.assertEqual(
                    store.get_credit_note_sequence(
                        financial_year="2627", company_id="default"
                    ),
                    0,
                )

                # Unknown company_id returns 422 and does not burn any sequence.
                r_bad_company = client.post(
                    "/api/v1/workspace/sales/save",
                    json={
                        "seller_state": "MH",
                        "shopify_csv": shop_nov,
                        "shiprocket_csv": sr_nov,
                        "razorpay_csv": "",
                        "recon_date": "2026-11-30",
                        "return_period": "112026",
                        "company_id": "does-not-exist",
                    },
                )
                self.assertEqual(r_bad_company.status_code, 422)
                self.assertEqual(
                    r_bad_company.json()["safe_end_state"], "hard_integrity_block"
                )
                self.assertEqual(
                    store.get_credit_note_sequence(
                        financial_year="2627", company_id="co-b"
                    ),
                    seq_before,
                )
            finally:
                set_workspace_store(None)

    # ------------------------------------------------------------------
    # 5. Shopify collected tax vs HSN rate slab audit
    # ------------------------------------------------------------------
    def test_tax_audit_zero_tax_guards_and_exempt_goods(self) -> None:
        def parse_single(header_extra: str, row_extra: str, *, taxes: str, total: str, subtotal: str):
            csv_text = (
                "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
                "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,"
                "Lineitem name,Lineitem quantity,Lineitem price"
                + header_extra
                + "\n#AUDIT,2026-12-05 12:00:00 +0530,paid,fulfilled,KA,"
                + subtotal
                + ",0.00,0.00,"
                + taxes
                + ","
                + total
                + ",Razorpay,INR,Cotton Tee,1,"
                + subtotal
                + row_extra
                + "\n"
            )
            return parse_shopify_orders(csv_text)[0]

        taxable_zero = parse_single(",HSN", ",610910", taxes="0.00", total="2000.00", subtotal="2000.00")
        ex_zero = _audit_shopify_order_tax(taxable_zero, None)
        self.assertEqual([e.code for e in ex_zero], ["ZERO_TAX_ON_TAXABLE_GOODS"])
        self.assertEqual(ex_zero[0].severity, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(ex_zero[0].bucket, TriageBucket.C)
        self.assertGreater(ex_zero[0].amount_diff, ZERO)

        unannotated_zero = parse_single("", "", taxes="0.00", total="2000.00", subtotal="2000.00")
        ex_unannotated = _audit_shopify_order_tax(unannotated_zero, None)
        self.assertEqual([e.code for e in ex_unannotated], ["ZERO_TAX_ON_TAXABLE_GOODS"])
        self.assertEqual(ex_unannotated[0].amount_diff, Decimal("2000.00"))

        for exempt_hsn in ("490110", "961900"):
            exempt_order = parse_single(
                ",HSN", f",{exempt_hsn}", taxes="0.00", total="500.00", subtotal="500.00"
            )
            self.assertEqual(_audit_shopify_order_tax(exempt_order, None), [])

        # End-to-end: zero tax on taxable HSN must not auto_verify; exempt HSN can auto_verify.
        zero_tax_shop = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,"
            "Lineitem name,Lineitem quantity,Lineitem price,HSN\n"
            "#Z1,2026-12-05 12:00:00 +0530,paid,fulfilled,KA,2000.00,100.00,0.00,"
            "0.00,2100.00,Razorpay,INR,Cotton Tee,1,2000.00,610910\n"
        )
        zero_tax_sr = (
            "Channel Order ID,AWB Code,Status,Payment Mode,Order Total,Forward Freight\n"
            "#Z1,AWB_Z1,Delivered,Prepaid,2100.00,0.00\n"
        )
        zero_tax_rzp = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at\n"
            "pay_z1,#Z1,payment,2100.00,42.00,7.56,2050.44,0.00,UTR_Z1,2026-12-07\n"
        )
        z_summary = reconcile_d2c_sales(
            parse_shopify_orders(zero_tax_shop),
            parse_shiprocket_csv(zero_tax_sr),
            parse_razorpay_settlement_csv(zero_tax_rzp),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        self.assertEqual(z_summary.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("ZERO_TAX_ON_TAXABLE_GOODS", {e.code for e in z_summary.exceptions})
        self._assert_balanced(z_summary)

        exempt_shop = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,"
            "Lineitem name,Lineitem quantity,Lineitem price,HSN\n"
            "#EX1,2026-12-05 12:00:00 +0530,paid,fulfilled,KA,500.00,0.00,0.00,"
            "0.00,500.00,Razorpay,INR,Printed Book,1,500.00,490110\n"
        )
        exempt_sr = (
            "Channel Order ID,AWB Code,Status,Payment Mode,Order Total,Forward Freight\n"
            "#EX1,AWB_EX1,Delivered,Prepaid,500.00,0.00\n"
        )
        exempt_rzp = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at\n"
            "pay_ex1,#EX1,payment,500.00,10.00,1.80,488.20,0.00,UTR_EX1,2026-12-07\n"
        )
        ex_summary = reconcile_d2c_sales(
            parse_shopify_orders(exempt_shop),
            parse_shiprocket_csv(exempt_sr),
            parse_razorpay_settlement_csv(exempt_rzp),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        self.assertEqual(ex_summary.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self._assert_balanced(ex_summary)

    def test_tax_audit_rate_mismatch_effective_dates_overrides_and_clean_match(self) -> None:
        # Coupon Cliff: Rs 2,999 tee discounted to Rs 2,549.15; 18% collected, 5% applies.
        cliff_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,"
            "Lineitem name,Lineitem quantity,Lineitem price,Lineitem discount,HSN\n"
            "#CLIFF,2026-12-05 12:00:00 +0530,paid,fulfilled,MH,2549.15,0.00,0.00,"
            "388.85,2549.15,Razorpay,INR,Cotton Tee,1,2999.00,449.85,610910\n"
        )
        cliff_order = parse_shopify_orders(cliff_csv)[0]
        cliff_ex = _audit_shopify_order_tax(cliff_order, None)
        self.assertEqual([e.code for e in cliff_ex], ["TAX_RATE_MISMATCH"])
        self.assertEqual(cliff_ex[0].metadata["direction"], "over_collected")
        self.assertEqual(cliff_ex[0].metadata["expected_tax"], "121.39")
        self.assertEqual(cliff_ex[0].metadata["collected_tax"], "388.85")
        self.assertIn("Sec 76", cliff_ex[0].metadata["legal_note"])

        # Already-net Lineitem price alongside Discount Amount must NOT double-subtract.
        net_line_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,"
            "Lineitem name,Lineitem quantity,Lineitem price,HSN\n"
            "#NETLINE,2026-12-05 12:00:00 +0530,paid,fulfilled,MH,2549.15,0.00,449.85,"
            "121.39,2549.15,Razorpay,INR,Cotton Tee,1,2549.15,610910\n"
        )
        net_line_order = parse_shopify_orders(net_line_csv)[0]
        self.assertEqual(_audit_shopify_order_tax(net_line_order, None), [])

        # Gross Lineitem price with order-level Discount Amount still catches Coupon Cliff.
        gross_cliff_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,"
            "Lineitem name,Lineitem quantity,Lineitem price,HSN\n"
            "#GRSSCLIFF,2026-12-05 12:00:00 +0530,paid,fulfilled,MH,2999.00,0.00,449.85,"
            "388.85,2549.15,Razorpay,INR,Cotton Tee,1,2999.00,610910\n"
        )
        gross_cliff_order = parse_shopify_orders(gross_cliff_csv)[0]
        gross_cliff_ex = _audit_shopify_order_tax(gross_cliff_order, None)
        self.assertEqual([e.code for e in gross_cliff_ex], ["TAX_RATE_MISMATCH"])
        self.assertEqual(gross_cliff_ex[0].metadata["direction"], "over_collected")
        self.assertEqual(gross_cliff_ex[0].metadata["expected_tax"], "121.39")

        # Under-tax: 5% collected on 18% perfume (330300).
        perfume_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,"
            "Lineitem name,Lineitem quantity,Lineitem price,HSN\n"
            "#PRF,2026-12-05 12:00:00 +0530,paid,fulfilled,MH,1000.00,0.00,0.00,"
            "47.62,1000.00,Razorpay,INR,Perfume,1,1000.00,330300\n"
        )
        perfume_order = parse_shopify_orders(perfume_csv)[0]
        perfume_ex = _audit_shopify_order_tax(perfume_order, None)
        self.assertEqual([e.code for e in perfume_ex], ["TAX_RATE_MISMATCH"])
        self.assertEqual(perfume_ex[0].metadata["direction"], "under_collected")
        self.assertEqual(perfume_ex[0].metadata["expected_tax"], "152.54")
        self.assertEqual(perfume_ex[0].amount_diff, Decimal("104.92"))

        # Pre-Sept-22-2025 effective-date apparel rate: 12% applies above Rs 1,000 pre-tax.
        pre_gst2_clean_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,"
            "Lineitem name,Lineitem quantity,Lineitem price,HSN\n"
            "#PRE1,2025-09-01,paid,fulfilled,MH,2000.00,0.00,0.00,"
            "214.29,2000.00,Razorpay,INR,Cotton Tee,1,2000.00,610910\n"
        )
        pre_clean = parse_shopify_orders(pre_gst2_clean_csv)[0]
        self.assertEqual(pre_clean.order_date, date(2025, 9, 1))
        self.assertEqual(_audit_shopify_order_tax(pre_clean, None), [])

        pre_gst2_wrong_csv = pre_gst2_clean_csv.replace(
            "#PRE1,2025-09-01,paid,fulfilled,MH,2000.00,0.00,0.00,214.29,2000.00",
            "#PRE2,2025-09-01,paid,fulfilled,MH,2000.00,0.00,0.00,94.34,2000.00",
        )
        pre_wrong = parse_shopify_orders(pre_gst2_wrong_csv)[0]
        pre_wrong_ex = _audit_shopify_order_tax(pre_wrong, None)
        self.assertEqual([e.code for e in pre_wrong_ex], ["TAX_RATE_MISMATCH"])
        self.assertEqual(pre_wrong_ex[0].metadata["expected_tax"], "214.29")
        self.assertEqual(pre_wrong_ex[0].metadata["direction"], "under_collected")

        # SKU override resolves HSN for a line without an HSN column.
        override_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,"
            "Lineitem name,Lineitem quantity,Lineitem price,Lineitem sku\n"
            "#OVR,2026-12-05 12:00:00 +0530,paid,fulfilled,MH,1000.00,0.00,0.00,"
            "152.54,1000.00,Razorpay,INR,Body Mist,1,1000.00,PERF-1\n"
        )
        override_order = parse_shopify_orders(override_csv)[0]
        overrides = {
            "PERF-1": SKUHsnOverrideRecord(
                override_id="ovr-1",
                sku="PERF-1",
                hsn_code="330300",
                effective_from=date(2025, 1, 1),
            )
        }
        self.assertEqual(_audit_shopify_order_tax(override_order, overrides), [])
        # Without the override the unannotated taxable order is not silently mismatched.
        self.assertEqual(_audit_shopify_order_tax(override_order, None), [])

        # Clean matching HSN order reconciles to AUTO_VERIFIED.
        clean_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,"
            "Lineitem name,Lineitem quantity,Lineitem price,HSN\n"
            "#CLEAN,2026-12-05 12:00:00 +0530,paid,fulfilled,MH,1000.00,0.00,0.00,"
            "50.00,1050.00,Razorpay,INR,Cotton Tee,1,1000.00,610910\n"
        )
        clean_sr = (
            "Channel Order ID,AWB Code,Status,Payment Mode,Order Total,Forward Freight\n"
            "#CLEAN,AWB_CLEAN,Delivered,Prepaid,1050.00,0.00\n"
        )
        clean_rzp = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at\n"
            "pay_clean,#CLEAN,payment,1050.00,21.00,3.78,1025.22,0.00,UTR_CLEAN,2026-12-07\n"
        )
        clean_summary = reconcile_d2c_sales(
            parse_shopify_orders(clean_csv),
            parse_shiprocket_csv(clean_sr),
            parse_razorpay_settlement_csv(clean_rzp),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        self.assertEqual(clean_summary.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self._assert_balanced(clean_summary)

    # ------------------------------------------------------------------
    # 6. Partial refunds / partially_refunded -> partial Sec 34 CN
    # ------------------------------------------------------------------
    def test_partial_return_exact_sec34_credit_note_g5(self) -> None:
        partial_shop = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,"
            "Lineitem name,Lineitem quantity,Lineitem price\n"
            "#4001,2026-12-05 12:00:00 +0530,partially_refunded,fulfilled,MH,"
            "3000.00,0.00,0.00,142.86,3000.00,Razorpay,INR,Shirt A,3,1000.00\n"
        )
        partial_sr = (
            "Channel Order ID,AWB Code,Courier Company,Status,Payment Method,Order Total,"
            "COD Payable Amount,Remitted Amount,UTR,Remittance Date,Freight Charges,"
            "RTO Charges,Weight Discrepancy,Shipped Date,RTO Delivered Date\n"
            "#4001,AWB4001,Delhivery,Delivered,Prepaid,3000.00,0.00,0.00,,,"
            "60.00,0.00,0.00,2026-12-06,\n"
        )
        partial_rzp = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at\n"
            "pay_4001,#4001,payment,3000.00,60.00,10.80,2929.20,0.00,UTR4001P,2026-12-07\n"
            "rfnd_4001,#4001,refund,1000.00,0.00,0.00,0.00,1000.00,UTR4001R,2026-12-12\n"
        )
        summary = reconcile_d2c_sales(
            parse_shopify_orders(partial_shop),
            parse_shiprocket_csv(partial_sr),
            parse_razorpay_settlement_csv(partial_rzp),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(len(summary.credit_notes), 1)
        cn = summary.credit_notes[0]
        self.assertEqual(cn.total_value, Decimal("1000.00"))
        self.assertEqual(cn.taxable_value, Decimal("952.38"))
        self.assertEqual(cn.cgst, Decimal("23.81"))
        self.assertEqual(cn.sgst, Decimal("23.81"))
        self.assertEqual(cn.igst, ZERO)
        self.assertEqual(cn.supply_type, TaxSupplyType.INTRA_STATE)
        self.assertEqual(cn.credit_note_no, "CN-2627-12-0001")
        self.assertIn("Section 34", cn.reason)
        self.assertEqual(summary.rto_credit_notes_total, Decimal("1000.00"))
        self.assertEqual(summary.net_gst_sales_total, Decimal("2000.00"))
        tb = self._tb_map(summary)
        self.assertEqual(tb.get("Customer_Refund_Payable", (ZERO, ZERO)), (ZERO, ZERO))
        self._assert_balanced(summary)

    def test_partial_return_odd_paise_pending_unknown_and_invalid_refund(self) -> None:
        # Odd-paise intra-state partial refund preserves exact CGST == SGST.
        odd_shop = (
            "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,"
            "Subtotal,Shipping,Discount Amount,Taxes,Total,Refunded Amount,"
            "Payment Method,Currency,Lineitem name,Lineitem quantity,Lineitem price\n"
            "#ODD1,2026-12-05 12:00:00 +0530,partially_refunded,fulfilled,MH,"
            "1000.00,0.00,0.00,47.62,1000.00,333.33,Razorpay,INR,Shirt O,1,1000.00\n"
        )
        odd_sr = (
            "Channel Order ID,AWB Code,Status,Payment Mode,Order Total,Forward Freight\n"
            "#ODD1,AWB_ODD1,Delivered,Prepaid,1000.00,0.00\n"
        )
        odd_rzp = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at\n"
            "pay_odd1,#ODD1,payment,1000.00,20.00,3.60,976.40,0.00,UTR_ODD1P,2026-12-07\n"
            "rfnd_odd1,#ODD1,refund,333.33,0.00,0.00,0.00,333.33,UTR_ODD1R,2026-12-12\n"
        )
        odd_summary = reconcile_d2c_sales(
            parse_shopify_orders(odd_shop),
            parse_shiprocket_csv(odd_sr),
            parse_razorpay_settlement_csv(odd_rzp),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        self.assertEqual(odd_summary.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(len(odd_summary.credit_notes), 1)
        odd_cn = odd_summary.credit_notes[0]
        self.assertEqual(odd_cn.cgst, odd_cn.sgst)
        self.assertEqual(
            odd_cn.taxable_value + odd_cn.cgst + odd_cn.sgst + odd_cn.igst,
            Decimal("333.33"),
        )
        self._assert_balanced(odd_summary)

        # Shopify Refunded Amount column without a Razorpay refund yet -> pending flag.
        pending_shop = odd_shop.replace(
            "#ODD1,2026-12-05 12:00:00 +0530,partially_refunded,fulfilled,MH,"
            "1000.00,0.00,0.00,47.62,1000.00,333.33",
            "#PEND1,2026-12-05 12:00:00 +0530,partially_refunded,fulfilled,MH,"
            "1000.00,0.00,0.00,47.62,1000.00,400.00",
        )
        pending_sr = odd_sr.replace("#ODD1", "#PEND1")
        pending_rzp = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at\n"
            "pay_pend1,#PEND1,payment,1000.00,20.00,3.60,976.40,0.00,UTR_PEND1P,2026-12-07\n"
        )
        pending_summary = reconcile_d2c_sales(
            parse_shopify_orders(pending_shop),
            parse_shiprocket_csv(pending_sr),
            parse_razorpay_settlement_csv(pending_rzp),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        self.assertEqual(pending_summary.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(len(pending_summary.credit_notes), 1)
        self.assertEqual(pending_summary.credit_notes[0].total_value, Decimal("400.00"))
        self.assertIn(
            "PREPAID_RTO_REFUND_PENDING",
            {e.code for e in pending_summary.exceptions},
        )
        self._assert_balanced(pending_summary)

        # partially_refunded with zero amount and no Razorpay refund -> unknown.
        unknown_shop = pending_shop.replace(
            "#PEND1,2026-12-05 12:00:00 +0530,partially_refunded,fulfilled,MH,"
            "1000.00,0.00,0.00,47.62,1000.00,400.00",
            "#UNK1,2026-12-05 12:00:00 +0530,partially_refunded,fulfilled,MH,"
            "1000.00,0.00,0.00,47.62,1000.00,0.00",
        )
        unknown_sr = pending_sr.replace("#PEND1", "#UNK1")
        unknown_rzp = pending_rzp.replace("#PEND1", "#UNK1").replace(
            "pay_pend1", "pay_unk1"
        )
        unknown_summary = reconcile_d2c_sales(
            parse_shopify_orders(unknown_shop),
            parse_shiprocket_csv(unknown_sr),
            parse_razorpay_settlement_csv(unknown_rzp),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        self.assertEqual(unknown_summary.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(len(unknown_summary.credit_notes), 0)
        self.assertIn(
            "PARTIAL_REFUND_AMOUNT_UNKNOWN",
            {e.code for e in unknown_summary.exceptions},
        )
        self._assert_balanced(unknown_summary)

        # Over-refund (> order total) -> HARD_INTEGRITY_BLOCK and no CN.
        over_shop = pending_shop.replace(
            "#PEND1,2026-12-05 12:00:00 +0530,partially_refunded,fulfilled,MH,"
            "1000.00,0.00,0.00,47.62,1000.00,400.00",
            "#OVR1,2026-12-05 12:00:00 +0530,partially_refunded,fulfilled,MH,"
            "1000.00,0.00,0.00,47.62,1000.00,1200.00",
        )
        over_sr = pending_sr.replace("#PEND1", "#OVR1")
        over_rzp = pending_rzp.replace("#PEND1", "#OVR1").replace(
            "pay_pend1", "pay_ovr1"
        )
        over_summary = reconcile_d2c_sales(
            parse_shopify_orders(over_shop),
            parse_shiprocket_csv(over_sr),
            parse_razorpay_settlement_csv(over_rzp),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        self.assertEqual(over_summary.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertEqual(len(over_summary.credit_notes), 0)
        over_ex = [
            e for e in over_summary.exceptions if e.code == "INVALID_PARTIAL_REFUND_AMOUNT"
        ]
        self.assertEqual(len(over_ex), 1)
        self.assertEqual(over_ex[0].severity, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertEqual(over_ex[0].bucket, TriageBucket.A)
        self._assert_balanced(over_summary)

        # Negative refunded amount guard.
        neg_shop = over_shop.replace("#OVR1", "#NEG1").replace("1200.00", "-100.00")
        neg_summary = reconcile_d2c_sales(
            parse_shopify_orders(neg_shop),
            parse_shiprocket_csv(pending_sr.replace("#PEND1", "#NEG1")),
            parse_razorpay_settlement_csv(
                pending_rzp.replace("#PEND1", "#NEG1").replace("pay_pend1", "pay_neg1")
            ),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        self.assertEqual(neg_summary.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn(
            "INVALID_PARTIAL_REFUND_AMOUNT",
            {e.code for e in neg_summary.exceptions},
        )


if __name__ == "__main__":
    unittest.main()
