"""Lemon D2C OS SQLite repository: Multi-company, GSTIN, and brand profile repository.

Pure deterministic stdlib sqlite3 persistence: zero AI imports and exact Decimal only.
"""

from __future__ import annotations


import sqlite3

from src.db.base import _new_uuid_id, _now_iso
from src.db.bills_repo import BillsRepository
from src.db.base import DatabaseCore
from src.db.migrations import DEFAULT_COMPANY_ID
from src.db.sample_company import has_any_books, is_sample_company
from src.db.workspace_repo import WorkspaceRepository
from src.engine.gst import VALID_STATE_CODES, _q, validate_gstin
from src.ingest.shopify_csv import normalize_state_code
from src.schemas import BrandProfile, BrandProfileUpdateRequest, CompanyCreateRequest, CompanyGSTINCreateRequest, CompanyGSTINRecord, CompanyRecord, WorkspaceStateResponse


class CompanyRepository:

    """Multi-company, GSTIN, and brand profile repository."""



    def __init__(
        self,
        db: DatabaseCore,
        bills: BillsRepository,
        workspace: WorkspaceRepository,
    ) -> None:
        self._db = db
        self._bills = bills
        self._workspace = workspace



    def get_brand_profile(self, *, company_id: str | None = None) -> BrandProfile:
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            return self._db._read_brand_profile(conn, company_id=cid)



    def get_active_company_id(self) -> str:
        with self._db._connect() as conn:
            return self._db._resolve_company_id(conn, None)



    def list_companies(self) -> list[CompanyRecord]:
        with self._db._connect() as conn:
            active_id = self._db._resolve_company_id(conn, None)
            rows = conn.execute(
                "SELECT * FROM companies ORDER BY CASE WHEN company_id = 'default' THEN 0 ELSE 1 END, created_at ASC"
            ).fetchall()
            return [
                self._db._row_to_company_record(row, active_company_id=active_id)
                for row in rows
            ]



    def get_company(self, company_id: str) -> CompanyRecord | None:
        cid = company_id.strip()
        if not cid:
            return None
        with self._db._connect() as conn:
            active_id = self._db._resolve_company_id(conn, None)
            row = conn.execute(
                "SELECT * FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            if row is None:
                return None
            return self._db._row_to_company_record(row, active_company_id=active_id)



    def set_active_company_id(
        self,
        company_id: str,
        *,
        actor: str = "founder",
    ) -> CompanyRecord:
        cid = company_id.strip()
        if not cid:
            raise ValueError("Company ID cannot be blank.")
        now = _now_iso()
        with self._db._write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Company '{cid}' was not found.")
            conn.execute(
                """
                INSERT INTO workspace_meta (meta_key, meta_value) VALUES ('active_company_id', ?)
                ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
                """,
                (cid,),
            )
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="company",
                entity_id=cid,
                action="company_activated",
                actor=actor,
                detail=f"Switched active workspace company to {row['brand_name']} ({cid}).",
                created_at=now,
            )
            return self._db._row_to_company_record(row, active_company_id=cid)



    def create_company(
        self,
        req: CompanyCreateRequest,
        *,
        actor: str = "founder",
    ) -> CompanyRecord:
        clean_name = req.brand_name.strip()
        if not clean_name:
            raise ValueError("Company brand name cannot be blank.")
        norm_state = normalize_state_code(req.state_code)
        if norm_state not in VALID_STATE_CODES:
            raise ValueError(f"State '{req.state_code}' is not a valid Indian GST state code.")
        norm_gstin = req.gstin.strip().upper()
        if norm_gstin:
            g_res = validate_gstin(norm_gstin)
            if not g_res.valid:
                raise ValueError(f"GSTIN '{norm_gstin}' is invalid: {g_res.error}")
            if g_res.state_code and g_res.state_code != norm_state:
                raise ValueError(
                    f"GSTIN state prefix '{g_res.state_code}' does not match state '{norm_state}'."
                )

        cid = req.company_id.strip() or _new_uuid_id("comp")
        now = _now_iso()
        with self._db._write_tx() as conn:
            existing = conn.execute(
                "SELECT company_id FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            if existing is not None:
                raise ValueError(f"Company '{cid}' already exists.")

            conn.execute(
                """
                INSERT INTO companies (
                    company_id, brand_name, gstin, state_code, entity_type,
                    prior_fy_turnover_inr, fy_start_month, is_active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    cid,
                    clean_name,
                    norm_gstin,
                    norm_state,
                    req.entity_type.value,
                    str(_q(req.prior_fy_turnover_inr)),
                    int(req.fy_start_month),
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO brand_profile (
                    brand_id, brand_name, brand_gstin, brand_state,
                    entity_type, prior_fy_turnover_inr, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    clean_name,
                    norm_gstin,
                    norm_state,
                    req.entity_type.value,
                    str(_q(req.prior_fy_turnover_inr)),
                    now,
                ),
            )
            if norm_gstin:
                conn.execute(
                    """
                    INSERT INTO company_gstins (
                        gstin_id, company_id, gstin, state_code, label, is_primary, created_at
                    ) VALUES (?, ?, ?, ?, 'Primary', 1, ?)
                    """,
                    (_new_uuid_id("gstin"), cid, norm_gstin, norm_state, now),
                )
            self._db._set_sample_mode(conn, False, company_id=cid)
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="company",
                entity_id=cid,
                action="company_created",
                actor=actor,
                detail=(
                    f"Created company {clean_name} ({norm_state}, GSTIN {norm_gstin or 'Unregistered'})."
                ),
                created_at=now,
            )
            active_id = self._db._resolve_company_id(conn, None)
            row = conn.execute(
                "SELECT * FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            if row is None:
                raise RuntimeError(f"Created company row '{cid}' was not found.")
            return self._db._row_to_company_record(row, active_company_id=active_id)



    def add_company_gstin(
        self,
        company_id: str,
        req: CompanyGSTINCreateRequest,
        *,
        actor: str = "founder",
    ) -> CompanyGSTINRecord:
        norm_gstin = req.gstin.strip().upper()
        g_res = validate_gstin(norm_gstin)
        if not g_res.valid:
            raise ValueError(f"GSTIN '{norm_gstin}' is invalid: {g_res.error}")

        inferred_state = g_res.state_code
        norm_state = normalize_state_code(req.state_code) if req.state_code.strip() else inferred_state
        if norm_state not in VALID_STATE_CODES:
            raise ValueError(f"State '{req.state_code}' is not a valid Indian state code.")
        if inferred_state and norm_state != inferred_state:
            raise ValueError(
                f"GSTIN state prefix '{inferred_state}' does not match state '{norm_state}'."
            )

        now = _now_iso()
        gid = _new_uuid_id("gstin")
        label = req.label.strip() or f"{norm_state} Branch"
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            if is_sample_company(conn, cid):
                raise ValueError(
                    "The sample company keeps its demo GSTIN. Switch to your own business to add GST numbers."
                )
            dup = conn.execute(
                "SELECT gstin_id FROM company_gstins WHERE company_id = ? AND gstin = ?",
                (cid, norm_gstin),
            ).fetchone()
            if dup is not None:
                raise ValueError(
                    f"GSTIN '{norm_gstin}' is already registered under company '{cid}'."
                )
            comp_row = conn.execute(
                "SELECT gstin, state_code FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            original_gstin = (
                str(comp_row["gstin"]).strip().upper()
                if comp_row is not None and comp_row["gstin"]
                else ""
            )
            if original_gstin and original_gstin != norm_gstin:
                original_valid = validate_gstin(original_gstin).valid
                original_row = conn.execute(
                    "SELECT gstin_id FROM company_gstins WHERE company_id = ? AND gstin = ?",
                    (cid, original_gstin),
                ).fetchone()
                if original_valid and original_row is None:
                    original_state = (
                        str(comp_row["state_code"]).strip()
                        if comp_row is not None and comp_row["state_code"]
                        else ""
                    ) or (validate_gstin(original_gstin).state_code or norm_state)
                    conn.execute(
                        """
                        INSERT INTO company_gstins (
                            gstin_id, company_id, gstin, state_code, label, is_primary, created_at
                        ) VALUES (?, ?, ?, ?, 'Primary', ?, ?)
                        """,
                        (
                            _new_uuid_id("gstin"),
                            cid,
                            original_gstin,
                            original_state,
                            0 if req.is_primary else 1,
                            now,
                        ),
                    )
            if req.is_primary:
                conn.execute(
                    "UPDATE company_gstins SET is_primary = 0 WHERE company_id = ?",
                    (cid,),
                )
                conn.execute(
                    "UPDATE companies SET gstin = ?, state_code = ?, updated_at = ? WHERE company_id = ?",
                    (norm_gstin, norm_state, now, cid),
                )
                conn.execute(
                    "UPDATE brand_profile SET brand_gstin = ?, brand_state = ?, updated_at = ? WHERE brand_id = ?",
                    (norm_gstin, norm_state, now, cid),
                )
            conn.execute(
                """
                INSERT INTO company_gstins (
                    gstin_id, company_id, gstin, state_code, label, is_primary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (gid, cid, norm_gstin, norm_state, label, 1 if req.is_primary else 0, now),
            )
            if req.is_primary:
                profile = self._db._read_brand_profile(conn, company_id=cid)
                drafts = self._bills.reconcile_and_sync_bills(
                    conn, company_id=cid, profile=profile, now=now
                )
                self._bills.refresh_latest_gstr2b_if_present(
                    conn, company_id=cid, profile=profile, drafts=drafts
                )
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="company_gstin",
                entity_id=gid,
                action="gstin_added",
                actor=actor,
                detail=f"Added GSTIN {norm_gstin} ({norm_state}, {label}) to company {cid}.",
                created_at=now,
            )
            return CompanyGSTINRecord(
                gstin_id=gid,
                company_id=cid,
                gstin=norm_gstin,
                state_code=norm_state,
                label=label,
                is_primary=req.is_primary,
                created_at=now,
            )



    def set_primary_company_gstin(
        self,
        company_id: str,
        gstin_id: str,
        *,
        actor: str = "founder",
    ) -> CompanyGSTINRecord:
        """Set an existing state GSTIN as primary and sync company/brand profile state."""
        now = _now_iso()
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            if is_sample_company(conn, cid):
                raise ValueError(
                    "The sample company keeps its demo GSTIN. Switch to your own business to change GST numbers."
                )
            row = conn.execute(
                "SELECT * FROM company_gstins WHERE company_id = ? AND gstin_id = ?",
                (cid, gstin_id),
            ).fetchone()
            if row is None:
                raise ValueError(f"GSTIN '{gstin_id}' was not found for company '{cid}'.")
            conn.execute(
                "UPDATE company_gstins SET is_primary = 0 WHERE company_id = ?",
                (cid,),
            )
            conn.execute(
                "UPDATE company_gstins SET is_primary = 1 WHERE company_id = ? AND gstin_id = ?",
                (cid, gstin_id),
            )
            conn.execute(
                "UPDATE companies SET gstin = ?, state_code = ?, updated_at = ? WHERE company_id = ?",
                (str(row["gstin"]), str(row["state_code"]), now, cid),
            )
            conn.execute(
                "UPDATE brand_profile SET brand_gstin = ?, brand_state = ?, updated_at = ? WHERE brand_id = ?",
                (str(row["gstin"]), str(row["state_code"]), now, cid),
            )
            profile = self._db._read_brand_profile(conn, company_id=cid)
            drafts = self._bills.reconcile_and_sync_bills(
                conn, company_id=cid, profile=profile, now=now
            )
            self._bills.refresh_latest_gstr2b_if_present(
                conn, company_id=cid, profile=profile, drafts=drafts
            )
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="company_gstin",
                entity_id=gstin_id,
                action="gstin_activated",
                actor=actor,
                detail=(
                    f"Set GSTIN {row['gstin']} ({row['state_code']}, {row['label']}) "
                    f"as primary for company {cid}."
                ),
                created_at=now,
            )
            return CompanyGSTINRecord(
                gstin_id=str(row["gstin_id"]),
                company_id=str(row["company_id"]),
                gstin=str(row["gstin"]),
                state_code=str(row["state_code"]),
                label=str(row["label"]),
                is_primary=True,
                created_at=str(row["created_at"]),
            )



    def list_company_gstins(self, company_id: str | None = None) -> list[CompanyGSTINRecord]:
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows = conn.execute(
                """
                SELECT * FROM company_gstins
                WHERE company_id = ?
                ORDER BY is_primary DESC, created_at ASC
                """,
                (cid,),
            ).fetchall()
            return [
                CompanyGSTINRecord(
                    gstin_id=str(r["gstin_id"]),
                    company_id=str(r["company_id"]),
                    gstin=str(r["gstin"]),
                    state_code=str(r["state_code"]),
                    label=str(r["label"]),
                    is_primary=bool(r["is_primary"]),
                    created_at=str(r["created_at"]),
                )
                for r in rows
            ]



    def _apply_profile_update(
        self,
        conn: sqlite3.Connection,
        *,
        cid: str,
        clean_name: str,
        norm_gstin: str,
        norm_state: str,
        req: BrandProfileUpdateRequest,
        turnover_str: str,
        now: str,
        actor: str,
    ) -> BrandProfile:
        conn.execute(
            """
            UPDATE companies
            SET brand_name = ?, gstin = ?, state_code = ?,
                entity_type = ?, prior_fy_turnover_inr = ?, updated_at = ?
            WHERE company_id = ?
            """,
            (
                clean_name,
                norm_gstin,
                norm_state,
                req.entity_type.value,
                turnover_str,
                now,
                cid,
            ),
        )
        conn.execute(
            """
            INSERT INTO brand_profile (
                brand_id, brand_name, brand_gstin, brand_state,
                entity_type, prior_fy_turnover_inr, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(brand_id) DO UPDATE SET
                brand_name = excluded.brand_name,
                brand_gstin = excluded.brand_gstin,
                brand_state = excluded.brand_state,
                entity_type = excluded.entity_type,
                prior_fy_turnover_inr = excluded.prior_fy_turnover_inr,
                updated_at = excluded.updated_at
            """,
            (
                cid,
                clean_name,
                norm_gstin,
                norm_state,
                req.entity_type.value,
                turnover_str,
                now,
            ),
        )
        if norm_gstin:
            existing_gstin = conn.execute(
                "SELECT gstin_id FROM company_gstins WHERE company_id = ? AND gstin = ?",
                (cid, norm_gstin),
            ).fetchone()
            conn.execute(
                "UPDATE company_gstins SET is_primary = 0 WHERE company_id = ?",
                (cid,),
            )
            if existing_gstin is not None:
                conn.execute(
                    "UPDATE company_gstins SET is_primary = 1, state_code = ? WHERE gstin_id = ?",
                    (norm_state, str(existing_gstin["gstin_id"])),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO company_gstins (
                        gstin_id, company_id, gstin, state_code, label, is_primary, created_at
                    ) VALUES (?, ?, ?, ?, 'Primary', 1, ?)
                    """,
                    (_new_uuid_id("gstin"), cid, norm_gstin, norm_state, now),
                )

        profile = self._db._read_brand_profile(conn, company_id=cid)
        self._db._set_sample_mode(conn, False, company_id=cid)
        drafts = self._bills.reconcile_and_sync_bills(conn, company_id=cid, profile=profile, now=now)
        self._bills.refresh_latest_gstr2b_if_present(conn, company_id=cid, profile=profile, drafts=drafts)
        self._db._insert_audit(
            conn,
            company_id=cid,
            entity_type="brand_profile",
            entity_id=cid,
            action="profile_updated",
            actor=actor,
            detail=(
                f"Updated brand profile to {profile.brand_name} "
                f"({profile.brand_state}, GSTIN {profile.brand_gstin or 'Unregistered'})."
            ),
            created_at=now,
        )
        return profile

    def _activate_company_meta(self, conn: sqlite3.Connection, cid: str) -> None:
        conn.execute(
            """
            INSERT INTO workspace_meta (meta_key, meta_value) VALUES ('active_company_id', ?)
            ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
            """,
            (cid,),
        )

    def update_brand_profile(
        self,
        req: BrandProfileUpdateRequest,
        *,
        company_id: str | None = None,
        actor: str = "founder",
    ) -> WorkspaceStateResponse:
        norm_state = normalize_state_code(req.brand_state)
        if norm_state not in VALID_STATE_CODES:
            raise ValueError(
                f"Brand GST state '{req.brand_state}' is not a valid Indian state code."
            )
        norm_gstin = req.brand_gstin.strip().upper()
        if norm_gstin:
            g_res = validate_gstin(norm_gstin)
            if not g_res.valid:
                raise ValueError(f"Brand GSTIN '{norm_gstin}' is invalid: {g_res.error}")
            if g_res.state_code and g_res.state_code != norm_state:
                with self._db._connect() as check_conn:
                    check_cid = self._db._resolve_company_id(check_conn, company_id)
                    routing_from_sample = is_sample_company(check_conn, check_cid)
                if routing_from_sample:
                    norm_state = g_res.state_code
                else:
                    raise ValueError(
                        f"Brand GSTIN state prefix '{g_res.state_code}' does not match selected state '{norm_state}'."
                    )

        now = _now_iso()
        clean_name = req.brand_name.strip()
        turnover_str = str(_q(req.prior_fy_turnover_inr))
        resolved_cid = DEFAULT_COMPANY_ID
        notice = ""
        with self._db._write_tx() as conn:
            initial_cid = self._db._resolve_company_id(conn, company_id)
            if is_sample_company(conn, initial_cid):
                routed_cid = ""
                matched_existing = False
                if norm_gstin:
                    match = conn.execute(
                        """
                        SELECT c.company_id FROM companies c
                        WHERE c.is_sample = 0
                          AND (
                            UPPER(TRIM(c.gstin)) = ?
                            OR EXISTS (
                                SELECT 1 FROM company_gstins g
                                WHERE g.company_id = c.company_id
                                  AND UPPER(TRIM(g.gstin)) = ?
                            )
                          )
                        ORDER BY CASE WHEN c.company_id = 'default' THEN 0 ELSE 1 END,
                                 c.created_at ASC, c.company_id ASC
                        LIMIT 1
                        """,
                        (norm_gstin, norm_gstin),
                    ).fetchone()
                    if match is not None:
                        routed_cid = str(match["company_id"])
                        matched_existing = True
                        self._activate_company_meta(conn, routed_cid)
                        notice = (
                            "Your own business already uses this GST number, so Lemon opened it "
                            "unchanged and kept the sample brand separate."
                        )
                if not routed_cid:
                    candidates = conn.execute(
                        """
                        SELECT company_id, brand_name, gstin FROM companies
                        WHERE is_sample = 0
                        ORDER BY CASE WHEN company_id = 'default' THEN 0 ELSE 1 END,
                                 created_at ASC, company_id ASC
                        """
                    ).fetchall()
                    for row in candidates:
                        candidate = str(row["company_id"])
                        if str(row["brand_name"]).strip() or str(row["gstin"]).strip():
                            continue
                        gstin_count = conn.execute(
                            "SELECT COUNT(*) FROM company_gstins WHERE company_id = ?",
                            (candidate,),
                        ).fetchone()
                        if gstin_count is not None and int(gstin_count[0]) > 0:
                            continue
                        if has_any_books(conn, candidate):
                            continue
                        routed_cid = candidate
                        break
                if not routed_cid:
                    routed_cid = _new_uuid_id("company")
                    conn.execute(
                        """
                        INSERT INTO companies (
                            company_id, brand_name, gstin, state_code, entity_type,
                            prior_fy_turnover_inr, fy_start_month, is_active, is_sample,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 4, 1, 0, ?, ?)
                        """,
                        (
                            routed_cid,
                            clean_name,
                            norm_gstin,
                            norm_state,
                            req.entity_type.value,
                            turnover_str,
                            now,
                            now,
                        ),
                    )
                    notice = (
                        "Saved your business details in a new company of your own; "
                        "the sample brand stayed separate."
                    )
                elif not notice:
                    notice = (
                        "Saved your business details in your own company; "
                        "the sample brand stayed separate."
                    )
                if not matched_existing:
                    self._apply_profile_update(
                        conn,
                        cid=routed_cid,
                        clean_name=clean_name,
                        norm_gstin=norm_gstin,
                        norm_state=norm_state,
                        req=req,
                        turnover_str=turnover_str,
                        now=now,
                        actor=actor,
                    )
                self._activate_company_meta(conn, routed_cid)
                resolved_cid = routed_cid
            else:
                resolved_cid = initial_cid
                self._apply_profile_update(
                    conn,
                    cid=initial_cid,
                    clean_name=clean_name,
                    norm_gstin=norm_gstin,
                    norm_state=norm_state,
                    req=req,
                    turnover_str=turnover_str,
                    now=now,
                    actor=actor,
                )
        ws = self._workspace.get_workspace_state(company_id=resolved_cid)
        return ws.model_copy(update={"notice": notice}) if notice else ws
