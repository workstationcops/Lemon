"""Bills saved by an older Lemon get today's rules, with a safety copy and nothing lost."""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from checks.fixed_day import hold_december_2026
from checks.made_up_month import BRAND, BRAND_GSTIN, pages
from checks.recheck_saved_bills import main
from src.db.store import WorkspaceStore
from src.schema import (
    BrandProfileUpdateRequest,
    PurchaseBillDraft,
    SafeEndState,
    VendorMemoryUpsertRequest,
)
from src.ai.bill_extractor import extract_bill_fields_from_text

setUpModule = hold_december_2026

NEW_FACTS = ("autopilot", "fx_rule", "company_on_bill", "tampered", "held_by_founder")


class TestRecheck(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.books = Path(folder.name) / "lemon.db"
        store = WorkspaceStore(self.books)
        store.update_brand_profile(
            BrandProfileUpdateRequest(brand_name=BRAND, brand_gstin=BRAND_GSTIN, brand_state="MH")
        )
        self.ids: dict[str, str] = {}
        for page in pages():
            if page.name not in {"fabric.pdf", "fabric_credit_note.pdf", "trick.pdf", "rent.pdf"}:
                continue
            draft = extract_bill_fields_from_text(
                "\n".join(page.lines), filename=page.name, bill_id=page.name, brand_gstin=BRAND_GSTIN
            )
            store.save_purchase_bill(draft.model_copy(update={"founder_approved": True}))
            store.save_bill_document(
                bill_id=page.name,
                filename=page.name,
                mime_type="application/pdf",
                file_bytes=page.data,
            )
            self.ids[page.name] = draft.vendor_gstin
        for name, category in (("trick.pdf", "inventory_goods"), ("fabric_credit_note.pdf", "other_overhead")):
            store.upsert_vendor_memory(
                VendorMemoryUpsertRequest(
                    vendor_name=name, vendor_gstin=self.ids[name], expense_category=category
                ),
                source="learned",
                last_bill_id=name,
            )
        self._make_it_old()

    def _make_it_old(self) -> None:
        """Take out what an older Lemon did not know, and book the trick bill as it did."""
        with closing(sqlite3.connect(self.books)) as conn, conn:
            for bill_id, raw_draft, raw_result in conn.execute(
                "SELECT bill_id, draft_json, result_json FROM purchase_bills"
            ).fetchall():
                draft, result = json.loads(raw_draft), json.loads(raw_result)
                for name in NEW_FACTS:
                    draft.pop(name, None)
                draft["raw_excerpt"] = draft["raw_excerpt"].replace("PROMPT_INJECTION_SUSPECTED: ", "")[:60]
                if bill_id == "trick.pdf":
                    draft["confidence"] = "0.98"
                    result["safe_end_state"] = "auto_verified"
                conn.execute(
                    "UPDATE purchase_bills SET draft_json = ?, result_json = ?, safe_end_state = ? "
                    "WHERE bill_id = ?",
                    (json.dumps(draft), json.dumps(result), result["safe_end_state"], bill_id),
                )

    def _run(self, *options: str) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--books", str(self.books), *options]), 0, out.getvalue())
        return out.getvalue()

    def _history(self) -> list[tuple[str, ...]]:
        with closing(sqlite3.connect(self.books)) as conn:
            return conn.execute("SELECT * FROM audit_events ORDER BY rowid").fetchall()

    def test_without_apply_the_books_stay_as_they_are(self) -> None:
        before = self.books.read_bytes()
        said = self._run()
        self.assertIn("would change", said)
        self.assertIn("booked -> stopped", said)
        self.assertEqual(self.books.read_bytes(), before)

    def test_apply_backs_up_changes_once_and_keeps_the_history(self) -> None:
        history = self._history()
        said = self._run("--apply")
        self.assertIn("Safety copy:", said)
        self.assertEqual(len(list((self.books.parent / "backups").glob("*before_recheck*"))), 1)
        store = WorkspaceStore(self.books)
        ws = store.get_workspace_state()
        states = {
            bill.bill_id: bill.result.safe_end_state
            for bill in (*ws.pending_bills, *ws.verified_bills)
        }
        self.assertIs(states.pop("trick.pdf"), SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertEqual(set(states.values()), {SafeEndState.AUTO_VERIFIED})
        self.assertEqual(store.list_vendor_memory(), [])
        self.assertTrue(ws.books_balanced)
        self.assertEqual(self._history()[: len(history)], history)
        self.assertIn("- nothing", self._run())

    def test_your_own_approvals_stay(self) -> None:
        self._run("--apply")
        drafts: list[PurchaseBillDraft] = WorkspaceStore(self.books).get_saved_drafts()
        self.assertTrue(all(draft.founder_approved for draft in drafts))


if __name__ == "__main__":
    unittest.main()
