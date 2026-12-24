"""Domain FastAPI router: bills endpoints."""
from __future__ import annotations

import base64
import binascii
import hashlib
from collections.abc import Callable
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse


from src.ai.bill_decisions import (
    apply_tax_classification_to_draft,
    classify_draft_tax_with_decisions,
)
from src.ai.bill_extractor import extract_and_screen_purchase_bill, extract_purchase_bill
from src.ai.fx_rates import FxRateQuote, lookup_usd_inr_rate
from src.ai.gateway import AIGateway
from src.engine.gst import format_inr
from src.engine.purchase_bills import (
    reconcile_purchase_bill_batch,
    verify_and_book_purchase_bill,
)
from src.engine.vendor_memory import apply_vendor_memory_to_draft
from src.ingest.purchase_bills import (
    ALLOWED_UPLOAD_EXTS,
    ALLOWED_UPLOAD_MIMES,
    MAX_UPLOAD_BYTES,
    extract_text_from_pdf_bytes,
    infer_mime_type,
    inspect_pdf_bytes,
    load_sample_purchase_bill_texts,
)
from src.schema import (
    default_today_ist,
    GmailConnectRequest,
    GmailDisconnectResponse,
    GmailSignInCheckRequest,
    GmailSignInState,
    GmailSyncedItem,
    GmailSyncRequest,
    GmailSyncResponse,
    PurchaseBillBatchRequest,
    PurchaseBillDraft,
    PurchaseBillExtractRequest,
    PurchaseBillSource,
    PurchaseBillVerifyRequest,
    SafeEndState,
)
from src.schemas.bills import SUPPORTED_FOREIGN_CURRENCIES



from src.api.deps import (
    get_workspace_store,
    get_gmail_client,
    get_gmail_sign_in,
    get_imap_client,
    _safe_response,
)

from src.ai.imap_connector import LocalIMAPClient, plain_mail_error
from src.schema import (
    GmailAccountInfo,
    GmailConnectionStatus,
    IMAPSyncRequest,
    IMAPTestRequest,
    IMAPTestResponse,
)

router = APIRouter()
FOUR_DP = Decimal("0.0001")
ZERO = Decimal("0.00")

_WHERE_EMAIL_IS_SET_UP = (
    "Open Setup, then Connected Accounts, and look for \"Bills from your email\"."
)
_GMAIL_FAILED = "Lemon could not bring in bills from Gmail. Try again in a few minutes."
_HOLDS_ORDERS_FOR_LEMON = (
    "The file holds text that tries to tell Lemon what to do, so please look at it yourself."
)
_STATE_WORDS = {
    SafeEndState.AUTO_VERIFIED: "booked",
    SafeEndState.NEEDS_REVIEW: "waiting for your OK",
    SafeEndState.HARD_INTEGRITY_BLOCK: "has an error",
}


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def _sync_summary(
    *,
    days_back: int,
    emails: int,
    added: int,
    booked: int,
    waiting: int,
    with_error: int,
    already_saved: int,
    left_out: int,
    unreadable: int,
) -> str:
    """What a search in the inbox brought, for the chat and for Setup."""
    looked = f"Lemon looked at {_count(emails, 'email', 'emails')} of the last {days_back} days"
    if added:
        parts = [f"{booked} booked"] if booked else []
        parts += [f"{waiting} waiting for your OK in To-Do"] if waiting else []
        parts += [f"{with_error} with an error in To-Do"] if with_error else []
        lines = [f"{looked} and added {_count(added, 'bill', 'bills')}: {', '.join(parts)}."]
    elif already_saved:
        lines = [f"{looked}. No new bill was found."]
    else:
        lines = [
            f"{looked} and found no bill. Try a longer time, or search for a supplier's name."
        ]
    if already_saved:
        files = "1 file was" if already_saved == 1 else f"{already_saved} files were"
        lines.append(f"{files} already saved.")
    if left_out:
        files, inside = ("1 file was", "it") if left_out == 1 else (f"{left_out} files were", "them")
        lines.append(
            f"{files} left out, because Lemon found no GST bill for your company in {inside}."
        )
    if unreadable:
        lines.append(
            f"{_count(unreadable, 'file', 'files')} could not be read. Lemon reads PDF, photo "
            "and text files up to 10 MB."
        )
    return " ".join(lines)


def _draft_has_classification_content(draft: PurchaseBillDraft) -> bool:
    return bool(
        draft.vendor_name.strip()
        or draft.description.strip()
        or draft.hsn_or_sac.strip()
        or draft.total_amount > ZERO
        or draft.usd_amount > ZERO
    )


def _classify_draft_before_booking(
    draft: PurchaseBillDraft,
    *,
    raw_text: str = "",
    brand_name: str = "",
    brand_gstin: str = "",
    gateway: AIGateway | None = None,
) -> PurchaseBillDraft:
    """Run BILL_TAX_CLASSIFIER only when the extractor has not populated a bucket hint yet."""
    if draft.founder_approved or draft.expense_bucket_hint:
        return draft
    if not _draft_has_classification_content(draft):
        return draft
    gw = gateway if gateway is not None else AIGateway()
    clf = classify_draft_tax_with_decisions(
        draft,
        raw_text=raw_text or draft.raw_excerpt,
        brand_name=brand_name,
        brand_gstin=brand_gstin,
        gateway=gw,
    )
    updated = apply_tax_classification_to_draft(
        draft, clf, offline_mode=gw.offline_mode
    )
    if clf.used_decisions:
        cost = clf.inr_cost.quantize(FOUR_DP, rounding=ROUND_HALF_UP)
        if cost > ZERO:
            updated = updated.model_copy(
                update={
                    "ai_cost_inr": (updated.ai_cost_inr + cost).quantize(
                        FOUR_DP, rounding=ROUND_HALF_UP
                    )
                }
            )
    return updated


