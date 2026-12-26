"""Each company's automation rules, saved bill readings and the last product tax check."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from src.db.base import DatabaseCore, _now_iso, read_saved
from src.schemas import AutonomyMode, BrandProfile, FxRule, PurchaseBillDraft

# Change this when a reader gets better, so bills added again are read again.
READER_VERSION = "2026-12"


class AutomationRepository:
    def __init__(self, db: DatabaseCore) -> None:
        self._db = db

    def set_company_rules(
        self,
        *,
        autonomy_mode: AutonomyMode | None = None,
        fx_rule: FxRule | None = None,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> BrandProfile:
        """Save the choice for bills added from now on. Bills already in the books stay."""
        now = _now_iso()
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            old = self._db._read_brand_profile(conn, company_id=cid)
            mode = autonomy_mode or old.autonomy_mode
            rate = fx_rule or old.fx_rule
            conn.execute(
                """
                INSERT INTO company_rules (company_id, autonomy_mode, fx_rule, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(company_id) DO UPDATE SET
                    autonomy_mode = excluded.autonomy_mode,
                    fx_rule = excluded.fx_rule,
                    updated_at = excluded.updated_at
                """,
                (cid, mode.value, rate.value, now),
            )
            if (mode, rate) != (old.autonomy_mode, old.fx_rule):
                how = (
                    "Autopilot: clear bills are booked without asking"
                    if mode is AutonomyMode.AUTOPILOT
                    else "Strict review: every unusual bill asks first"
                )
                which = "the official rate" if rate is FxRule.OFFICIAL else "the rate on the bill"
                self._db._insert_audit(
                    conn,
                    company_id=cid,
                    entity_type="company_rules",
                    entity_id=cid,
                    action="company_rules_changed",
                    actor=actor,
                    detail=f"{how}. Dollar bills use {which}.",
                    created_at=now,
                )
            return self._db._read_brand_profile(conn, company_id=cid)

    def find_reading(
        self, content_sha256: str, *, company_id: str | None = None
    ) -> tuple[PurchaseBillDraft, dict[str, Any]] | None:
        """What an earlier paid reading of exactly this file said, or None."""
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            row = conn.execute(
                """
                SELECT draft_json, screening_json FROM reading_cache
                WHERE company_id = ? AND content_sha256 = ? AND reader_version = ?
                """,
                (cid, content_sha256, READER_VERSION),
            ).fetchone()
        if row is None:
            return None
        draft = read_saved(PurchaseBillDraft, str(row["draft_json"]), "a saved bill reading")
        return draft, json.loads(str(row["screening_json"]))

    def save_reading(
        self,
        content_sha256: str,
        draft: PurchaseBillDraft,
        screening: dict[str, Any],
        *,
        cost_inr: Decimal,
        company_id: str | None = None,
    ) -> None:
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            conn.execute(
                """
                INSERT OR REPLACE INTO reading_cache (
                    company_id, content_sha256, reader_version, draft_json, screening_json,
                    cost_inr, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    content_sha256,
                    READER_VERSION,
                    draft.model_dump_json(),
                    json.dumps(screening, ensure_ascii=False),
                    str(cost_inr),
                    _now_iso(),
                ),
            )

    def save_catalog_check(
        self, filename: str, result: dict[str, Any], *, company_id: str | None = None
    ) -> None:
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            conn.execute(
                """
                INSERT OR REPLACE INTO catalog_checks (company_id, filename, result_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (cid, filename, json.dumps(result, ensure_ascii=False), _now_iso()),
            )

    def last_catalog_check(self, *, company_id: str | None = None) -> dict[str, Any] | None:
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            row = conn.execute(
                "SELECT filename, result_json, created_at FROM catalog_checks WHERE company_id = ?",
                (cid,),
            ).fetchone()
        if row is None:
            return None
        return {
            "filename": str(row["filename"]),
            "checked_at": str(row["created_at"]),
            "result": json.loads(str(row["result_json"])),
        }
