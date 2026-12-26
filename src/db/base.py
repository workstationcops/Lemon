"""Lemon D2C OS SQLite repository: Shared SQLite core: constants, helpers, transactions, migrations, and audit primitives.

Pure deterministic stdlib sqlite3 persistence: zero AI imports and exact Decimal only.
"""

from __future__ import annotations

import logging
import json
import os
import sqlite3
import threading
import uuid

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from src.db.migrations import DEFAULT_COMPANY_ID, run_migrations
from src.engine.gst import _q
from src.paths import get_user_data_dir
from src.schemas import (
    AutonomyMode,
    BrandProfile,
    CompanyRecord,
    EntityType,
    FxRule,
    PurchaseBillDraft,
)

logger = logging.getLogger("lemon.db")


def _restrict_database_permissions(db_path: Path) -> None:
    """Best-effort private file/folder permissions for the local books database."""
    candidates = [
        db_path,
        Path(f"{db_path}-wal"),
        Path(f"{db_path}-shm"),
    ]
    for candidate in candidates:
        try:
            if candidate.exists():
                os.chmod(candidate, 0o600)
        except OSError as exc:
            logger.debug("chmod 0600 not supported: %s", type(exc).__name__)
    try:
        if not os.getenv("LEMON_DB_PATH", "").strip():
            data_dir = get_user_data_dir()
            try:
                same_folder = db_path.parent.resolve() == data_dir.resolve()
            except OSError:
                same_folder = db_path.parent == data_dir
            if same_folder and data_dir.exists():
                os.chmod(data_dir, 0o700)
    except OSError as exc:
        logger.debug("chmod 0700 not supported: %s", type(exc).__name__)


ZERO = Decimal("0.00")


RATE_PRECISION = Decimal("0.0001")


MAX_BACKUP_ZIP_BYTES = 200 * 1024 * 1024


def resolve_default_db_path() -> Path:
    """Resolve the default SQLite path (%LOCALAPPDATA%\\Lemon\\lemon.db or LEMON_DB_PATH)."""
    env_db = os.getenv("LEMON_DB_PATH", "").strip()
    if env_db:
        return Path(env_db).expanduser()
    return get_user_data_dir() / "lemon.db"


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class SavedDataUnreadableError(ValueError):
    """A saved entry cannot be read. A total without it would look complete and be wrong."""

    def __init__(self, what: str) -> None:
        super().__init__(
            f"One saved {what} cannot be read. Lemon stopped, because a total without it would "
            "be wrong. Restore your last backup in Setup."
        )


_SavedModel = TypeVar("_SavedModel", bound=BaseModel)


def read_saved(model: type[_SavedModel], raw: object, what: str) -> _SavedModel:
    """Read one saved entry, or stop with a plain message."""
    try:
        if isinstance(raw, str):
            return model.model_validate_json(raw)
        return model.model_validate(raw)
    except ValueError as exc:
        raise SavedDataUnreadableError(what) from exc


def read_saved_list(raw: str, what: str) -> list[Any]:
    """Read one saved JSON list, or stop with a plain message."""
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SavedDataUnreadableError(what) from exc
    if not isinstance(items, list):
        raise SavedDataUnreadableError(what)
    return items


def _new_uuid_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4()}"


def _stored_draft(draft_json: str, updated_at: str) -> PurchaseBillDraft:
    """Parse a stored draft and backfill received_on from its updated_at ISO date."""
    draft = PurchaseBillDraft.model_validate_json(draft_json)
    if draft.received_on is not None:
        return draft
    raw_updated = (updated_at or "").strip()
    if len(raw_updated) < 10:
        return draft
    try:
        received = date.fromisoformat(raw_updated[:10])
    except ValueError:
        return draft
    return draft.model_copy(update={"received_on": received})


# Notes in the history that leave every figure as it is.
_NOT_THE_BOOKS = (
    "browser_copilot",
    "ca_audit_pack",
    "ca_cs_handoff",
    "chat",
    "dir3_kyc",
    "einvoice_irn",
    "isd_gstr6",
    "marketplace_csv_import",
    "multichannel_recon",
    "roc_compliance",
    "workspace_backup",
)