def look_up_rupee_rate(as_of: date | None, currency: str) -> FxRateQuote:
    """The one place where the API asks for a currency-to-rupee rate."""
    return lookup_usd_inr_rate(as_of, currency=currency)


def with_live_rupee_rate(draft: PurchaseBillDraft) -> PurchaseBillDraft:
    """Fill in the real CGST Rule 34(2) rate on a foreign bill that has none yet."""
    currency = draft.currency.strip().upper()
    if (
        not currency
        or currency == "INR"
        or currency not in SUPPORTED_FOREIGN_CURRENCIES
        or draft.invoice_date is None
        or draft.usd_amount <= ZERO
        or draft.fx_rate > ZERO
        or draft.fx_rate_source.strip()
    ):
        return draft
    quote = look_up_rupee_rate(draft.invoice_date, currency)
    if not quote.is_live_reference or quote.rate <= ZERO:
        return draft
    inr_val = (draft.usd_amount * quote.rate).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return draft.model_copy(
        update={
            "fx_rate": quote.rate,
            "fx_rate_source": quote.source_label,
            "fx_rate_date": quote.effective_date,
            "taxable_value": inr_val,
            "total_amount": inr_val,
        }
    )


def _unsupported_bill_file_message(filename: str, mime_type: str = "") -> str:
    ext = Path(filename or "").suffix.lower()
    label = ext or (mime_type or filename or "unknown file")
    return (
        "Lemon can read PDF, JPG, PNG, WEBP and TXT bills. "
        f"This file is a {label}."
    )


def _bill_upload_error(message: str) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "status": "review_draft",
            "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
            "error": message,
        },
    )


@router.get("/api/v1/bills/samples")
def purchase_bill_samples_endpoint() -> dict[str, Any]:
    """Return 6 realistic scattered D2C purchase bill drafts and their verified batch state."""
    brand_state = "MH"
    brand_gstin = "27AABCL1234C1Z4"
    gateway = AIGateway(offline_mode=True)
    drafts = [
        _classify_draft_before_booking(
            extract_purchase_bill(
                raw_text=item["raw_text"],
                filename=item["filename"],
                source=PurchaseBillSource(item["source"]),
                bill_id=item["bill_id"],
                brand_gstin=brand_gstin,
                gateway=gateway,
            ),
            raw_text=item["raw_text"],
            brand_gstin=brand_gstin,
        )
        for item in load_sample_purchase_bill_texts()
    ]
    batch = reconcile_purchase_bill_batch(
        drafts,
        brand_state=brand_state,
        brand_gstin=brand_gstin,
        booking_date=date(2026, 12, 14),
    )
    return {
        "brand_state": brand_state,
        "brand_gstin": brand_gstin,
        "drafts": [d.model_dump(mode="json") for d in drafts],
        "batch": batch.model_dump(mode="json"),
    }


@router.post("/api/v1/bills/extract")
def extract_purchase_bill_endpoint(payload: PurchaseBillExtractRequest) -> JSONResponse:
    """Extract bill fields from pasted text, PDF base64, or photo base64 and verify deterministically."""
    file_bytes: bytes | None = None
    raw_text = payload.raw_text
    source = payload.source
    mime_type = infer_mime_type(payload.filename, payload.mime_type)

    if payload.file_base64.strip():
        if len(payload.file_base64) > 14_500_000:
            return _bill_upload_error("Encoded file exceeds 10 MB maximum upload limit.")
        try:
            file_bytes = base64.b64decode(payload.file_base64.strip(), validate=True)
        except (ValueError, binascii.Error):
            return _bill_upload_error("Invalid base64 attachment payload.")
        if len(file_bytes) > MAX_UPLOAD_BYTES:
            return _bill_upload_error("Attachment exceeds 10 MB maximum upload limit.")
        if mime_type not in ALLOWED_UPLOAD_MIMES:
            return _bill_upload_error(
                _unsupported_bill_file_message(payload.filename, mime_type)
            )
        if mime_type == "application/pdf":
            if source == PurchaseBillSource.TEXT_PASTE:
                source = PurchaseBillSource.PDF_DIGITAL
            pdf_text, _ = extract_text_from_pdf_bytes(file_bytes)
            if pdf_text:
                raw_text = pdf_text
        elif mime_type == "text/plain":
            if not raw_text.strip():
                raw_text = file_bytes.decode("utf-8", errors="replace")
            file_bytes = None
        elif source == PurchaseBillSource.TEXT_PASTE:
            source = PurchaseBillSource.WHATSAPP_PHOTO

    draft = extract_purchase_bill(
        raw_text=raw_text,
        file_bytes=file_bytes,
        mime_type=mime_type,
        filename=payload.filename,
        source=source,
        brand_gstin=payload.brand_gstin,
    )
    draft = _classify_draft_before_booking(
        draft,
        raw_text=raw_text,
        brand_gstin=payload.brand_gstin,
    )
    matched_mem, _ = get_workspace_store().match_vendor_memory(
        vendor_name=draft.vendor_name, vendor_gstin=draft.vendor_gstin
    )
    if matched_mem is not None:
        draft = apply_vendor_memory_to_draft(draft, matched_mem)
    result = verify_and_book_purchase_bill(
        draft,
        brand_state=payload.brand_state,
        brand_gstin=payload.brand_gstin,
        booking_date=payload.booking_date,
    )
    return _safe_response(result)


