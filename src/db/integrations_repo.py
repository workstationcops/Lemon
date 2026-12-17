"""Lemon D2C OS SQLite repository: Chat, Gmail sync, and browser session integration repository.

Pure deterministic stdlib sqlite3 persistence: zero AI imports and exact Decimal only.
"""

from __future__ import annotations

import json

from decimal import Decimal

from src.db.base import ZERO, _new_id, _now_iso
from src.db.base import DatabaseCore
from src.engine.gst import _q
from src.schemas import BrowserSessionState, ChatCitation, ChatMessageRecord


class IntegrationsRepository:

    """Chat, Gmail sync, and browser session integration repository."""



    def __init__(self, db: DatabaseCore) -> None:
        self._db = db



    def append_chat_exchange(
        self,
        user_text: str,
        assistant_text: str,
        *,
        mode: str = "deterministic_grounded",
        citations: tuple[ChatCitation, ...] = (),
        ai_cost_inr: Decimal = ZERO,
        company_id: str | None = None,
    ) -> tuple[ChatMessageRecord, ChatMessageRecord]:
        now = _now_iso()
        citations_json = json.dumps([c.model_dump(mode="json") for c in citations])
        cost_str = str(_q(ai_cost_inr))
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            u_seq = self._db._next_seq(conn, "chat_messages", "seq_order")
            u_id = _new_id("msg")
            conn.execute(
                """
                INSERT INTO chat_messages (
                    msg_id, seq_order, company_id, role, content, mode, citations_json, ai_cost_inr, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (u_id, u_seq, cid, "user", user_text, "founder", "[]", "0.00", now),
            )
            a_seq = u_seq + 1
            a_id = _new_id("msg")
            conn.execute(
                """
                INSERT INTO chat_messages (
                    msg_id, seq_order, company_id, role, content, mode, citations_json, ai_cost_inr, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (a_id, a_seq, cid, "assistant", assistant_text, mode, citations_json, cost_str, now),
            )
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="chat",
                entity_id=a_id,
                action="chat_asked",
                actor="founder",
                detail=f"Founder asked: {user_text[:100]}",
                created_at=now,
            )
        user_msg = ChatMessageRecord(
            msg_id=u_id,
            role="user",
            content=user_text,
            mode="founder",
            citations=(),
            ai_cost_inr=ZERO,
            created_at=now,
        )
        asst_msg = ChatMessageRecord(
            msg_id=a_id,
            role="assistant",
            content=assistant_text,
            mode=mode,
            citations=citations,
            ai_cost_inr=_q(ai_cost_inr),
            created_at=now,
        )
        return user_msg, asst_msg



    def is_gmail_attachment_synced(
        self,
        gmail_message_id: str,
        gmail_attachment_id: str,
        *,
        account_id: str = "",
        company_id: str | None = None,
    ) -> str | None:
        """Return existing bill_id if this Gmail message+attachment was already imported."""
        acct = account_id.strip()
        sync_key = (
            f"{acct}:{gmail_message_id.strip()}:{gmail_attachment_id.strip()}"
            if acct
            else f"{gmail_message_id.strip()}:{gmail_attachment_id.strip()}"
        )
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            row = conn.execute(
                "SELECT bill_id FROM gmail_synced_attachments WHERE sync_key = ? AND company_id = ?",
                (sync_key, cid),
            ).fetchone()
            return str(row["bill_id"]) if row is not None else None



    def is_gmail_message_filename_synced(
        self,
        gmail_message_id: str,
        filename: str,
        *,
        account_id: str = "",
        company_id: str | None = None,
    ) -> str | None:
        """Return existing bill_id if this Gmail message+filename was already processed (survives rotating attachmentIds)."""
        msg_id = gmail_message_id.strip()
        clean_fn = filename.strip().lower()
        if not msg_id or not clean_fn:
            return None
        acct = account_id.strip()
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            if acct:
                row = conn.execute(
                    """
                    SELECT bill_id FROM gmail_synced_attachments
                    WHERE company_id = ? AND gmail_message_id = ? AND LOWER(filename) = ? AND sync_key LIKE ?
                    LIMIT 1
                    """,
                    (cid, msg_id, clean_fn, f"{acct}:%"),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT bill_id FROM gmail_synced_attachments
                    WHERE company_id = ? AND gmail_message_id = ? AND LOWER(filename) = ?
                    LIMIT 1
                    """,
                    (cid, msg_id, clean_fn),
                ).fetchone()
            return str(row["bill_id"]) if row is not None else None



    def record_gmail_synced_attachment(
        self,
        *,
        gmail_message_id: str,
        gmail_attachment_id: str,
        sender: str,
        subject: str,
        filename: str,
        bill_id: str,
        account_id: str = "",
        company_id: str | None = None,
        actor: str = "gmail_connector",
    ) -> None:
        """Record an imported Gmail attachment so re-syncing never creates duplicate bills."""
        now = _now_iso()
        acct = account_id.strip()
        sync_key = (
            f"{acct}:{gmail_message_id.strip()}:{gmail_attachment_id.strip()}"
            if acct
            else f"{gmail_message_id.strip()}:{gmail_attachment_id.strip()}"
        )
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            conn.execute(
                """
                INSERT OR IGNORE INTO gmail_synced_attachments (
                    sync_key, company_id, gmail_message_id, gmail_attachment_id,
                    sender, subject, filename, bill_id, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sync_key,
                    cid,
                    gmail_message_id.strip(),
                    gmail_attachment_id.strip(),
                    sender.strip(),
                    subject.strip(),
                    filename.strip(),
                    bill_id.strip(),
                    now,
                ),
            )
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="gmail_sync",
                entity_id=bill_id.strip(),
                action="invoice_imported",
                actor=actor,
                detail=f"Imported Gmail attachment '{filename.strip()}' from {sender.strip()} into {bill_id.strip()}.",
                created_at=now,
            )



    def get_gmail_sync_stats(self, *, company_id: str | None = None) -> tuple[int, str]:
        """Return (total_synced_attachments, latest_synced_at_iso)."""
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MAX(synced_at), '') AS last_ts FROM gmail_synced_attachments WHERE company_id = ?",
                (cid,),
            ).fetchone()
            if row is None:
                return 0, ""
            return int(row["cnt"]), str(row["last_ts"])



    def save_browser_session(
        self,
        state: BrowserSessionState,
        *,
        company_id: str | None = None,
        action: str = "session_updated",
        actor: str = "founder",
    ) -> BrowserSessionState:
        """Persist Guided Browser Co-Pilot session state and log an audit trail event."""
        now = _now_iso()
        created = state.created_at or now
        updated = state.updated_at or now
        stored = state.model_copy(update={"created_at": created, "updated_at": updated})
        with self._db._write_tx() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            conn.execute(
                """
                INSERT INTO browser_sessions (
                    session_id, company_id, portal_type, session_status, safe_end_state,
                    state_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    company_id = excluded.company_id,
                    session_status = excluded.session_status,
                    safe_end_state = excluded.safe_end_state,
                    state_json = excluded.state_json,
                    updated_at = excluded.updated_at
                """,
                (
                    stored.session_id,
                    cid,
                    stored.portal_type.value,
                    stored.session_status,
                    stored.safe_end_state.value,
                    stored.model_dump_json(),
                    created,
                    updated,
                ),
            )
            self._db._insert_audit(
                conn,
                company_id=cid,
                entity_type="browser_copilot",
                entity_id=stored.session_id,
                action=action,
                actor=actor,
                detail=(
                    f"{stored.portal_title} ({stored.session_status}): "
                    f"{stored.plain_english_summary[:180]}"
                ),
                created_at=updated,
            )
        return stored



    def get_browser_session(
        self,
        session_id: str,
        *,
        company_id: str | None = None,
    ) -> BrowserSessionState | None:
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            row = conn.execute(
                "SELECT state_json FROM browser_sessions WHERE session_id = ? AND company_id = ?",
                (session_id.strip(), cid),
            ).fetchone()
            if row is None:
                return None
            return BrowserSessionState.model_validate_json(str(row["state_json"]))



    def list_browser_sessions(
        self,
        limit: int = 15,
        *,
        company_id: str | None = None,
    ) -> list[BrowserSessionState]:
        with self._db._connect() as conn:
            cid = self._db._resolve_company_id(conn, company_id)
            rows = conn.execute(
                "SELECT state_json FROM browser_sessions WHERE company_id = ? ORDER BY updated_at DESC LIMIT ?",
                (cid, max(1, min(int(limit), 50))),
            ).fetchall()
            return [BrowserSessionState.model_validate_json(str(r["state_json"])) for r in rows]