class DatabaseCore:

    """Shared SQLite core: constants, helpers, transactions, migrations, and audit primitives."""



    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        _restrict_database_permissions(self.db_path)
        self._write_lock = threading.RLock()
        self.schema_version, self.last_migration_snapshot = run_migrations(self.db_path)
        _restrict_database_permissions(self.db_path)



    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=15000")
            _restrict_database_permissions(self.db_path)
            yield conn
        finally:
            _restrict_database_permissions(self.db_path)
            conn.close()



    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        """Serialize writers and wrap read-modify-write sequences in BEGIN IMMEDIATE."""
        with self._write_lock:
            conn = sqlite3.connect(str(self.db_path), timeout=30, isolation_level=None)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA busy_timeout=15000")
                conn.execute("BEGIN IMMEDIATE")
                _restrict_database_permissions(self.db_path)
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                _restrict_database_permissions(self.db_path)
                conn.close()



    def _next_seq(
        self,
        conn: sqlite3.Connection,
        table: str,
        col: str,
        *,
        company_id: str | None = None,
    ) -> int:
        pair = (table, col)
        if pair == ("purchase_bills", "sort_order"):
            scoped_sql = (
                "SELECT COALESCE(MAX(sort_order), 0) AS m FROM purchase_bills WHERE company_id = ?"
            )
            unscoped_sql = "SELECT COALESCE(MAX(sort_order), 0) AS m FROM purchase_bills"
        elif pair == ("chat_messages", "seq_order"):
            scoped_sql = (
                "SELECT COALESCE(MAX(seq_order), 0) AS m FROM chat_messages WHERE company_id = ?"
            )
            unscoped_sql = "SELECT COALESCE(MAX(seq_order), 0) AS m FROM chat_messages"
        elif pair == ("audit_events", "seq_order"):
            scoped_sql = (
                "SELECT COALESCE(MAX(seq_order), 0) AS m FROM audit_events WHERE company_id = ?"
            )
            unscoped_sql = "SELECT COALESCE(MAX(seq_order), 0) AS m FROM audit_events"
        else:
            raise ValueError(f"Unsupported sequence target: {table}.{col}")
        if company_id is not None:
            row = conn.execute(scoped_sql, (company_id,)).fetchone()
        else:
            row = conn.execute(unscoped_sql).fetchone()
        return int(row["m"]) + 1 if row is not None else 1



    def _resolve_company_id(
        self,
        conn: sqlite3.Connection,
        company_id: str | None = None,
    ) -> str:
        if company_id is not None and company_id.strip():
            cid = company_id.strip()
            exists = conn.execute(
                "SELECT company_id FROM companies WHERE company_id = ?",
                (cid,),
            ).fetchone()
            if exists is None:
                raise ValueError(f"Company '{cid}' was not found.")
            return cid

        meta_row = conn.execute(
            "SELECT meta_value FROM workspace_meta WHERE meta_key = ?",
            ("active_company_id",),
        ).fetchone()
        if meta_row is not None and str(meta_row["meta_value"]).strip():
            active = str(meta_row["meta_value"]).strip()
            exists = conn.execute(
                "SELECT company_id FROM companies WHERE company_id = ?",
                (active,),
            ).fetchone()
            if exists is not None:
                return active
        return DEFAULT_COMPANY_ID



    def _sample_meta_key(self, company_id: str) -> str:
        if company_id == DEFAULT_COMPANY_ID:
            return "sample_mode"
        return f"sample_mode:{company_id}"



    def _set_sample_mode(
        self,
        conn: sqlite3.Connection,
        is_sample: bool,
        *,
        company_id: str = DEFAULT_COMPANY_ID,
    ) -> None:
        conn.execute(
            """
            INSERT INTO workspace_meta (meta_key, meta_value) VALUES (?, ?)
            ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
            """,
            (self._sample_meta_key(company_id), "1" if is_sample else "0"),
        )



    def _is_sample_mode(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str = DEFAULT_COMPANY_ID,
    ) -> bool:
        row = conn.execute(
            "SELECT meta_value FROM workspace_meta WHERE meta_key = ?",
            (self._sample_meta_key(company_id),),
        ).fetchone()
        if row is not None:
            return str(row["meta_value"]) == "1"
        lifecycle = conn.execute(
            """
            SELECT action FROM audit_events
            WHERE company_id = ?
              AND action IN ('workspace_seeded', 'workspace_reset', 'profile_updated')
            ORDER BY seq_order DESC LIMIT 1
            """,
            (company_id,),
        ).fetchone()
        if lifecycle is None:
            return False
        return str(lifecycle["action"]) == "workspace_seeded"



    def books_version(self) -> str:
        """A mark that is new after every change of the books, so open screens know to refresh."""
        marks = ", ".join("?" for _ in _NOT_THE_BOOKS)
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT event_id FROM audit_events WHERE entity_type NOT IN ({marks}) "  # noqa: S608
                "ORDER BY rowid DESC LIMIT 1",
                _NOT_THE_BOOKS,
            ).fetchone()
        return str(row["event_id"]) if row is not None else ""

    def _insert_audit(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str = DEFAULT_COMPANY_ID,
        entity_type: str,
        entity_id: str,
        action: str,
        actor: str,
        detail: str,
        created_at: str | None = None,
    ) -> None:
        ts = created_at or _now_iso()
        seq = self._next_seq(conn, "audit_events", "seq_order")
        conn.execute(
            """
            INSERT INTO audit_events (
                event_id, seq_order, company_id, entity_type, entity_id,
                action, actor, detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _new_id("evt"),
                seq,
                company_id,
                entity_type,
                entity_id,
                action,
                actor,
                detail,
                ts,
            ),
        )



    def record_audit_event(
        self,
        *,
        entity_type: str,
        entity_id: str,
        action: str,
        actor: str = "founder",
        detail: str,
        company_id: str | None = None,
    ) -> None:
        """Append a standalone deterministic audit trail event to SQLite."""
        with self._write_tx() as conn:
            cid = self._resolve_company_id(conn, company_id)
            self._insert_audit(
                conn,
                company_id=cid,
                entity_type=entity_type,
                entity_id=entity_id,
                action=action,
                actor=actor,
                detail=detail,
            )



    def _row_to_company_record(
        self,
        row: sqlite3.Row,
        *,
        active_company_id: str,
    ) -> CompanyRecord:
        cid = str(row["company_id"])
        return CompanyRecord(
            company_id=cid,
            brand_name=str(row["brand_name"]),
            gstin=str(row["gstin"]),
            state_code=str(row["state_code"]),
            entity_type=EntityType(str(row["entity_type"])),
            prior_fy_turnover_inr=_q(Decimal(str(row["prior_fy_turnover_inr"]))),
            fy_start_month=int(row["fy_start_month"]),
            is_active=(cid == active_company_id),
            is_sample=bool(row["is_sample"]) if "is_sample" in row.keys() else False,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )



    def _read_company_fy_start(self, conn: sqlite3.Connection, company_id: str) -> int:
        row = conn.execute(
            "SELECT fy_start_month FROM companies WHERE company_id = ?",
            (company_id,),
        ).fetchone()
        return int(row["fy_start_month"]) if row is not None else 4



    def _read_brand_profile(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str = DEFAULT_COMPANY_ID,
    ) -> BrandProfile:
        comp_row = conn.execute(
            "SELECT * FROM companies WHERE company_id = ?",
            (company_id,),
        ).fetchone()
        rules_row = conn.execute(
            "SELECT autonomy_mode, fx_rule FROM company_rules WHERE company_id = ?",
            (company_id,),
        ).fetchone()
        rules: dict[str, Any] = (
            {
                "autonomy_mode": AutonomyMode(str(rules_row["autonomy_mode"])),
                "fx_rule": FxRule(str(rules_row["fx_rule"])),
            }
            if rules_row is not None
            else {}
        )
        if comp_row is not None:
            return BrandProfile(
                **rules,
                brand_id=str(comp_row["company_id"]),
                brand_name=str(comp_row["brand_name"]),
                brand_gstin=str(comp_row["gstin"]),
                brand_state=str(comp_row["state_code"]),
                entity_type=EntityType(str(comp_row["entity_type"])),
                prior_fy_turnover_inr=_q(Decimal(str(comp_row["prior_fy_turnover_inr"]))),
                updated_at=str(comp_row["updated_at"]),
            )
        row = conn.execute(
            "SELECT * FROM brand_profile WHERE brand_id = ?",
            (company_id,),
        ).fetchone()
        if row is None:
            return BrandProfile(brand_id=company_id, **rules)
        return BrandProfile(
            **rules,
            brand_id=str(row["brand_id"]),
            brand_name=str(row["brand_name"]),
            brand_gstin=str(row["brand_gstin"]),
            brand_state=str(row["brand_state"]),
            entity_type=EntityType(str(row["entity_type"])),
            prior_fy_turnover_inr=_q(Decimal(str(row["prior_fy_turnover_inr"]))),
            updated_at=str(row["updated_at"]),
        )



    def _load_drafts_with_meta(
        self,
        conn: sqlite3.Connection,
        *,
        company_id: str = DEFAULT_COMPANY_ID,
        return_period: str = "",
    ) -> list[tuple[int, PurchaseBillDraft, str, str, str, str]]:
        if return_period:
            rows = conn.execute(
                """
                SELECT sort_order, draft_json, updated_at, company_id, return_period, invoice_fy
                FROM purchase_bills
                WHERE company_id = ? AND return_period = ?
                ORDER BY sort_order ASC
                """,
                (company_id, return_period),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT sort_order, draft_json, updated_at, company_id, return_period, invoice_fy
                FROM purchase_bills
                WHERE company_id = ?
                ORDER BY sort_order ASC
                """,
                (company_id,),
            ).fetchall()
        out: list[tuple[int, PurchaseBillDraft, str, str, str, str]] = []
        for row in rows:
            draft = _stored_draft(str(row["draft_json"]), str(row["updated_at"]))
            out.append(
                (
                    int(row["sort_order"]),
                    draft,
                    str(row["updated_at"]),
                    str(row["company_id"]),
                    str(row["return_period"]),
                    str(row["invoice_fy"]),
                )
            )
        return out



    def _list_return_periods_conn(
        self,
        conn: sqlite3.Connection,
        company_id: str,
    ) -> list[str]:
        rows = conn.execute(
            """
            SELECT return_period FROM purchase_bills
            WHERE company_id = ? AND return_period != ''
            UNION
            SELECT return_period FROM sales_recon_runs
            WHERE company_id = ? AND return_period != ''
            UNION
            SELECT return_period FROM gstr2b_recon_runs
            WHERE company_id = ? AND return_period != ''
            UNION
            SELECT return_period FROM marketplace_sales_runs
            WHERE company_id = ? AND return_period != ''
            """,
            (company_id, company_id, company_id, company_id),
        ).fetchall()
        periods: list[str] = []
        for r in rows:
            val = str(r[0]).strip()
            if len(val) == 6 and val.isdigit():
                periods.append(val)
        periods.sort(key=lambda p: (int(p[2:]), int(p[:2])), reverse=True)
        return periods