@router.post("/api/v1/bills/upload")
async def upload_purchase_bill_endpoint(
    file: Annotated[UploadFile, File()],
    brand_state: Annotated[str, Form()] = "",
    brand_gstin: Annotated[str, Form()] = "",
    save_to_workspace: Annotated[bool, Form()] = False,
) -> JSONResponse:
    """Upload a PDF, image (JPG/PNG/WEBP), or TXT purchase bill, screen for relevance, and verify deterministically."""
    filename = (file.filename or "uploaded_bill").strip()
    ext = Path(filename).suffix.lower()
    mime_type = infer_mime_type(filename, file.content_type or "")

    if ext and ext not in ALLOWED_UPLOAD_EXTS:
        return _bill_upload_error(_unsupported_bill_file_message(filename, mime_type))
    if mime_type not in ALLOWED_UPLOAD_MIMES:
        return _bill_upload_error(_unsupported_bill_file_message(filename, mime_type))

    raw_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
    if not raw_bytes:
        return _bill_upload_error("This file is empty.")
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        return _bill_upload_error("Uploaded file exceeds 10 MB maximum size.")

    raw_text = ""
    file_bytes: bytes | None = raw_bytes
    source = PurchaseBillSource.WHATSAPP_PHOTO
    is_encrypted = False

    if mime_type == "text/plain":
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        file_bytes = None
        source = PurchaseBillSource.TEXT_PASTE
    elif mime_type == "application/pdf":
        source = PurchaseBillSource.PDF_DIGITAL
        raw_text, _, is_encrypted = inspect_pdf_bytes(raw_bytes)
        if is_encrypted:
            return _bill_upload_error(
                "This PDF is password-protected (common for bank or credit card statements). "
                "Unlock it first or upload an unprotected GST invoice PDF."
            )

    store = get_workspace_store() if save_to_workspace else None
    profile = store.get_brand_profile() if store is not None else None
    resolved_brand_gstin = brand_gstin.strip() or (profile.brand_gstin if profile else "")
    resolved_brand_state = brand_state.strip() or (profile.brand_state if profile else "MH") or "MH"
    resolved_brand_name = profile.brand_name if profile else ""

    doc_sha = hashlib.sha256(raw_bytes).hexdigest()
    target_bill_id = f"UP-{doc_sha[:8].upper()}" if save_to_workspace else ""

    draft, decision = extract_and_screen_purchase_bill(
        raw_text=raw_text,
        file_bytes=file_bytes,
        mime_type=mime_type,
        filename=filename,
        source=source,
        bill_id=target_bill_id,
        brand_name=resolved_brand_name,
        brand_gstin=resolved_brand_gstin,
        is_encrypted=is_encrypted,
        founder_chose_file=True,
    )
    if not decision.is_relevant_gst_invoice or draft.extractor_mode in {
        "screened_out",
        "decisions_screened_out",
    }:
        return _bill_upload_error(
            decision.skip_reason or "This document is not a valid GST purchase invoice for your company."
        )

    draft = with_live_rupee_rate(draft)
    draft = _classify_draft_before_booking(
        draft,
        raw_text=raw_text,
        brand_name=resolved_brand_name,
        brand_gstin=resolved_brand_gstin,
    )

    if save_to_workspace and store is not None:
        result, _ = store.save_purchase_bill(draft, booking_date=default_today_ist(), actor="founder")
        store.save_bill_document(
            draft.bill_id,
            filename=filename,
            mime_type=mime_type,
            file_bytes=raw_bytes,
        )
    else:
        matched_mem, _ = get_workspace_store().match_vendor_memory(
            vendor_name=draft.vendor_name, vendor_gstin=draft.vendor_gstin
        )
        if matched_mem is not None:
            draft = apply_vendor_memory_to_draft(draft, matched_mem)
        result = verify_and_book_purchase_bill(
            draft,
            brand_state=resolved_brand_state,
            brand_gstin=resolved_brand_gstin,
        )
    if decision.warnings and (
        decision.used_decisions or "PROMPT_INJECTION_SUSPECTED" in decision.warnings
    ):
        merged_warnings = tuple(dict.fromkeys((*result.warnings, *decision.warnings)))
        summary = result.plain_english_summary
        if "PROMPT_INJECTION_SUSPECTED" in decision.warnings:
            summary = (
                f"{summary} Prompt-injection suspected — held safely for human review."
            )
        result = result.model_copy(
            update={"warnings": merged_warnings, "plain_english_summary": summary}
        )
    return _safe_response(result)


@router.post("/api/v1/bills/verify")
def verify_purchase_bill_endpoint(payload: PurchaseBillVerifyRequest) -> JSONResponse:
    draft = _classify_draft_before_booking(
        payload.draft,
        raw_text=payload.draft.raw_excerpt,
        brand_gstin=payload.brand_gstin,
    )
    result = verify_and_book_purchase_bill(
        draft,
        brand_state=payload.brand_state,
        brand_gstin=payload.brand_gstin,
        booking_date=payload.booking_date,
    )
    return _safe_response(result)


@router.post("/api/v1/bills/batch")
def verify_purchase_bill_batch_endpoint(payload: PurchaseBillBatchRequest) -> JSONResponse:
    classified_bills = [
        _classify_draft_before_booking(
            draft,
            raw_text=draft.raw_excerpt,
            brand_gstin=payload.brand_gstin,
        )
        for draft in payload.bills
    ]
    batch = reconcile_purchase_bill_batch(
        classified_bills,
        brand_state=payload.brand_state,
        brand_gstin=payload.brand_gstin,
        booking_date=payload.booking_date,
    )
    return _safe_response(batch)


def _get_combined_email_status(
    *,
    synced_emails_count: int | None = None,
    last_sync_at: str | None = None,
) -> GmailConnectionStatus:
    """Combine Composio Gmail status with direct local IMAP status into one calm payload."""
    store = get_workspace_store()
    if synced_emails_count is None or last_sync_at is None:
        synced_count, last_sync = store.get_gmail_sync_stats()
        if synced_emails_count is None:
            synced_emails_count = synced_count
        if last_sync_at is None:
            last_sync_at = last_sync
    composio = get_gmail_client().get_connection_status(
        synced_emails_count=synced_emails_count,
        last_sync_at=last_sync_at,
    )
    imap_client = get_imap_client()
    imap_status = imap_client.get_status(
        synced_emails_count=synced_emails_count,
        last_sync_at=last_sync_at,
    )
    available: list[str] = []
    if composio.configured:
        available.append("composio")
    if imap_status.configured:
        available.append("imap")
    providers = tuple(available)

    if composio.connected:
        return composio.model_copy(
            update={
                "provider": "composio",
                "imap_configured": imap_status.configured,
                "imap_host": imap_status.host,
                "imap_email": imap_status.email_address,
                "available_providers": providers,
            }
        )
    if imap_status.configured:
        acct_id = imap_client.account_id
        account = GmailAccountInfo(
            connected_account_id=acct_id,
            email_address=imap_status.email_address,
            alias="App password",
            status="ACTIVE",
        )
        return GmailConnectionStatus(
            configured=True,
            connected=True,
            mode="live_imap",
            provider="imap",
            user_id=composio.user_id,
            connected_account_id=acct_id,
            email_address=imap_status.email_address,
            connected_accounts=(account,),
            connected_accounts_count=1,
            needs_sign_in=composio.needs_sign_in,
            auth_config_id=composio.auth_config_id,
            synced_emails_count=synced_emails_count,
            last_sync_at=last_sync_at,
            plain_english_status=imap_status.plain_english_status,
            setup_steps=(),
            imap_configured=True,
            imap_host=imap_status.host,
            imap_email=imap_status.email_address,
            available_providers=providers,
        )
    if not composio.configured:
        return composio.model_copy(
            update={
                "imap_configured": False,
                "imap_host": imap_status.host,
                "imap_email": imap_status.email_address,
                "available_providers": (),
            }
        )
    return composio.model_copy(
        update={
            "imap_configured": imap_status.configured,
            "imap_host": imap_status.host,
            "imap_email": imap_status.email_address,
            "available_providers": providers,
        }
    )


@router.get("/api/v1/gmail/status")
def gmail_status_endpoint() -> dict[str, Any]:
    """Return combined Composio Gmail and direct local IMAP connection status."""
    return _get_combined_email_status().model_dump(mode="json")


@router.get("/api/v1/gmail/imap/status")
def gmail_imap_status_endpoint() -> dict[str, Any]:
    """Return direct local IMAP configuration status without ever exposing the App Password."""
    store = get_workspace_store()
    synced_count, last_sync_at = store.get_gmail_sync_stats()
    return get_imap_client().get_status(
        synced_emails_count=synced_count,
        last_sync_at=last_sync_at,
    ).model_dump(mode="json")


@router.post("/api/v1/gmail/imap/test")
def gmail_imap_test_endpoint(payload: IMAPTestRequest) -> JSONResponse:
    """Test a direct read-only TLS IMAP connection; never stores the App Password."""
    existing = get_imap_client()
    supplied = bool(
        payload.email_address.strip()
        or payload.app_password.strip()
        or payload.host.strip()
        or payload.port
        or payload.folder.strip()
    )
    try:
        if supplied:
            client = LocalIMAPClient(
                email_address=payload.email_address.strip() or existing.email_address,
                app_password=payload.app_password or existing.app_password,
                host=payload.host.strip() or existing.host,
                port=payload.port or existing.port,
                folder=payload.folder.strip() or existing.folder,
                imap_factory=getattr(existing, "_imap_factory", None),
            )
        else:
            client = existing
    except ValueError as exc:
        return _safe_response(
            IMAPTestResponse(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                connected=False,
                host=(payload.host or "").strip().lower()[:120],
                port=payload.port or 993,
                folder=(payload.folder or "").strip()[:80],
                email_address=(payload.email_address or "").strip()[:254],
                plain_english_message=str(exc),
            )
        )
    return _safe_response(client.test_connection())


@router.post("/api/v1/gmail/imap/sync")
def gmail_imap_sync_endpoint(payload: IMAPSyncRequest) -> JSONResponse:
    """Fetch invoice attachments directly from local IMAP over read-only TLS."""
    req = GmailSyncRequest(
        days_back=payload.days_back,
        max_emails=payload.max_emails,
        custom_query=payload.custom_query,
        demo_mode=False,
        save_to_workspace=payload.save_to_workspace,
        brand_state=payload.brand_state,
        brand_gstin=payload.brand_gstin,
        provider="imap",
        imap_email=payload.email_address,
        imap_app_password=payload.app_password,
        imap_host=payload.host,
        imap_port=payload.port,
        imap_folder=payload.folder,
    )
    return _safe_response(_run_gmail_sync(req))


@router.post("/api/v1/gmail/connect")
def gmail_connect_endpoint(payload: GmailConnectRequest) -> JSONResponse:
    """Generate a 1-click Google OAuth consent redirect link via Composio."""
    resp = get_gmail_client().create_connect_link(
        user_id=payload.user_id.strip() or None,
        callback_url=payload.callback_url.strip() or "http://127.0.0.1:8000/?gmail_connected=1",
        alias=payload.alias.strip(),
    )
    return _safe_response(resp)


@router.post("/api/v1/gmail/signin")
def gmail_sign_in_endpoint(request: Request) -> GmailSignInState:
    """One press of "Connect Gmail": the page to open next. Each press can add one more inbox."""
    return get_gmail_sign_in().start(
        get_gmail_client, callback_url=f"{request.base_url}?gmail_connected=1"
    )


@router.post("/api/v1/gmail/signin/check")
def gmail_sign_in_check_endpoint(payload: GmailSignInCheckRequest) -> GmailSignInState:
    """Where that sign-in stands. The page asks every few seconds until it is done."""
    state = get_gmail_sign_in().check(get_gmail_client, payload.signin_id)
    if state.step == "done":
        get_workspace_store().record_audit_event(
            entity_type="gmail_account",
            entity_id=state.email_address or "gmail",
            action="account_connected",
            actor="founder",
            detail=state.plain_english_message,
        )
    return state


@router.post("/api/v1/gmail/signin/cancel")
def gmail_sign_in_cancel_endpoint(payload: GmailSignInCheckRequest) -> dict[str, str]:
    """Stop waiting for a sign-in the founder gave up on."""
    get_gmail_sign_in().cancel(payload.signin_id)
    return {"status": "cancelled"}


@router.delete("/api/v1/gmail/accounts/{connected_account_id}")
def gmail_disconnect_endpoint(connected_account_id: str) -> JSONResponse:
    """Disconnect a specific Gmail inbox from Composio cleanly."""
    try:
        resp = get_gmail_client().disconnect_account(connected_account_id)
    except ValueError as exc:
        return _safe_response(
            GmailDisconnectResponse(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                connected_account_id=connected_account_id,
                disconnected=False,
                plain_english_message=str(exc),
            )
        )
    if resp.disconnected:
        get_workspace_store().record_audit_event(
            entity_type="gmail_account",
            entity_id=resp.connected_account_id,
            action="account_disconnected",
            actor="founder",
            detail=f"Disconnected Gmail account {resp.connected_account_id}.",
        )
    return _safe_response(resp)


def _run_gmail_sync(
    payload: GmailSyncRequest,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> GmailSyncResponse:
    """Fetch invoice attachments across one or multiple Gmail inboxes, screen, extract, dedup & verify."""
    def _emit_step(step_id: str, status: str, title: str, detail: str = "") -> None:
        if on_progress is not None:
            on_progress(
                {
                    "type": "step",
                    "id": step_id,
                    "status": status,
                    "title": title,
                    "detail": detail,
                }
            )

    store = get_workspace_store()
    profile = store.get_brand_profile()
    brand_state = payload.brand_state.strip() or profile.brand_state
    brand_gstin = payload.brand_gstin.strip() or profile.brand_gstin
    booking_dt = date(2026, 12, 14) if payload.demo_mode else default_today_ist()

    connector_actor = "gmail_connector"
    provider = (payload.provider or "auto").strip().lower()
    composio_client = get_gmail_client()
    imap_client = get_imap_client()
    composio_ready = bool(getattr(composio_client, "is_configured", False))
    supplied_imap_creds = bool(
        payload.imap_email.strip() or payload.imap_app_password.strip()
    )
    supplied_imap_overrides = bool(
        supplied_imap_creds
        or payload.imap_host.strip()
        or payload.imap_port
        or payload.imap_folder.strip()
    )
    use_imap = (not payload.demo_mode) and (
        provider == "imap"
        or (
            provider == "auto"
            and (supplied_imap_creds or (not composio_ready and imap_client.is_configured))
        )
    )
    active_imap = imap_client
    if use_imap:
        connector_actor = "local_imap_connector"
        if supplied_imap_overrides:
            target_email = payload.imap_email.strip() or imap_client.email_address
            target_password = payload.imap_app_password or imap_client.app_password
            target_host = payload.imap_host.strip() or imap_client.host
            target_port = payload.imap_port or imap_client.port
            target_folder = payload.imap_folder.strip() or imap_client.folder
            try:
                active_imap = LocalIMAPClient(
                    email_address=target_email,
                    app_password=target_password,
                    host=target_host,
                    port=target_port,
                    folder=target_folder,
                    imap_factory=getattr(imap_client, "_imap_factory", None),
                )
            except ValueError as exc:
                message = str(exc)
                blocked = any(
                    marker in message
                    for marker in (
                        "Blocked",
                        "IMAP host",
                        "IMAP port",
                        "IMAP folder",
                        "Email address",
                        "App Password",
                    )
                )
                note = (
                    f"Lemon did not connect: {message[:180]}"
                    if blocked
                    else "Type your email address and app password first."
                )
                _emit_step("gmail_not_ready", "warning", "Email not ready", note)
                return GmailSyncResponse(
                    safe_end_state=(
                        SafeEndState.HARD_INTEGRITY_BLOCK
                        if blocked
                        else SafeEndState.NEEDS_REVIEW
                    ),
                    mode="not_ready",
                    query_used=active_imap.build_search_label(
                        days_back=payload.days_back,
                        custom_query=payload.custom_query,
                    ),
                    accounts_synced=0,
                    emails_scanned=0,
                    imported_count=0,
                    duplicate_skipped_count=0,
                    cross_inbox_duplicate_count=0,
                    unsupported_skipped_count=0,
                    filtered_out_count=0,
                    needs_review_count=0,
                    auto_verified_count=0,
                    hard_blocked_count=0,
                    saved_to_workspace=False,
                    plain_english_summary=note,
                )

    try:
        if use_imap:
            (
                mode,
                query_used,
                accounts_synced,
                emails_scanned,
                attachments,
                skipped_unsupported,
            ) = active_imap.fetch_invoice_attachments(
                days_back=payload.days_back,
                max_emails=payload.max_emails,
                custom_query=payload.custom_query,
                on_progress=on_progress,
            )
        else:
            (
                mode,
                query_used,
                accounts_synced,
                emails_scanned,
                attachments,
                skipped_unsupported,
            ) = composio_client.fetch_invoice_attachments(
                days_back=payload.days_back,
                max_emails=payload.max_emails,
                custom_query=payload.custom_query,
                connected_account_ids=payload.connected_account_ids,
                demo_mode=payload.demo_mode,
                on_progress=on_progress,
            )
    except ValueError as exc:
        err_code = str(exc)
        if use_imap:
            if err_code == "IMAP_CREDENTIALS_MISSING":
                note = f"Type your email address and app password first. {_WHERE_EMAIL_IS_SET_UP}"
            else:
                note = plain_mail_error(
                    exc, secret=active_imap.app_password or payload.imap_app_password
                )
            query_fallback = active_imap.build_search_label(
                days_back=payload.days_back, custom_query=payload.custom_query
            )
        else:
            if err_code == "COMPOSIO_API_KEY_MISSING":
                note = f"Connect Gmail first. {_WHERE_EMAIL_IS_SET_UP}"
            elif err_code == "GMAIL_NOT_CONNECTED":
                note = f"Connect Gmail first. {_WHERE_EMAIL_IS_SET_UP}"
            elif err_code == "GMAIL_ACCOUNT_NOT_FOUND":
                note = f"This inbox is not connected any more. {_WHERE_EMAIL_IS_SET_UP}"
            else:
                note = f"{_GMAIL_FAILED} Reason: {err_code}"
            query_fallback = composio_client.build_invoice_query(
                days_back=payload.days_back, custom_query=payload.custom_query
            )
        _emit_step("gmail_not_ready", "warning", "Email not ready", note)
        return GmailSyncResponse(
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            mode="not_ready",
            query_used=query_fallback,
            accounts_synced=0,
            emails_scanned=0,
            imported_count=0,
            duplicate_skipped_count=0,
            cross_inbox_duplicate_count=0,
            unsupported_skipped_count=0,
            filtered_out_count=0,
            needs_review_count=0,
            auto_verified_count=0,
            hard_blocked_count=0,
            saved_to_workspace=False,
            plain_english_summary=note,
        )
    except Exception as exc:
        why = (
            plain_mail_error(exc, secret=active_imap.app_password or payload.imap_app_password)
            if use_imap
            else _GMAIL_FAILED
        )
        _emit_step("gmail_sync_err", "warning", "No bills brought in", why)
        query_fallback = (
            active_imap.build_search_label(
                days_back=payload.days_back, custom_query=payload.custom_query
            )
            if use_imap
            else composio_client.build_invoice_query(
                days_back=payload.days_back, custom_query=payload.custom_query
            )
        )
        return GmailSyncResponse(
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            mode="sync_error",
            query_used=query_fallback,
            accounts_synced=0,
            emails_scanned=0,
            imported_count=0,
            duplicate_skipped_count=0,
            cross_inbox_duplicate_count=0,
            unsupported_skipped_count=0,
            filtered_out_count=0,
            needs_review_count=0,
            auto_verified_count=0,
            hard_blocked_count=0,
            saved_to_workspace=False,
            plain_english_summary=why,
        )

    unread_inboxes = () if use_imap else getattr(composio_client, "unread_inboxes", ())
    items: list[GmailSyncedItem] = []
    imported_drafts: list[PurchaseBillDraft] = []
    seen_invoice_keys: dict[tuple[str, str], str] = {}
    duplicate_skipped = 0
    cross_inbox_duplicates = 0
    unsupported_skipped = len(skipped_unsupported)
    filtered_out_count = 0
    auto_verified_count = 0
    needs_review_count = 0
    hard_blocked_count = 0
    sync_warnings: list[str] = []
    gw = AIGateway(offline_mode=True) if payload.demo_mode else AIGateway()

    def _record_warnings(tokens: tuple[str, ...]) -> None:
        for token in tokens:
            if token and token not in sync_warnings:
                sync_warnings.append(token)

    for msg_id, att_id, sender, subject, filename, acct_label in skipped_unsupported:
        items.append(
            GmailSyncedItem(
                gmail_message_id=msg_id,
                gmail_attachment_id=att_id,
                account_label=acct_label,
                sender=sender,
                subject=subject,
                filename=filename,
                status="skipped_unsupported",
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                plain_english_note=(
                    "Left out. Lemon reads PDF, photo and text files up to 10 MB."
                ),
            )
        )

    msgs_with_invoice_pdf = {
        a.gmail_message_id
        for a in attachments
        if a.filename.lower().startswith("invoice") and a.filename.lower().endswith(".pdf")
    }

    for att in attachments:
        if (
            not payload.demo_mode
            and att.gmail_message_id in msgs_with_invoice_pdf
            and att.filename.lower().startswith("receipt")
        ):
            duplicate_skipped += 1
            _emit_step(
                f"att_{att.gmail_message_id}_{att.filename}",
                "skipped",
                f"Left out {att.filename}",
                "The invoice from the same email is already here",
            )
            items.append(
                GmailSyncedItem(
                    gmail_message_id=att.gmail_message_id,
                    gmail_attachment_id=att.gmail_attachment_id,
                    account_label=att.account_label,
                    sender=att.sender,
                    subject=att.subject,
                    received_at=att.received_at,
                    filename=att.filename,
                    bill_id="",
                    status="skipped_duplicate",
                    safe_end_state=SafeEndState.AUTO_VERIFIED,
                    plain_english_note=(
                        "Left out. It is the payment receipt for the invoice in the same email."
                    ),
                )
            )
            continue

        content_sha256 = hashlib.sha256(att.file_bytes).hexdigest()
        if payload.save_to_workspace:
            existing_bill_id = (
                store.is_gmail_attachment_synced(
                    att.gmail_message_id, att.gmail_attachment_id, account_id=att.account_id
                )
                or store.is_gmail_message_filename_synced(
                    att.gmail_message_id, att.filename, account_id=att.account_id
                )
            )
            if existing_bill_id:
                duplicate_skipped += 1
                _emit_step(
                    f"att_{att.gmail_message_id}_{att.filename}",
                    "skipped",
                    f"Left out {att.filename}",
                    "This bill is already saved",
                )
                items.append(
                    GmailSyncedItem(
                        gmail_message_id=att.gmail_message_id,
                        gmail_attachment_id=att.gmail_attachment_id,
                        account_label=att.account_label,
                        sender=att.sender,
                        subject=att.subject,
                        received_at=att.received_at,
                        filename=att.filename,
                        bill_id=existing_bill_id,
                        status="skipped_duplicate",
                        safe_end_state=SafeEndState.AUTO_VERIFIED,
                        plain_english_note="This bill is already saved, so it was not added again.",
                    )
                )
                continue

        raw_text = ""
        file_bytes: bytes | None = att.file_bytes
        is_encrypted = False
        if att.mime_type == "text/plain":
            raw_text = att.file_bytes.decode("utf-8", errors="replace")
            file_bytes = None
        elif att.mime_type == "application/pdf":
            extracted_txt, _, is_encrypted = inspect_pdf_bytes(att.file_bytes)
            if extracted_txt:
                raw_text = extracted_txt

        if payload.demo_mode:
            short_hash = hashlib.sha256(
                f"{att.account_id}:{att.gmail_message_id}:{att.gmail_attachment_id}".encode("utf-8")
            ).hexdigest()[:8].upper()
        else:
            short_hash = hashlib.sha256(
                f"{att.account_id}:{att.gmail_message_id}:{att.filename.lower()}:{content_sha256[:16]}".encode("utf-8")
            ).hexdigest()[:8].upper()
        bill_id = f"GMAIL-{short_hash}"

        decision_warnings: tuple[str, ...] = ()
        if not payload.demo_mode:
            _emit_step(
                f"att_{bill_id}",
                "running",
                f"Checking {att.filename}",
                f"Is this a GST bill for {profile.brand_name or 'your company'}?",
            )
            draft, decision = extract_and_screen_purchase_bill(
                raw_text=raw_text,
                file_bytes=file_bytes,
                mime_type=att.mime_type,
                filename=att.filename,
                source=PurchaseBillSource.GMAIL_SYNC,
                bill_id=bill_id,
                brand_name=profile.brand_name,
                brand_gstin=brand_gstin,
                subject=att.subject,
                sender=att.sender,
                is_encrypted=is_encrypted,
                gateway=gw,
            )
            decision_warnings = (
                decision.warnings
                if (
                    decision.used_decisions
                    or "PROMPT_INJECTION_SUSPECTED" in decision.warnings
                )
                else ()
            )
            _record_warnings(decision_warnings)
            if (
                not decision.is_relevant_gst_invoice
                or draft.extractor_mode
                in {
                    "screened_out",
                    "decisions_screened_out",
                    "gemini_error_fallback",
                }
            ):
                reason = (
                    decision.skip_reason
                    or "Lemon found no readable GST bill for your company in it."
                )
                if "PROMPT_INJECTION_SUSPECTED" in decision_warnings:
                    reason = f"{reason} {_HOLDS_ORDERS_FOR_LEMON}"
                filtered_out_count += 1
                _emit_step(
                    f"att_{bill_id}",
                    "skipped",
                    f"Left out {att.filename}",
                    reason,
                )
                filtered_state = (
                    SafeEndState.NEEDS_REVIEW
                    if (
                        # A bill the AI could not read is not a finished, verified skip.
                        draft.extractor_mode == "gemini_error_fallback"
                        or (
                            not decision.is_relevant_gst_invoice
                            and "PROMPT_INJECTION_SUSPECTED" in decision_warnings
                        )
                    )
                    else SafeEndState.AUTO_VERIFIED
                )
                items.append(
                    GmailSyncedItem(
                        gmail_message_id=att.gmail_message_id,
                        gmail_attachment_id=att.gmail_attachment_id,
                        account_label=att.account_label,
                        sender=att.sender,
                        subject=att.subject,
                        received_at=att.received_at,
                        filename=att.filename,
                        bill_id="",
                        status="skipped_filtered",
                        safe_end_state=filtered_state,
                        plain_english_note=reason,
                        warnings=decision_warnings,
                    )
                )
                continue
        else:
            draft = extract_purchase_bill(
                raw_text=raw_text,
                file_bytes=file_bytes,
                mime_type=att.mime_type,
                filename=att.filename,
                source=PurchaseBillSource.GMAIL_SYNC,
                bill_id=bill_id,
                brand_gstin=brand_gstin,
                gateway=gw,
            )

        if not payload.demo_mode:
            fx_draft = with_live_rupee_rate(draft)
            if fx_draft is not draft:
                draft = fx_draft
                _emit_step(
                    f"fx_{bill_id}",
                    "done",
                    f"Looked up the exchange rate for {att.filename}",
                    f"₹{draft.fx_rate}/{draft.currency} ({draft.fx_rate_date.isoformat() if draft.fx_rate_date else ''}, {draft.fx_rate_source})",
                )

        # Cross-inbox duplicate protection: vendor GSTIN (or vendor name) + invoice number
        inv_norm = draft.invoice_no.strip().upper()
        vendor_key = draft.vendor_gstin.strip().upper() or draft.vendor_name.strip().lower()
        inv_key = (vendor_key, inv_norm) if inv_norm else None
        existing_inv_bill = seen_invoice_keys.get(inv_key) if inv_key else None
        if existing_inv_bill is None and payload.save_to_workspace and inv_norm:
            existing_inv_bill = store.find_existing_bill_by_vendor_invoice(
                vendor_gstin=draft.vendor_gstin,
                invoice_no=draft.invoice_no,
                vendor_name=draft.vendor_name,
            )
        if existing_inv_bill is None and payload.save_to_workspace and not payload.demo_mode:
            existing_inv_bill = store.find_existing_bill_by_sha256(content_sha256)

        if existing_inv_bill:
            duplicate_skipped += 1
            cross_inbox_duplicates += 1
            if not payload.demo_mode:
                _emit_step(
                    f"att_{bill_id}",
                    "skipped",
                    f"Left out {att.filename}",
                    f"Invoice {draft.invoice_no} is already saved",
                )
            if payload.save_to_workspace:
                store.record_gmail_synced_attachment(
                    gmail_message_id=att.gmail_message_id,
                    gmail_attachment_id=att.gmail_attachment_id,
                    sender=att.sender,
                    subject=att.subject,
                    filename=att.filename,
                    bill_id=existing_inv_bill,
                    account_id=att.account_id,
                    actor=connector_actor,
                )
            items.append(
                GmailSyncedItem(
                    gmail_message_id=att.gmail_message_id,
                    gmail_attachment_id=att.gmail_attachment_id,
                    account_label=att.account_label,
                    sender=att.sender,
                    subject=att.subject,
                    received_at=att.received_at,
                    filename=att.filename,
                    bill_id=existing_inv_bill,
                    status="skipped_duplicate",
                    safe_end_state=SafeEndState.AUTO_VERIFIED,
                    vendor_name=draft.vendor_name,
                    invoice_no=draft.invoice_no,
                    total_amount=draft.total_amount,
                    plain_english_note=(
                        f"Invoice {draft.invoice_no} is already saved, so it was not added again."
                    ),
                )
            )
            continue

        draft = _classify_draft_before_booking(
            draft,
            raw_text=raw_text,
            brand_name=profile.brand_name,
            brand_gstin=brand_gstin,
            gateway=gw,
        )
        result = verify_and_book_purchase_bill(
            draft,
            brand_state=brand_state,
            brand_gstin=brand_gstin,
            booking_date=booking_dt,
        )
        if result.safe_end_state == SafeEndState.AUTO_VERIFIED:
            auto_verified_count += 1
        elif result.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
            hard_blocked_count += 1
        else:
            needs_review_count += 1

        if inv_key:
            seen_invoice_keys[inv_key] = draft.bill_id

        if payload.save_to_workspace:
            store.save_purchase_bill(draft, booking_date=booking_dt, actor=connector_actor)
            store.save_bill_document(
                draft.bill_id,
                filename=att.filename,
                mime_type=att.mime_type,
                file_bytes=att.file_bytes,
            )
            store.record_gmail_synced_attachment(
                gmail_message_id=att.gmail_message_id,
                gmail_attachment_id=att.gmail_attachment_id,
                sender=att.sender,
                subject=att.subject,
                filename=att.filename,
                bill_id=draft.bill_id,
                account_id=att.account_id,
                actor=connector_actor,
            )

        if not payload.demo_mode:
            _emit_step(
                f"att_{bill_id}",
                "done" if result.safe_end_state == SafeEndState.AUTO_VERIFIED else "warning",
                f"Added {result.vendor_name or att.filename}",
                f"{format_inr(result.total_amount)}, {_STATE_WORDS[result.safe_end_state]}",
            )

        imported_drafts.append(draft)
        item_note = result.plain_english_summary
        if "PROMPT_INJECTION_SUSPECTED" in decision_warnings:
            item_note = f"{item_note} {_HOLDS_ORDERS_FOR_LEMON}"
        items.append(
            GmailSyncedItem(
                gmail_message_id=att.gmail_message_id,
                gmail_attachment_id=att.gmail_attachment_id,
                account_label=att.account_label,
                sender=att.sender,
                subject=att.subject,
                received_at=att.received_at,
                filename=att.filename,
                bill_id=draft.bill_id,
                status="imported",
                safe_end_state=result.safe_end_state,
                vendor_name=result.vendor_name,
                invoice_no=result.invoice_no,
                total_amount=result.total_amount,
                plain_english_note=item_note,
                warnings=decision_warnings,
            )
        )

    batch = (
        reconcile_purchase_bill_batch(
            imported_drafts,
            brand_state=brand_state,
            brand_gstin=brand_gstin,
            booking_date=booking_dt,
        )
        if imported_drafts
        else None
    )

    if hard_blocked_count > 0:
        overall_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif (
        needs_review_count > 0
        or unread_inboxes
        or "PROMPT_INJECTION_SUSPECTED" in sync_warnings
        or (len(imported_drafts) == 0 and unsupported_skipped > 0)
    ):
        overall_state = SafeEndState.NEEDS_REVIEW
    else:
        overall_state = SafeEndState.AUTO_VERIFIED

    summary = _sync_summary(
        days_back=payload.days_back,
        emails=emails_scanned,
        added=len(imported_drafts),
        booked=auto_verified_count,
        waiting=needs_review_count,
        with_error=hard_blocked_count,
        already_saved=duplicate_skipped,
        left_out=filtered_out_count,
        unreadable=unsupported_skipped,
    )
    if unread_inboxes:
        summary = (
            f"{summary} Lemon could not read {', '.join(unread_inboxes)}. Sign in to it again in "
            "Setup, Connected Accounts."
        )

    return GmailSyncResponse(
        safe_end_state=overall_state,
        mode=mode,
        query_used=query_used,
        accounts_synced=accounts_synced,
        emails_scanned=emails_scanned,
        imported_count=len(imported_drafts),
        duplicate_skipped_count=duplicate_skipped,
        cross_inbox_duplicate_count=cross_inbox_duplicates,
        unsupported_skipped_count=unsupported_skipped,
        filtered_out_count=filtered_out_count,
        needs_review_count=needs_review_count,
        auto_verified_count=auto_verified_count,
        hard_blocked_count=hard_blocked_count,
        saved_to_workspace=payload.save_to_workspace,
        items=tuple(items),
        drafts=tuple(imported_drafts),
        batch=batch,
        plain_english_summary=summary,
        warnings=tuple(sync_warnings),
    )


@router.post("/api/v1/gmail/sync")
def gmail_sync_endpoint(payload: GmailSyncRequest) -> JSONResponse:
    """Fetch invoice attachments across one or multiple Gmail inboxes, extract, dedup & verify."""
    return _safe_response(_run_gmail_sync(payload))
