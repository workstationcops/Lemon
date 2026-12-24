"""Domain FastAPI router: filing endpoints."""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

from src import app_control
from src.db.migrations import date_to_return_period, normalize_return_period
from src.db.store import WorkspaceStore, resolve_default_db_path
from src.engine.gst import validate_gstin
from src.engine.gsp_bridge import (
    load_sample_gsp_bundle,
    prepare_gsp_filing_bundle,
    recompute_ims_to_gstr2b,
)
from src.export.gstn_gstr1 import (
    dumps_gstn_gstr1_json,
    validate_gstn_gstr1_payload,
)
from src.export.gstn_gstr3b import (
    dumps_gstn_gstr3b_json,
    validate_gstn_gstr3b_payload,
)
from src.export.month_books import RETURN_KINDS
from src.engine.gstr2b import _norm_relaxed_inv, month_year_label, reconcile_gstr2b
from src.engine.reconcile_sales import (
    CREDIT_NOTE_QUESTION_CODES,
    STATE_CODE_TO_GST_PREFIX,
    affects_gst_return,
    sanitize_gst_invoice_number,
)
from src.ingest.gstr2b_json import (
    parse_gstr2b_json,
)
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    BillCreditChoiceRequest,
    CreditNote,
    EntityType,
    GSPAuthMode,
    GSPFilingPrepareRequest,
    GSPOutwardSupplyLine,
    GSTR2BMatchStatus,
    IMSRecomputeRequest,
    OpeningCreditLedgerUpdateRequest,
    ReconciliationException,
    ReverseChargeKind,
    SafeEndState,
    StoredPurchaseBill,
    TriageBucket,
    UnifiedFilingPrepareRequest,
    default_today_ist,
)



from src.api.deps import (
    get_workspace_store,
    _safe_response,
)
from src.version import __version__

router = APIRouter()


@router.get("/api/v1/app/identity")
def app_identity() -> dict[str, str]:
    """Let the launcher recognise a Lemon that is already running on this computer."""
    return {
        "app": app_control.APP_ID,
        "version": __version__,
        "instance": app_control.instance_id(resolve_default_db_path()),
    }


@router.post("/api/v1/app/quit")
def quit_lemon(request: Request) -> JSONResponse:
    """Close Lemon: answer first, then stop the server (CSRF-protected, this computer only)."""
    caller = request.client.host if request.client else ""
    if caller not in {"127.0.0.1", "::1", "testclient"}:
        return JSONResponse(
            status_code=403,
            content={
                "status": "forbidden",
                "code": "LOCAL_ONLY",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": "Lemon can only be closed from the computer it runs on.",
            },
        )
    if not app_control.can_shutdown():
        return JSONResponse(
            status_code=409,
            content={
                "status": "not_stopped",
                "safe_end_state": SafeEndState.NEEDS_REVIEW.value,
                "error": (
                    "Lemon was not started by its own launcher, so it cannot close itself. "
                    "Close the window it is running in."
                ),
            },
        )
    return JSONResponse(
        status_code=200,
        content={
            "status": "closing",
            "safe_end_state": SafeEndState.AUTO_VERIFIED.value,
            "message": "Lemon is closing. Your books are saved.",
        },
        background=BackgroundTask(app_control.request_shutdown),
    )


@router.get("/api/v1/gsp/sample-bundle")
def gsp_sample_bundle_endpoint() -> dict[str, Any]:
    """Return realistic Dec 2026 D2C GSP filing & IMS sample bundle."""
    return load_sample_gsp_bundle()


@router.post("/api/v1/gsp/ims/recompute")
def gsp_ims_recompute_endpoint(payload: IMSRecomputeRequest) -> JSONResponse:
    """Recompute GSTR-2B net ITC from IMS Accept/Reject/Pending/No-Action decisions."""
    return _safe_response(recompute_ims_to_gstr2b(payload))


@router.post("/api/v1/gsp/prepare-returns")
def gsp_prepare_returns_endpoint(payload: GSPFilingPrepareRequest) -> JSONResponse:
    """Prepare GSTR-1, GSTR-1A, IMS->2B & GSTR-3B payloads with Rule 26(1)/88A/88D guards."""
    return _safe_response(prepare_gsp_filing_bundle(payload))


def _filing_q(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _rs(value: Decimal) -> str:
    return format(_filing_q(value), ",.2f")


def _sentence(text: str) -> str:
    clean = " ".join(text.strip().split())
    if not clean:
        return ""
    if clean[-1] not in ".!?":
        clean += "."
    return clean


def _excluded_bill_note(stored_bill: StoredPurchaseBill) -> str:
    """Plain-English note explaining why one bill is not in the return yet."""
    result = stored_bill.result
    draft = stored_bill.draft
    vendor = result.vendor_name.strip() or draft.vendor_name.strip() or "Unknown supplier"
    invoice = result.invoice_no.strip() or draft.invoice_no.strip() or "no invoice number"
    total = _filing_q(
        result.total_amount if result.total_amount > Decimal("0.00") else draft.total_amount
    )
    first_exc = result.exceptions[0] if result.exceptions else None
    reason = (
        _sentence(first_exc.narration)
        if first_exc is not None and first_exc.narration.strip()
        else "It still needs your OK."
    )
    return (
        f"{vendor}, invoice {invoice}, Rs {_rs(total)} is not in this return yet. "
        f"{reason} Open To-Do to finish it."
    )


def _open_points(exceptions: list[ReconciliationException], summary: str) -> list[str]:
    """Name every open point that neither the summary nor another list of the page names."""
    codes = {ex.code for ex in exceptions}
    points: list[str] = []
    for ex in exceptions:
        if ex.severity == SafeEndState.AUTO_VERIFIED or ex.code in {
            "BILL_EXCLUDED_FROM_FILING",
            "NO_SALES_UPLOADED_FOR_PERIOD",
        }:
            continue
        if ex.code == "MISSING_SALES_RUN_FOR_PERIOD" and "NO_SALES_UPLOADED_FOR_PERIOD" in codes:
            continue
        text = _sentence(ex.narration)
        if text and text not in summary and text not in points:
            points.append(text)
    return points


def _no_sales_text(month: str, refunds_count: int) -> str:
    """Tell the founder that a month has no sales file yet, also when refunds are already in."""
    if refunds_count:
        refunds = (
            "1 refund of an earlier order is"
            if refunds_count == 1
            else f"{refunds_count} refunds of earlier orders are"
        )
        return (
            f"No sales have been uploaded for {month} yet. {refunds} already in this return. "
            "Upload your sales files, or confirm that there were no sales."
        )
    return (
        f"No sales have been uploaded for {month} yet. Upload your sales files, "
        "or confirm that this is a Nil return."
    )


_MONEY_COURIER_CODES = frozenset(
    {
        "UNMATCHED_SHIPROCKET_SHIPMENT",
        "DUPLICATE_SHIPROCKET_AWB",
        "DUPLICATE_SHIPROCKET_ORDER",
        "CANCELLED_ORDER_HAS_COURIER_CHARGES",
        "UNEXPECTED_COD_REMITTANCE",
    }
)


def _money_kind(code: str) -> str:
    cleaned = code.strip().upper()
    if cleaned == "PREPAID_UNSETTLED":
        return "prepaid"
    if cleaned == "ORDER_MISSING_SHIPMENT":
        return "missing_shipment"
    if cleaned.startswith("COD_"):
        return "cod"
    if cleaned.startswith("RAZORPAY_"):
        return "razorpay"
    if "SHIPROCKET" in cleaned or cleaned in _MONEY_COURIER_CODES:
        return "courier"
    if cleaned == "SHIPPING_WITHOUT_GST":
        return "shipping_gst"
    if cleaned == "OLD_GST_RATE_CHARGED":
        return "old_rate"
    return "other"


def _money_note_sentence(kind: str, count: int, amount: Decimal) -> str:
    money = _rs(abs(amount))
    if kind == "prepaid":
        subject = "1 paid order has" if count == 1 else f"{count} paid orders have"
        return (
            f"{subject} not reached your bank yet (Rs {money}). "
            "This does not change your GST."
        )
    if kind == "missing_shipment":
        subject = "1 order has" if count == 1 else f"{count} orders have"
        return (
            f"{subject} no courier record yet (Rs {money}). "
            "This does not change your GST."
        )
    if kind == "cod":
        subject = "1 cash-on-delivery item needs" if count == 1 else f"{count} cash-on-delivery items need"
        return f"{subject} a check (Rs {money}). This does not change your GST."
    if kind == "razorpay":
        subject = "1 payment-gateway item needs" if count == 1 else f"{count} payment-gateway items need"
        return f"{subject} a check (Rs {money}). This does not change your GST."
    if kind == "courier":
        subject = "1 courier item needs" if count == 1 else f"{count} courier items need"
        return f"{subject} a check (Rs {money}). This does not change your GST."
    if kind == "shipping_gst":
        subject = "1 order" if count == 1 else f"{count} orders"
        return (
            f"Shopify charged no GST on shipping in {subject}. GST is due on shipping too, so "
            f"Rs {money} is added to this return. Turn on tax on shipping in Shopify."
        )
    if kind == "old_rate":
        subject = "1 order was" if count == 1 else f"{count} orders were"
        return (
            f"{subject} charged an old GST rate. The return shows the GST that was charged. "
            "Check the tax settings in Shopify."
        )
    subject = "1 other money item needs" if count == 1 else f"{count} other money items need"
    return f"{subject} a look (Rs {money}). This does not change your GST."


def _sales_problem_kind(code: str) -> str:
    cleaned = code.strip().upper()
    if cleaned == "MISSING_BUYER_STATE":
        return "missing_state"
    if cleaned == "EXPORT_ORDER_NEEDS_CHOICE":
        return "export_choice"
    if cleaned in {"EXPORT_TAX_CHARGED", "EXPORT_TAX_MISSING"}:
        return "export_tax"
    if cleaned in {
        "TAX_RATE_MISMATCH",
        "ILLEGAL_GST_RATE_SLAB",
        "ZERO_TAX_ON_TAXABLE_GOODS",
    }:
        return "gst_rate"
    if cleaned == "NON_INR_ORDER":
        return "currency"
    if cleaned == "INVALID_ORDER_DATE":
        return "date"
    if cleaned in {
        "INVALID_ORDER_AMOUNTS",
        "ORDER_MATH_DRIFT",
        "INVALID_PARTIAL_COD_SPLIT",
    }:
        return "totals"
    if cleaned == "DUPLICATE_SHOPIFY_ORDER":
        return "duplicate"
    return "other"


_SALES_KIND_ORDER = (
    "missing_state",
    "export_choice",
    "export_tax",
    "gst_rate",
    "currency",
    "date",
    "totals",
    "duplicate",
    "other",
)


def _ids_inline(ids: list[str]) -> str:
    shown = ids[:5]
    text = ", ".join(shown)
    if len(ids) > 5:
        text += f" and {len(ids) - 5} more"
    return text


def _sales_kind_sentence(
    kind: str, ids: list[str], first_narration: str
) -> str:
    count = len(ids)
    listing = _ids_inline(ids)
    noun = "order" if count == 1 else "orders"
    if kind == "missing_state":
        verb = "has" if count == 1 else "have"
        return (
            f"{count} {noun} {verb} no delivery state ({listing}). "
            "Choose the state in To-Do."
        )
    if kind == "export_choice":
        verb = "is" if count == 1 else "are"
        need = "needs" if count == 1 else "need"
        return (
            f"{count} {noun} {verb} outside India and {need} your choice ({listing}). "
            "Choose in To-Do."
        )
    if kind == "export_tax":
        verb = "has" if count == 1 else "have"
        return (
            f"{count} {noun} outside India {verb} the wrong GST ({listing}). "
            "Fix the GST in To-Do."
        )
    if kind == "gst_rate":
        verb = "has" if count == 1 else "have"
        return (
            f"{count} {noun} {verb} a GST amount that matches no rate ({listing}). "
            "Check the GST in To-Do."
        )
    if kind == "currency":
        verb = "is" if count == 1 else "are"
        return (
            f"{count} {noun} {verb} in another currency ({listing}). "
            "Only rupee orders can go in this return."
        )
    if kind == "date":
        verb = "has" if count == 1 else "have"
        return (
            f"{count} {noun} {verb} a wrong or missing date ({listing}). "
            "Fix the date in To-Do."
        )
    if kind == "totals":
        verb = "has" if count == 1 else "have"
        return (
            f"{count} {noun} {verb} totals that do not add up ({listing}). "
            "Check the amounts in To-Do."
        )
    if kind == "duplicate":
        verb = "was" if count == 1 else "were"
        return (
            f"{count} duplicate {noun} {verb} left out ({listing}). "
            "Keep one copy of each order."
        )
    return f"{count} {noun} could not be used ({listing}): {first_narration}"


def _channel_label(channel: str) -> str:
    if channel == "amazon_in":
        return "Amazon"
    if channel == "flipkart":
        return "Flipkart"
    return channel.replace("_", " ").title()


def _marketplace_sales(
    store: WorkspaceStore, period: str, company_id: str
) -> dict[str, list[GSPOutwardSupplyLine]]:
    """The month's marketplace invoices by name, for example "Amazon"."""
    by_channel = store.get_period_marketplace_sales(period, company_id=company_id)
    return {_channel_label(channel): lines for channel, lines in by_channel.items()}


def _marketplace_reasons(
    problems: list[ReconciliationException],
    channel_names: list[str],
) -> list[str]:
    if not problems:
        return []
    label = _channel_label(channel_names[0]) if len(channel_names) == 1 else "marketplace"
    grouped: dict[str, dict[str, Any]] = {}
    for problem in problems:
        code = str(problem.code or "")
        meta = problem.metadata if isinstance(problem.metadata, dict) else {}
        entry = grouped.setdefault(code, {"count": 0, "invoices": [], "summary": False})
        if bool(meta.get("summary") or meta.get("more_count")):
            extra = meta.get("more_count", 1)
            try:
                entry["count"] = int(entry["count"]) + max(1, int(extra))
            except (TypeError, ValueError):
                entry["count"] = int(entry["count"]) + 1
            entry["summary"] = True
            continue
        if code == "MARKETPLACE_OTHER_GSTIN" and meta.get("row_count"):
            try:
                entry["count"] = int(entry["count"]) + max(1, int(meta["row_count"]))
            except (TypeError, ValueError):
                entry["count"] = int(entry["count"]) + 1
        else:
            entry["count"] = int(entry["count"]) + 1
        display = str(meta.get("invoice_number") or meta.get("doc_key") or "").strip()
        if display and display not in entry["invoices"]:
            entry["invoices"] = [*entry["invoices"], display]
    reasons: list[str] = []
    for code, entry in grouped.items():
        count = int(entry["count"])
        ids = list(entry["invoices"])
        listing = f" ({_ids_inline(ids)})" if ids else ""
        singular = count == 1
        noun = "invoice" if singular else "invoices"
        verb = "has" if singular else "have"
        if code == "MARKETPLACE_RATE_UNCLEAR":
            reasons.append(
                f"{count} {label} {noun} {verb} a GST amount that matches no rate{listing}. "
                "Check the rate in To-Do."
            )
        elif code == "MARKETPLACE_STATE_MISSING":
            reasons.append(
                f"{count} {label} {noun} {verb} no delivery state{listing}. "
                "Fix the state in To-Do."
            )
        elif code == "MARKETPLACE_INVOICE_UNCLEAR":
            reasons.append(
                f"{count} {label} {noun} {verb} more than one state or customer{listing}. "
                "Check the invoice in To-Do."
            )
        elif code == "MARKETPLACE_OTHER_GSTIN":
            subject = "row belongs" if singular else "rows belong"
            pronoun = "It goes" if singular else "They go"
            reasons.append(
                f"{count} {label} {subject} to another GST number. "
                f"{pronoun} in that number's return, not this one."
            )
        elif code == "MARKETPLACE_BUYER_GSTIN_INVALID":
            reasons.append(
                f"{count} {label} {noun} {verb} a customer GST number that is not valid{listing}. "
                "It is filed as a sale to a normal customer."
            )
        elif code == "MARKETPLACE_UPLOAD_AGAIN":
            reasons.append(
                f"{count} {label} report(s) came from an older Lemon upload with only state totals. "
                "Upload the month's report again."
            )
        else:
            reasons.append(
                f"{count} {label} {noun} could not be used{listing}. Check the marketplace report."
            )
    return reasons


def _honest_filing_summary(
    *,
    final_state: SafeEndState,
    period: str,
    prep_summary: str,
    no_sales_uploaded: bool,
    nil_return_confirmed: bool,
    orders_total_count: int,
    orders_included_count: int,
    orders_excluded_reasons: list[str],
    excluded_bill_notes: list[str],
    exceptions: list[ReconciliationException],
    warnings: list[str],
    gstr1_valid: bool,
    gstr3b_valid: bool,
    refunds_count: int = 0,
    portal_steps: list[str] | None = None,
) -> str:
    """Derive the founder summary strictly from the FINAL safe end-state."""
    month = month_year_label(period)
    if final_state == SafeEndState.HARD_INTEGRITY_BLOCK:
        if not gstr1_valid or not gstr3b_valid:
            return (
                f"Filing blocked for {month}: the GST portal file check failed. "
                "Fix the highlighted data before these files can be used."
            )
        hard_exceptions = [
            e for e in exceptions if e.severity == SafeEndState.HARD_INTEGRITY_BLOCK
        ]
        first = hard_exceptions[0] if hard_exceptions else None
        detail = f" {_sentence(first.narration)}" if first and first.narration.strip() else ""
        return (
            f"Filing blocked for {month}: fix {max(len(hard_exceptions), 1)} GST rule "
            f"error(s) before these files can be used.{detail}"
        )

    if final_state == SafeEndState.NEEDS_REVIEW:
        parts: list[str] = []
        if no_sales_uploaded and not nil_return_confirmed:
            parts.append(_no_sales_text(month, refunds_count))
        elif orders_total_count > 0 and orders_excluded_reasons:
            parts.append(
                f"{orders_included_count} of {orders_total_count} orders are included in this return. "
                "Read the reasons below before filing."
            )
        if excluded_bill_notes:
            parts.append(
                f"{len(excluded_bill_notes)} purchase bill(s) are not in this return until fixed."
            )
        invalid_buyer_count = sum(
            1 for e in exceptions if e.code == "INVALID_BUYER_GSTIN_TREATED_B2CS"
        )
        if invalid_buyer_count:
            parts.append(
                "A customer GST number is not valid, so the sale is filed as a sale to a normal customer. "
                "Fix the number or say the customer has none before filing."
            )
        if not parts:
            review_count = sum(
                1 for e in exceptions if e.severity == SafeEndState.NEEDS_REVIEW
            )
            parts.append(
                f"Your {month} return needs a check before you file. "
                f"{review_count or len(warnings) or 1} item(s) need review."
            )
        return " ".join(parts)

    if no_sales_uploaded and not refunds_count:
        summary = (
            f"Nil return for {month} is ready. No sales were uploaded, and both files "
            "passed the GST portal schema check with Rs 0.00 tax."
        )
    else:
        summary = prep_summary
    if portal_steps and any("Table 14" in step for step in portal_steps):
        summary = summary.rstrip() + " One step is left on the GST portal."
    return summary


def _period_credit_note_lines(
    credit_notes: list[CreditNote],
    *,
    outward_doc_nos: set[str],
) -> tuple[list[GSPOutwardSupplyLine], int]:
    """Convert credit notes due in this month into GSTR-1 credit-note outward lines."""
    z = Decimal("0.00")
    converted_lines: list[GSPOutwardSupplyLine] = []
    converted_cn_count = 0
    for cn in credit_notes:
        export_kind = cn.export_kind.strip().upper()
        raw_cn_recipient = cn.buyer_gstin.strip().upper()
        cn_recipient = (
            raw_cn_recipient
            if raw_cn_recipient and validate_gstin(raw_cn_recipient).valid
            else ""
        )
        state_code = normalize_state_code(cn.buyer_state)
        is_cdnur_export = export_kind in {"EXPWOP", "EXPWP"}
        is_cdnur_b2cl = export_kind == "B2CL"
        if is_cdnur_export or is_cdnur_b2cl:
            if is_cdnur_export:
                cn_pos = "96"
            else:
                if state_code not in STATE_CODE_TO_GST_PREFIX:
                    continue
                cn_pos = STATE_CODE_TO_GST_PREFIX.get(state_code, "27")
            if cn.tax_lines:
                for tl in cn.tax_lines:
                    converted_lines.append(
                        GSPOutwardSupplyLine(
                            doc_no=cn.credit_note_no,
                            doc_date=cn.credit_note_date,
                            supply_kind="cdnur_credit_note",
                            recipient_gstin=cn_recipient,
                            place_of_supply=cn_pos,
                            hsn_code=tl.hsn_code,
                            uqc=tl.uqc or cn.uqc or "PCS",
                            quantity=tl.quantity,
                            taxable_value=tl.taxable_value,
                            cgst=tl.cgst,
                            sgst=tl.sgst,
                            igst=tl.igst,
                            cess=z,
                            reverse_charge=False,
                            inv_typ="R",
                            orig_doc_no=cn.original_order_id,
                            cdnur_typ=export_kind,
                            gst_rate_pct=tl.gst_rate_pct,
                        )
                    )
            else:
                converted_lines.append(
                    GSPOutwardSupplyLine(
                        doc_no=cn.credit_note_no,
                        doc_date=cn.credit_note_date,
                        supply_kind="cdnur_credit_note",
                        recipient_gstin=cn_recipient,
                        place_of_supply=cn_pos,
                        hsn_code=cn.hsn_code,
                        uqc=cn.uqc or "PCS",
                        quantity=cn.quantity,
                        taxable_value=cn.taxable_value,
                        cgst=cn.cgst,
                        sgst=cn.sgst,
                        igst=cn.igst,
                        cess=z,
                        reverse_charge=False,
                        inv_typ="R",
                        orig_doc_no=cn.original_order_id,
                        cdnur_typ=export_kind,
                    )
                )
            converted_cn_count += 1
            continue
        if state_code not in STATE_CODE_TO_GST_PREFIX:
            continue
        place_of_supply = STATE_CODE_TO_GST_PREFIX.get(state_code, "27")
        if cn.tax_lines:
            for tl in cn.tax_lines:
                kind = (
                    "nil_rated_return"
                    if tl.gst_rate_pct == z
                    else "cdnr_credit_note"
                )
                converted_lines.append(
                    GSPOutwardSupplyLine(
                        doc_no=cn.credit_note_no,
                        doc_date=cn.credit_note_date,
                        supply_kind=kind,
                        recipient_gstin=cn_recipient,
                        place_of_supply=place_of_supply,
                        hsn_code=tl.hsn_code,
                        uqc=tl.uqc or cn.uqc or "PCS",
                        quantity=tl.quantity,
                        taxable_value=tl.taxable_value,
                        cgst=tl.cgst,
                        sgst=tl.sgst,
                        igst=tl.igst,
                        cess=z,
                        reverse_charge=False,
                        inv_typ="R",
                        orig_doc_no=cn.original_order_id,
                        cdnur_typ="",
                        gst_rate_pct=tl.gst_rate_pct,
                    )
                )
            converted_cn_count += 1
            continue
        # Old saved notes without tax_lines keep the legacy path; credit notes of
        # tax-suspended / excluded orders were never in the return and stay out.
        cn_invoice_key = cn.invoice_number.strip().upper()
        if cn_invoice_key and cn_invoice_key not in outward_doc_nos:
            continue
        converted_lines.append(
            GSPOutwardSupplyLine(
                doc_no=cn.credit_note_no,
                doc_date=cn.credit_note_date,
                supply_kind="cdnr_credit_note",
                recipient_gstin=cn_recipient,
                place_of_supply=place_of_supply,
                hsn_code=cn.hsn_code,
                uqc=cn.uqc or "PCS",
                quantity=cn.quantity,
                taxable_value=cn.taxable_value,
                cgst=cn.cgst,
                sgst=cn.sgst,
                igst=cn.igst,
                cess=z,
                reverse_charge=False,
                inv_typ="R",
                orig_doc_no=cn.original_order_id,
                cdnur_typ="",
            )
        )
        converted_cn_count += 1
    return converted_lines, converted_cn_count


@router.get("/api/v1/filing/credit-ledger/{return_period}")
def get_filing_credit_ledger_endpoint(
    return_period: str,
    company_id: str | None = None,
) -> JSONResponse:
    """Return saved opening Electronic Credit Ledger balances for a GST return period."""
    store = get_workspace_store()
    try:
        rec = store.get_opening_credit_ledger(return_period, company_id=company_id)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    return JSONResponse(status_code=200, content=rec.model_dump(mode="json"))


@router.put("/api/v1/filing/credit-ledger/{return_period}")
def put_filing_credit_ledger_endpoint(
    return_period: str,
    payload: OpeningCreditLedgerUpdateRequest,
) -> JSONResponse:
    """Persist opening Electronic Credit Ledger IGST/CGST/SGST balances for a return period."""
    store = get_workspace_store()
    try:
        rec = store.save_opening_credit_ledger(
            return_period,
            opening_itc_igst=payload.opening_itc_igst,
            opening_itc_cgst=payload.opening_itc_cgst,
            opening_itc_sgst=payload.opening_itc_sgst,
            company_id=payload.company_id,
            actor="founder",
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    return JSONResponse(status_code=200, content=rec.model_dump(mode="json"))


@router.post("/api/v1/filing/credit-choice")
def set_filing_credit_choice_endpoint(payload: BillCreditChoiceRequest) -> JSONResponse:
    """Save one bill's credit choice for a GST return month."""
    store = get_workspace_store()
    try:
        period = normalize_return_period(payload.return_period)
        if not period:
            raise ValueError("return_period must be MMYYYY (e.g. '122026').")
        choice = payload.choice.strip().lower()
        if choice not in {"", "claim", "hold", "reject", "already_claimed"}:
            raise ValueError(
                "choice must be claim, hold, reject, already_claimed, or blank to remove."
            )
        draft = store.set_bill_credit_choice(
            payload.bill_id,
            period,
            choice,
            company_id=payload.company_id,
            actor="founder",
        )
    except LookupError as exc:
        return JSONResponse(
            status_code=404,
            content={"status": "not_found", "error": str(exc)},
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    return JSONResponse(
        status_code=200,
        content={
            "status": "saved",
            "bill_id": draft.bill_id,
            "return_period": period,
            "choice": choice,
        },
    )


@router.get("/api/v1/filing/credit-choices/{return_period}")
def get_filing_credit_choices_endpoint(
    return_period: str,
    company_id: str | None = None,
) -> JSONResponse:
    """List a month's bills with their saved credit choices, without reverse-charge bills."""
    store = get_workspace_store()
    try:
        period = normalize_return_period(return_period)
        if not period:
            raise ValueError("return_period must be MMYYYY (e.g. '122026').")
        bills = store.get_period_stored_bills(
            return_period=period, company_id=company_id
        )
        latest_run = store.get_latest_gstr2b_run(
            return_period=period, company_id=company_id
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    has_gst_file = latest_run is not None
    g2b_keys: set[tuple[str, str]] = set()
    if latest_run is not None:
        doc = parse_gstr2b_json(latest_run[1])
        g2b_keys = {
            (inv.supplier_gstin.strip().upper(), _norm_relaxed_inv(inv.invoice_no))
            for inv in (*doc.invoices, *doc.credit_debit_notes)
            if inv.supplier_gstin.strip() and inv.invoice_no.strip()
        }
    period_year = int(period[2:])
    period_month = int(period[:2])
    rows: list[dict[str, Any]] = []
    for stored in bills:
        res = stored.result
        if res.is_rcm:
            continue
        draft = stored.draft
        invoice_date = res.invoice_date or draft.invoice_date
        bill_period = date_to_return_period(invoice_date)
        is_late = False
        if len(bill_period) == 6 and bill_period.isdigit():
            is_late = (int(bill_period[2:]), int(bill_period[:2])) < (
                period_year,
                period_month,
            )
        vendor_gstin = res.vendor_gstin.strip().upper() or draft.vendor_gstin.strip().upper()
        invoice_no = res.invoice_no.strip() or draft.invoice_no.strip()
        in_gst_file = bool(
            has_gst_file
            and vendor_gstin
            and invoice_no
            and (vendor_gstin, _norm_relaxed_inv(invoice_no)) in g2b_keys
        )
        rows.append(
            {
                "bill_id": stored.bill_id,
                "vendor_name": res.vendor_name.strip() or draft.vendor_name.strip(),
                "invoice_no": invoice_no,
                "invoice_date": invoice_date.isoformat() if invoice_date else None,
                "gst": str(
                    _filing_q(res.cgst + res.sgst + res.igst)
                ),
                "choice": draft.credit_choice.get(period, ""),
                "in_gst_file": in_gst_file,
                "is_late": is_late,
                "blocked": res.sec_17_5_blocked,
                "needs_fix": not (
                    res.posted_to_ledger and res.safe_end_state == SafeEndState.AUTO_VERIFIED
                )
                and not is_late,
            }
        )
    return JSONResponse(
        status_code=200,
        content={
            "return_period": period,
            "has_gst_file": has_gst_file,
            "bills": rows,
        },
    )


def _compile_period_filing_context(
    store: WorkspaceStore,
    return_period: str,
    request: UnifiedFilingPrepareRequest,
) -> dict[str, Any]:
    """Compile official GSTN GSTR-1/3B JSONs, GSTR-2B replay & opening credit ledger for a period."""
    z = Decimal("0.00")
    period = normalize_return_period(return_period)
    if not period:
        raise ValueError("return_period must be MMYYYY (e.g. '122026').")
    profile = store.get_brand_profile(company_id=request.company_id)
    cid = profile.brand_id
    as_of_date = request.as_of_date or default_today_ist()
    compile_exceptions: list[ReconciliationException] = []
    compile_warnings: list[str] = []
    money_notes: list[str] = []
    portal_steps: list[str] = []
    credit_choice_notes: list[str] = []
    money_groups: dict[str, list[Any]] = {}

    sales_run = store.get_latest_sales_summary(return_period=period, company_id=cid)
    bills = store.get_period_stored_bills(return_period=period, company_id=cid)
    current_period_bills = [
        b for b in bills if not b.return_period or b.return_period == period
    ]
    prior_period_2b_bills = [
        b for b in bills if b.return_period and b.return_period != period
    ]
    has_sales_data = sales_run is not None
    sales_run_id = ""
    g2b_run_id = ""
    eligible_bills = [
        b
        for b in current_period_bills
        if b.result.posted_to_ledger
        and b.result.safe_end_state == SafeEndState.AUTO_VERIFIED
    ]
    excluded_bills = [b for b in current_period_bills if b not in eligible_bills]
    excluded_bill_notes: list[str] = []
    listed_exception_ids: set[int] = set()
    for excluded_bill in excluded_bills:
        note = _excluded_bill_note(excluded_bill)
        excluded_bill_notes.append(note)
        compile_warnings.append(note)
        compile_exceptions.append(
            ReconciliationException(
                source="filing_compiler",
                code="BILL_EXCLUDED_FROM_FILING",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=_filing_q(abs(excluded_bill.result.total_amount)),
                narration=note,
                metadata={
                    "bill_id": excluded_bill.bill_id,
                    "vendor_name": excluded_bill.result.vendor_name,
                    "invoice_no": excluded_bill.result.invoice_no,
                    "safe_end_state": excluded_bill.result.safe_end_state.value,
                },
            )
        )
    rcm_bills_count = sum(1 for b in eligible_bills if b.result.is_rcm)
    outward_lines: list[GSPOutwardSupplyLine] = []
    converted_cn_count = 0
    sales_summary_out = None
    sales_recon_date_out = None
    orders_total_count = 0
    orders_included_count = 0
    orders_excluded_reasons: list[str] = []
    included_order_ids: set[str] = set()
    no_sales_uploaded = sales_run is None
    legacy_sales_aggregated = False
    outward_doc_nos: set[str] = set()
    period_credit_notes, refund_questions = store.list_credit_notes_for_month(
        period, company_id=cid
    )
    compile_exceptions.extend(refund_questions)

    if sales_run is not None:
        summary, recon_date, _run_id = sales_run
        sales_summary_out = summary
        sales_recon_date_out = recon_date
        sales_run_id = _run_id
        orders_total_count = summary.total_orders
        no_sales_uploaded = summary.total_orders == 0
        for ex in summary.exceptions:
            if not affects_gst_return(ex.code):
                kind = _money_kind(ex.code)
                bucket = money_groups.setdefault(kind, [0, z])
                bucket[0] = int(bucket[0]) + 1
                bucket[1] = _filing_q(bucket[1] + abs(ex.amount_diff))
                continue
            if ex.code in CREDIT_NOTE_QUESTION_CODES:
                continue
            if ex.severity in {
                SafeEndState.HARD_INTEGRITY_BLOCK,
                SafeEndState.NEEDS_REVIEW,
            }:
                compile_exceptions.append(ex)
        for kind, (count, amount) in money_groups.items():
            money_notes.append(_money_note_sentence(kind, int(count), amount))
        invalid_buyer_orders: dict[str, dict[str, Any]] = {}
        for raw_line in summary.outward_lines:
            if raw_line.doc_no.strip():
                outward_doc_nos.add(raw_line.doc_no.strip().upper())
            if raw_line.invoice_number.strip():
                outward_doc_nos.add(raw_line.invoice_number.strip().upper())
            recipient = raw_line.recipient_gstin.strip().upper()
            if recipient:
                gstin_check = validate_gstin(recipient)
                if not gstin_check.valid:
                    order_key = raw_line.doc_no.strip() or raw_line.invoice_number.strip()
                    entry = invalid_buyer_orders.setdefault(
                        order_key, {"gstin": recipient, "amount": z}
                    )
                    entry["amount"] = _filing_q(
                        entry["amount"] + raw_line.cgst + raw_line.sgst + raw_line.igst
                    )
                    outward_lines.append(
                        raw_line.model_copy(
                            update={"supply_kind": "b2c", "recipient_gstin": ""}
                        )
                    )
                    if raw_line.doc_no:
                        included_order_ids.add(raw_line.doc_no)
                    continue
            outward_lines.append(raw_line)
            included_order_ids.add(raw_line.doc_no)
        for order_key, info in invalid_buyer_orders.items():
            compile_exceptions.append(
                ReconciliationException(
                    source="filing_compiler",
                    code="INVALID_BUYER_GSTIN_TREATED_B2CS",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=_filing_q(info["amount"]),
                    narration=(
                        f"Order {order_key}: the customer's GST number {info['gstin']} is not valid. "
                        "The sale is filed as a sale to a normal customer. Correct the number in "
                        "To-Do, or say that the customer has none."
                    ),
                    metadata={
                        "order_id": order_key,
                        "recipient_gstin": info["gstin"],
                    },
                )
            )
        if not summary.outward_lines:
            out_cgst_leg = z
            out_sgst_leg = z
            out_igst_leg = z
            sales_rev_leg = z
            sales_ret_leg = z
            for posting in summary.trial_balance:
                if posting.account == "Output_CGST":
                    out_cgst_leg = _filing_q(out_cgst_leg + max(z, posting.cr - posting.dr))
                elif posting.account == "Output_SGST":
                    out_sgst_leg = _filing_q(out_sgst_leg + max(z, posting.cr - posting.dr))
                elif posting.account == "Output_IGST":
                    out_igst_leg = _filing_q(out_igst_leg + max(z, posting.cr - posting.dr))
                elif posting.account == "Sales_Revenue":
                    sales_rev_leg = _filing_q(sales_rev_leg + max(z, posting.cr - posting.dr))
                elif posting.account == "Sales_Returns_RTO":
                    sales_ret_leg = _filing_q(sales_ret_leg + max(z, posting.dr - posting.cr))
            if out_cgst_leg > z or out_sgst_leg > z or out_igst_leg > z:
                legacy_sales_aggregated = True
                taxable_leg = max(z, _filing_q(sales_rev_leg - sales_ret_leg))
                seller_code = normalize_state_code(profile.brand_state)
                seller_pos = STATE_CODE_TO_GST_PREFIX.get(
                    seller_code, profile.brand_gstin.strip().upper()[:2] or "27"
                )
                inter_pos = "29" if seller_pos != "29" else "27"
                intra_tax_leg = _filing_q(out_cgst_leg + out_sgst_leg)
                inter_tax_leg = _filing_q(out_igst_leg)
                if intra_tax_leg > z and inter_tax_leg > z:
                    total_leg_tax = _filing_q(intra_tax_leg + inter_tax_leg)
                    intra_taxable_leg = (
                        _filing_q(taxable_leg * intra_tax_leg / total_leg_tax)
                        if total_leg_tax > z
                        else z
                    )
                    if intra_taxable_leg < z:
                        intra_taxable_leg = z
                    if intra_taxable_leg > taxable_leg:
                        intra_taxable_leg = taxable_leg
                    inter_taxable_leg = _filing_q(taxable_leg - intra_taxable_leg)
                    outward_lines.append(
                        GSPOutwardSupplyLine(
                            doc_no=f"LEGACY-{period}-INTRA",
                            doc_date=recon_date,
                            supply_kind="b2c",
                            recipient_gstin="",
                            place_of_supply=seller_pos,
                            hsn_code="",
                            uqc="PCS",
                            quantity=Decimal("1"),
                            taxable_value=intra_taxable_leg,
                            cgst=out_cgst_leg,
                            sgst=out_sgst_leg,
                            igst=z,
                            cess=z,
                        )
                    )
                    outward_lines.append(
                        GSPOutwardSupplyLine(
                            doc_no=f"LEGACY-{period}-INTER",
                            doc_date=recon_date,
                            supply_kind="b2c",
                            recipient_gstin="",
                            place_of_supply=inter_pos,
                            hsn_code="",
                            uqc="PCS",
                            quantity=Decimal("1"),
                            taxable_value=inter_taxable_leg,
                            cgst=z,
                            sgst=z,
                            igst=out_igst_leg,
                            cess=z,
                        )
                    )
                elif intra_tax_leg > z:
                    outward_lines.append(
                        GSPOutwardSupplyLine(
                            doc_no=f"LEGACY-{period}",
                            doc_date=recon_date,
                            supply_kind="b2c",
                            recipient_gstin="",
                            place_of_supply=seller_pos,
                            hsn_code="",
                            uqc="PCS",
                            quantity=Decimal("1"),
                            taxable_value=taxable_leg,
                            cgst=out_cgst_leg,
                            sgst=out_sgst_leg,
                            igst=z,
                            cess=z,
                        )
                    )
                else:
                    outward_lines.append(
                        GSPOutwardSupplyLine(
                            doc_no=f"LEGACY-{period}",
                            doc_date=recon_date,
                            supply_kind="b2c",
                            recipient_gstin="",
                            place_of_supply=inter_pos,
                            hsn_code="",
                            uqc="PCS",
                            quantity=Decimal("1"),
                            taxable_value=taxable_leg,
                            cgst=z,
                            sgst=z,
                            igst=out_igst_leg,
                            cess=z,
                        )
                    )
                leg_tax = _filing_q(out_cgst_leg + out_sgst_leg + out_igst_leg)
                compile_exceptions.append(
                    ReconciliationException(
                        source="filing_compiler",
                        code="LEGACY_SALES_SUMMARY_AGGREGATED",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=leg_tax,
                        narration=(
                            f"This saved sales summary for {month_year_label(period)} came from an "
                            "older Lemon file and has no invoice lines. Lemon built one combined B2C "
                            f"line for Rs {_rs(leg_tax)} output GST from your books. Run sales "
                            "reconciliation again for invoice-level GSTR-1."
                        ),
                        metadata={"return_period": period},
                    )
                )
        if legacy_sales_aggregated:
            orders_included_count = orders_total_count
        else:
            orders_included_count = min(orders_total_count, len(included_order_ids))
        if orders_total_count > 0:
            excluded_order_ids: set[str] = set()
            grouped_orders: dict[str, dict[str, Any]] = {}
            for ex in summary.exceptions:
                if not affects_gst_return(ex.code):
                    continue
                order_id = str(ex.metadata.get("order_id") or "").strip()
                sanitized_oid = (
                    sanitize_gst_invoice_number(order_id) if order_id else ""
                )
                if not (
                    order_id
                    and order_id not in included_order_ids
                    and sanitized_oid not in included_order_ids
                ):
                    continue
                excluded_order_ids.add(order_id)
                listed_exception_ids.add(id(ex))
                kind = _sales_problem_kind(ex.code)
                entry = grouped_orders.setdefault(kind, {"ids": [], "first": ""})
                if order_id not in entry["ids"]:
                    entry["ids"].append(order_id)
                if not entry["first"]:
                    entry["first"] = _sentence(ex.narration) or (
                        "The order could not be used for this return."
                    )
            for kind in _SALES_KIND_ORDER:
                reason_entry = grouped_orders.get(kind)
                if reason_entry is not None:
                    orders_excluded_reasons.append(
                        _sales_kind_sentence(
                            kind,
                            list(reason_entry["ids"]),
                            str(reason_entry["first"]),
                        )
                    )
            unexplained_orders = (
                orders_total_count - orders_included_count - len(excluded_order_ids)
            )
            if unexplained_orders > 0 and summary.cancelled_or_unshipped_orders > 0:
                orders_excluded_reasons.append(
                    f"{min(unexplained_orders, summary.cancelled_or_unshipped_orders)} cancelled or "
                    "unshipped order(s) had no GST tax invoice."
                )
    else:
        compile_warnings.append(
            f"No saved sales reconciliation run was found for {month_year_label(period)}."
        )
        if bills:
            if any(
                b.result.posted_to_ledger
                and b.result.safe_end_state == SafeEndState.AUTO_VERIFIED
                and (b.result.eligible_goods_itc + b.result.eligible_services_itc) > z
                for b in eligible_bills
            ):
                compile_exceptions.append(
                    ReconciliationException(
                        source="filing_compiler",
                        code="MISSING_SALES_RUN_FOR_PERIOD",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=z,
                        narration=(
                            f"Purchase bills for {month_year_label(period)} are saved, but no sales "
                            "were reconciled for the month yet. Upload and reconcile your sales files "
                            "before filing."
                        ),
                        metadata={"return_period": period},
                    )
                )

    period_cn_lines, converted_cn_count = _period_credit_note_lines(
        period_credit_notes,
        outward_doc_nos=outward_doc_nos,
    )
    if period_cn_lines:
        outward_lines.extend(period_cn_lines)
    if period_credit_notes:
        # Refunds of earlier orders are in this return, but the month's own sales may be missing.
        has_sales_data = True

    marketplace_sales = _marketplace_sales(store, period, cid)
    marketplace_lines = [line for lines in marketplace_sales.values() for line in lines]
    marketplace_status = store.get_period_marketplace_status(period, company_id=cid)
    marketplace_problems = list(marketplace_status.get("problems") or [])
    marketplace_channels = list(marketplace_status.get("channels") or [])
    marketplace_invoices_total = int(marketplace_status.get("invoices_total") or 0)
    marketplace_invoices_included = int(
        marketplace_status.get("invoices_included") or 0
    )
    if (
        marketplace_lines
        or marketplace_problems
        or marketplace_invoices_total
        or marketplace_channels
    ):
        has_sales_data = True
        no_sales_uploaded = False
    if marketplace_problems:
        for problem in marketplace_problems:
            compile_exceptions.append(problem)
            listed_exception_ids.add(id(problem))
        orders_excluded_reasons.extend(
            _marketplace_reasons(
                marketplace_problems,
                [str(ch.get("channel") or "") for ch in marketplace_channels],
            )
        )
    orders_total_count += marketplace_invoices_total
    orders_included_count += marketplace_invoices_included
    if marketplace_lines:
        for m_line in marketplace_lines:
            recipient = m_line.recipient_gstin.strip().upper()
            if recipient and not validate_gstin(recipient).valid:
                outward_lines.append(
                    m_line.model_copy(update={"supply_kind": "b2c", "recipient_gstin": ""})
                )
            else:
                outward_lines.append(m_line)
        for label, ch_lines in sorted(marketplace_sales.items()):
            if not ch_lines:
                continue
            net_val = z
            net_igst = z
            net_cgst = z
            net_sgst = z
            for line in ch_lines:
                returned = line.supply_kind.strip().lower() in RETURN_KINDS
                sign = Decimal("-1") if returned else Decimal("1")
                net_val = _filing_q(net_val + sign * line.taxable_value)
                net_igst = _filing_q(net_igst + sign * line.igst)
                net_cgst = _filing_q(net_cgst + sign * line.cgst)
                net_sgst = _filing_q(net_sgst + sign * line.sgst)
            portal_steps.append(
                f"{label} sales also belong in Table 14 of GSTR-1. "
                "Lemon does not fill Table 14. Add it on the GST portal: "
                f"value Rs {_rs(net_val)}, IGST Rs {_rs(net_igst)}, "
                f"CGST Rs {_rs(net_cgst)}, SGST Rs {_rs(net_sgst)}."
            )

    if no_sales_uploaded and not request.nil_return_confirmed:
        compile_exceptions.append(
            ReconciliationException(
                source="filing_compiler",
                code="NO_SALES_UPLOADED_FOR_PERIOD",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=z,
                narration=_no_sales_text(month_year_label(period), len(period_credit_notes)),
                metadata={"return_period": period},
            )
        )

    rcm_taxable = z
    rcm_igst_req = z
    rcm_import_services_igst = z
    rcm_cgst_req = z
    rcm_sgst_req = z
    booked_domestic_rcm_i = z
    booked_domestic_rcm_c = z
    booked_domestic_rcm_s = z
    posted_domestic_itc = z
    for stored_bill in eligible_bills:
        res = stored_bill.result
        if res.is_rcm:
            rcm_taxable = _filing_q(rcm_taxable + res.taxable_value)
            rcm_igst_req = _filing_q(rcm_igst_req + res.rcm_igst_payable)
            if res.rcm_kind in {
                ReverseChargeKind.NONE,
                ReverseChargeKind.IMPORT_OF_SERVICES,
            }:
                rcm_import_services_igst = _filing_q(
                    rcm_import_services_igst + res.rcm_igst_payable
                )
            rcm_cgst_req = _filing_q(rcm_cgst_req + res.rcm_cgst_payable)
            rcm_sgst_req = _filing_q(rcm_sgst_req + res.rcm_sgst_payable)
            if res.vendor_gstin.strip():
                booked_domestic_rcm_i = _filing_q(
                    booked_domestic_rcm_i + res.rcm_igst_payable
                )
                booked_domestic_rcm_c = _filing_q(
                    booked_domestic_rcm_c + res.rcm_cgst_payable
                )
                booked_domestic_rcm_s = _filing_q(
                    booked_domestic_rcm_s + res.rcm_sgst_payable
                )
        else:
            posted_domestic_itc = _filing_q(
                posted_domestic_itc + res.eligible_goods_itc + res.eligible_services_itc
            )

    direct_itc_i = z
    direct_itc_c = z
    direct_itc_s = z
    direct_rev_i = z
    direct_rev_c = z
    direct_rev_s = z
    direct_inelig_i = z
    direct_inelig_c = z
    direct_inelig_s = z
    import_itc_i = z
    import_itc_cess = z
    isd_itc_i = z
    isd_itc_c = z
    isd_itc_s = z

    replayed_gstr2b_recon = None
    gstr2b_replay_failed = False
    g2b_run = store.get_latest_gstr2b_run(return_period=period, company_id=cid)
    if g2b_run is None:
        if posted_domestic_itc < z:
            compile_exceptions.append(
                ReconciliationException(
                    source="filing_compiler",
                    code="GSTR2B_NOT_AVAILABLE_FAIL_CLOSED",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=-posted_domestic_itc,
                    narration=(
                        f"Your suppliers' credit notes for {month_year_label(period)} are "
                        f"Rs {_rs(-posted_domestic_itc)} more than the month's GST credit. Upload "
                        "your GST credit file (GSTR-2B), and ask your CA how to give it back."
                    ),
                    metadata={"return_period": period},
                )
            )
        elif posted_domestic_itc > z:
            compile_exceptions.append(
                ReconciliationException(
                    source="filing_compiler",
                    code="GSTR2B_NOT_AVAILABLE_FAIL_CLOSED",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=posted_domestic_itc,
                    narration=(
                        f"Your GST credit file (GSTR-2B) for {month_year_label(period)} is not "
                        "uploaded yet, so Lemon claims no credit from Indian suppliers. Upload it "
                        f"before filing to claim the Rs {_rs(posted_domestic_itc)} credit from your bills."
                    ),
                    metadata={"return_period": period},
                )
            )
    else:
        _stored_recon, raw_gstr2b, _g2b_run_id = g2b_run
        g2b_run_id = _g2b_run_id
        try:
            g2b_doc = parse_gstr2b_json(raw_gstr2b)
            period_bill_ids = {b.bill_id for b in eligible_bills} | {
                b.bill_id for b in prior_period_2b_bills
            }
            cf_ids = set(request.carry_forward_bill_ids)
            all_drafts = store.get_saved_drafts(company_id=cid)
            selected_drafts = [
                d
                for d in all_drafts
                if d.bill_id in period_bill_ids or d.bill_id in cf_ids
            ]
            recon = reconcile_gstr2b(
                g2b_doc,
                selected_drafts,
                brand_state=profile.brand_state,
                brand_gstin=profile.brand_gstin,
                booking_date=as_of_date,
                carry_forward_bill_ids=cf_ids,
                scope_to_return_period=True,
            )
        except Exception as exc:  # fail-closed on corrupt saved JSON
            compile_exceptions.append(
                ReconciliationException(
                    source="filing_compiler",
                    code="GSTR2B_REPLAY_FAILED",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=z,
                    narration=(
                        f"The saved GSTR-2B file for {month_year_label(period)} could not be read "
                        f"again: {exc}. Upload it again before filing."
                    ),
                )
            )
            recon = None
            gstr2b_replay_failed = True
        if recon is not None:
            replayed_gstr2b_recon = recon
            for ex in recon.exceptions:
                if ex.severity in {
                    SafeEndState.HARD_INTEGRITY_BLOCK,
                    SafeEndState.NEEDS_REVIEW,
                }:
                    compile_exceptions.append(ex)
            credit_choice_notes = list(recon.credit_choice_notes)
            compile_warnings.extend(credit_choice_notes)
            heads = recon.gstr3b_table_heads
            h_4a1 = heads.get("4(A)(1)")
            if h_4a1 is not None:
                import_itc_i = _filing_q(h_4a1.igst)
                import_itc_cess = _filing_q(h_4a1.cess)
            h_4a4 = heads.get("4(A)(4)")
            if h_4a4 is not None:
                isd_itc_i = _filing_q(h_4a4.igst)
                isd_itc_c = _filing_q(h_4a4.cgst)
                isd_itc_s = _filing_q(h_4a4.sgst)
            h_4a5 = heads.get("4(A)(5)")
            if h_4a5 is not None:
                direct_itc_i = _filing_q(h_4a5.igst)
                direct_itc_c = _filing_q(h_4a5.cgst)
                direct_itc_s = _filing_q(h_4a5.sgst)
            h_4b = heads.get("4(B)")
            if h_4b is not None:
                direct_rev_i = _filing_q(h_4b.igst)
                direct_rev_c = _filing_q(h_4b.cgst)
                direct_rev_s = _filing_q(h_4b.sgst)
            h_4d1 = heads.get("4(D)(1)")
            if h_4d1 is not None:
                direct_inelig_i = _filing_q(h_4d1.igst)
                direct_inelig_c = _filing_q(h_4d1.cgst)
                direct_inelig_s = _filing_q(h_4d1.sgst)
            extra_rcm_i = z
            extra_rcm_c = z
            extra_rcm_s = z
            h_4a3 = heads.get("4(A)(3)")
            indian_rcm_i_req = max(z, _filing_q(rcm_igst_req - rcm_import_services_igst))
            if h_4a3 is not None:
                extra_rcm_i = max(z, _filing_q(h_4a3.igst - indian_rcm_i_req))
                extra_rcm_c = max(z, _filing_q(h_4a3.cgst - rcm_cgst_req))
                extra_rcm_s = max(z, _filing_q(h_4a3.sgst - rcm_sgst_req))
            g2b_rev_invoices = [
                inv
                for inv in g2b_doc.invoices
                if inv.reverse_charge and inv.itc_available
            ]
            rev_y_i = _filing_q(
                sum((_filing_q(inv.igst) for inv in g2b_rev_invoices), z)
            )
            rev_y_c = _filing_q(
                sum((_filing_q(inv.cgst) for inv in g2b_rev_invoices), z)
            )
            rev_y_s = _filing_q(
                sum((_filing_q(inv.sgst) for inv in g2b_rev_invoices), z)
            )
            extra_rcm_i = max(
                extra_rcm_i,
                max(z, _filing_q(rev_y_i - booked_domestic_rcm_i)),
            )
            extra_rcm_c = max(
                extra_rcm_c,
                max(z, _filing_q(rev_y_c - booked_domestic_rcm_c)),
            )
            extra_rcm_s = max(
                extra_rcm_s,
                max(z, _filing_q(rev_y_s - booked_domestic_rcm_s)),
            )
            if extra_rcm_i > z or extra_rcm_c > z or extra_rcm_s > z:
                rcm_igst_req = _filing_q(rcm_igst_req + extra_rcm_i)
                rcm_cgst_req = _filing_q(rcm_cgst_req + extra_rcm_c)
                rcm_sgst_req = _filing_q(rcm_sgst_req + extra_rcm_s)
                g2b_rcm_taxable_sum = _filing_q(
                    sum(
                        (_filing_q(inv.taxable_value) for inv in g2b_rev_invoices),
                        z,
                    )
                )
                already_counted_book_rcm_taxable = _filing_q(
                    sum(
                        (
                            _filing_q(item.books_taxable)
                            for item in recon.items
                            if item.gstr3b_table == "4(A)(3)"
                            and item.status == GSTR2BMatchStatus.RCM_SELF_ASSESSED
                            and item.supplier_gstin != "FOREIGN_SAAS"
                            and item.books_taxable > z
                        ),
                        z,
                    )
                )
                if g2b_rcm_taxable_sum > z:
                    extra_rcm_taxable = max(
                        z,
                        _filing_q(g2b_rcm_taxable_sum - already_counted_book_rcm_taxable),
                    )
                else:
                    fallback_taxable = _filing_q(
                        sum(
                            (
                                _filing_q(item.gstr2b_taxable)
                                for item in recon.items
                                if item.gstr3b_table == "4(A)(3)"
                            ),
                            z,
                        )
                    )
                    extra_rcm_taxable = max(
                        z,
                        _filing_q(fallback_taxable - already_counted_book_rcm_taxable),
                    )
                if extra_rcm_taxable > z:
                    rcm_taxable = _filing_q(rcm_taxable + extra_rcm_taxable)
                else:
                    compile_exceptions.append(
                        ReconciliationException(
                            source="filing_compiler",
                            code="RCM_TAXABLE_VALUE_MISSING",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=_filing_q(
                                extra_rcm_i + extra_rcm_c + extra_rcm_s
                            ),
                            narration=(
                                "Reverse-charge GST was found in your GST credit file, but the "
                                "taxable value could not be worked out. Check Table 3.1(d) of "
                                "GSTR-3B before filing."
                            ),
                            metadata={"return_period": period},
                        )
                    )

    stored_opening = store.get_opening_credit_ledger(period, company_id=cid)
    eff_open_i = (
        request.opening_itc_igst
        if request.opening_itc_igst is not None
        else stored_opening.opening_itc_igst
    )
    eff_open_c = (
        request.opening_itc_cgst
        if request.opening_itc_cgst is not None
        else stored_opening.opening_itc_cgst
    )
    eff_open_s = (
        request.opening_itc_sgst
        if request.opening_itc_sgst is not None
        else stored_opening.opening_itc_sgst
    )
    if request.persist_opening_itc:
        try:
            store.save_opening_credit_ledger(
                period,
                opening_itc_igst=eff_open_i,
                opening_itc_cgst=eff_open_c,
                opening_itc_sgst=eff_open_s,
                company_id=cid,
                actor="founder",
            )
        except ValueError as exc:
            compile_exceptions.append(
                ReconciliationException(
                    source="filing_compiler",
                    code="INVALID_OPENING_CREDIT_LEDGER",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=z,
                    narration=f"Could not persist opening Electronic Credit Ledger: {exc}",
                )
            )

    if request.auth_mode is not None:
        auth_mode = request.auth_mode
    elif profile.entity_type in {
        EntityType.PRIVATE_LIMITED,
        EntityType.LLP,
        EntityType.OPC,
    }:
        auth_mode = GSPAuthMode.DSC_CLASS3
    else:
        auth_mode = GSPAuthMode.EVC_OTP

    prep_request = GSPFilingPrepareRequest(
        taxpayer_gstin=profile.brand_gstin,
        brand_name=profile.brand_name,
        entity_type=profile.entity_type,
        return_period=period,
        as_of_date=as_of_date,
        aato_inr=profile.prior_fy_turnover_inr,
        auth_mode=auth_mode,
        gstr1_already_filed=request.gstr1_already_filed,
        gstr1a_already_filed=request.gstr1a_already_filed,
        gstr3b_already_filed=request.gstr3b_already_filed,
        outward_lines=outward_lines,
        late_adjustments=request.late_adjustments,
        rcm_taxable_value=rcm_taxable,
        rcm_igst=rcm_igst_req,
        rcm_import_services_igst=rcm_import_services_igst,
        rcm_cgst=rcm_cgst_req,
        rcm_sgst=rcm_sgst_req,
        opening_itc_igst=_filing_q(eff_open_i),
        opening_itc_cgst=_filing_q(eff_open_c),
        opening_itc_sgst=_filing_q(eff_open_s),
        import_goods_itc_igst=import_itc_i,
        import_goods_itc_cess=import_itc_cess,
        isd_itc_igst=isd_itc_i,
        isd_itc_cgst=isd_itc_c,
        isd_itc_sgst=isd_itc_s,
        direct_gstr2b_itc_igst=direct_itc_i,
        direct_gstr2b_itc_cgst=direct_itc_c,
        direct_gstr2b_itc_sgst=direct_itc_s,
        direct_gstr2b_rev_igst=direct_rev_i,
        direct_gstr2b_rev_cgst=direct_rev_c,
        direct_gstr2b_rev_sgst=direct_rev_s,
        direct_gstr2b_inelig_igst=direct_inelig_i,
        direct_gstr2b_inelig_cgst=direct_inelig_c,
        direct_gstr2b_inelig_sgst=direct_inelig_s,
        claimed_itc_override=request.claimed_itc_override,
    )
    prep = prepare_gsp_filing_bundle(prep_request)

    gstr1_errors = validate_gstn_gstr1_payload(prep.gstr1_payload)
    gstr3b_errors = validate_gstn_gstr3b_payload(
        prep.gstr3b_payload,
        inter_sup_negative_txval=prep.inter_sup_negative_txval,
        inter_sup_negative_iamt=prep.inter_sup_negative_iamt,
    )
    gstr1_valid = len(gstr1_errors) == 0
    gstr3b_valid = len(gstr3b_errors) == 0
    gstr1_offline_text = dumps_gstn_gstr1_json(prep.gstr1_payload)
    gstr3b_offline_text = dumps_gstn_gstr3b_json(prep.gstr3b_payload)

    all_exceptions = list(prep.exceptions) + compile_exceptions
    has_hard = (
        prep.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK
        or any(e.severity == SafeEndState.HARD_INTEGRITY_BLOCK for e in compile_exceptions)
        or not gstr1_valid
        or not gstr3b_valid
    )
    has_review = (
        prep.safe_end_state == SafeEndState.NEEDS_REVIEW
        or any(e.severity == SafeEndState.NEEDS_REVIEW for e in compile_exceptions)
        or (no_sales_uploaded and not request.nil_return_confirmed)
    )
    if has_hard:
        final_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif has_review:
        final_state = SafeEndState.NEEDS_REVIEW
    else:
        final_state = SafeEndState.AUTO_VERIFIED

    kept_by_portal = [
        f"Rs {_rs(amount)} {head}"
        for head, amount in (
            ("IGST", prep.negative_liability_igst),
            ("CGST", prep.negative_liability_cgst),
            ("SGST", prep.negative_liability_sgst),
        )
        if amount > z
    ]
    if kept_by_portal:
        portal_steps.append(
            "You had more returns than sales this month. The GST portal keeps "
            f"{' and '.join(kept_by_portal)} and deducts it from the same tax of the next months "
            "by itself."
        )

    all_warnings = list(dict.fromkeys([*prep.warnings, *compile_warnings]))
    plain_english_summary = _honest_filing_summary(
        final_state=final_state,
        period=period,
        prep_summary=prep.plain_english_summary,
        no_sales_uploaded=no_sales_uploaded,
        refunds_count=len(period_credit_notes),
        nil_return_confirmed=request.nil_return_confirmed,
        orders_total_count=orders_total_count,
        orders_included_count=orders_included_count,
        orders_excluded_reasons=orders_excluded_reasons,
        excluded_bill_notes=excluded_bill_notes,
        exceptions=all_exceptions,
        warnings=all_warnings,
        gstr1_valid=gstr1_valid,
        gstr3b_valid=gstr3b_valid,
        portal_steps=portal_steps,
    )
    open_points = _open_points(
        [ex for ex in all_exceptions if id(ex) not in listed_exception_ids],
        plain_english_summary,
    )

    schema_validation = {
        "gstr1_valid": gstr1_valid,
        "gstr3b_valid": gstr3b_valid,
        "gstr1_errors": gstr1_errors,
        "gstr3b_errors": gstr3b_errors,
    }
    return {
        "company_id": cid,
        "period": period,
        "profile": profile,
        "as_of_date": as_of_date,
        "prep": prep,
        "plain_english_summary": plain_english_summary,
        "orders_total_count": orders_total_count,
        "orders_included_count": orders_included_count,
        "orders_excluded_reasons": orders_excluded_reasons,
        "excluded_bill_notes": excluded_bill_notes,
        "eligible_bills": eligible_bills,
        "no_sales_uploaded": no_sales_uploaded,
        "nil_return_confirmed": request.nil_return_confirmed,
        "gstr1_offline_text": gstr1_offline_text,
        "gstr3b_offline_text": gstr3b_offline_text,
        "gstr1_errors": gstr1_errors,
        "gstr3b_errors": gstr3b_errors,
        "gstr1_valid": gstr1_valid,
        "gstr3b_valid": gstr3b_valid,
        "opening_credit_ledger": {
            "igst": _filing_q(eff_open_i),
            "cgst": _filing_q(eff_open_c),
            "sgst": _filing_q(eff_open_s),
        },
        "eff_open_i": eff_open_i,
        "eff_open_c": eff_open_c,
        "eff_open_s": eff_open_s,
        "compile_warnings": compile_warnings,
        "compile_exceptions": compile_exceptions,
        "money_notes": money_notes,
        "portal_steps": portal_steps,
        "credit_choice_notes": credit_choice_notes,
        "all_warnings": all_warnings,
        "final_state": final_state,
        "replayed_gstr2b_recon": replayed_gstr2b_recon,
        "gstr2b_replay_failed": gstr2b_replay_failed,
        "sales_summary": sales_summary_out,
        "sales_recon_date": sales_recon_date_out,
        "sales_run_id": sales_run_id,
        "period_bills": current_period_bills,
        "g2b_run_id": g2b_run_id,
        "rcm_bills_count": rcm_bills_count,
        "has_sales_data": has_sales_data,
        "outward_lines": outward_lines,
        "converted_cn_count": converted_cn_count,
        "period_credit_notes": period_credit_notes,
        "marketplace_sales": marketplace_sales,
        "rcm_taxable": rcm_taxable,
        "rcm_igst_req": rcm_igst_req,
        "rcm_cgst_req": rcm_cgst_req,
        "rcm_sgst_req": rcm_sgst_req,
        "all_exceptions": all_exceptions,
        "open_points": open_points,
        "schema_validation": schema_validation,
    }


@router.post("/api/v1/filing/prepare/{return_period}")
def prepare_unified_filing_endpoint(
    return_period: str,
    payload: UnifiedFilingPrepareRequest | None = None,
) -> JSONResponse:
    """Compile official GSTN GSTR-1 & GSTR-3B JSONs directly from SQLite books for a period."""
    store = get_workspace_store()
    request = payload or UnifiedFilingPrepareRequest()
    try:
        ctx = _compile_period_filing_context(store, return_period, request)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    cid = ctx["company_id"]
    period = ctx["period"]
    profile = ctx["profile"]
    prep = ctx["prep"]
    final_state = ctx["final_state"]
    final_summary = ctx["plain_english_summary"]
    prep_dump = prep.model_dump(mode="json")
    prep_dump["safe_end_state"] = final_state.value
    prep_dump["plain_english_summary"] = final_summary
    prep_dump["warnings"] = list(ctx["all_warnings"])
    prep_dump["exceptions"] = [
        e.model_dump(mode="json") for e in ctx["all_exceptions"]
    ]
    prep_dump["money_notes"] = list(ctx["money_notes"])
    prep_dump["portal_steps"] = list(ctx["portal_steps"])
    response_body: dict[str, Any] = {
        "status": (
            "auto_verified"
            if final_state == SafeEndState.AUTO_VERIFIED
            else "review_draft"
        ),
        "safe_end_state": final_state.value,
        "company_id": cid,
        "return_period": period,
        "taxpayer_gstin": profile.brand_gstin,
        "brand_name": profile.brand_name,
        "plain_english_summary": final_summary,
        "compiled_sources": {
            "sales_run_id": ctx["sales_run_id"],
            "gstr2b_run_id": ctx["g2b_run_id"],
            "purchase_bills_count": len(ctx["period_bills"]),
            "excluded_bills_count": len(ctx["excluded_bill_notes"]),
            "rcm_bills_count": ctx["rcm_bills_count"],
        },
        "has_sales_data": ctx["has_sales_data"],
        "orders_total_count": ctx["orders_total_count"],
        "orders_included_count": ctx["orders_included_count"],
        "orders_excluded_reasons": ctx["orders_excluded_reasons"],
        "excluded_bill_notes": ctx["excluded_bill_notes"],
        "money_notes": list(ctx["money_notes"]),
        "portal_steps": list(ctx["portal_steps"]),
        "credit_choice_notes": list(ctx["credit_choice_notes"]),
        "open_points": list(ctx["open_points"]),
        "nil_return_confirmed": ctx["nil_return_confirmed"],
        "is_nil_return": bool(prep.is_nil_return),
        "outward_lines_count": len(ctx["outward_lines"]),
        "credit_notes_count": ctx["converted_cn_count"],
        "rcm_taxable_value": str(ctx["rcm_taxable"]),
        "rcm_igst": str(ctx["rcm_igst_req"]),
        "rcm_cgst": str(ctx["rcm_cgst_req"]),
        "rcm_sgst": str(ctx["rcm_sgst_req"]),
        "opening_credit_ledger": {
            "igst": str(_filing_q(ctx["eff_open_i"])),
            "cgst": str(_filing_q(ctx["eff_open_c"])),
            "sgst": str(_filing_q(ctx["eff_open_s"])),
        },
        "gstr1_payload": prep.gstr1_payload,
        "gstr3b_payload": prep.gstr3b_payload,
        "gstr1_json": prep.gstr1_payload,
        "gstr3b_json": prep.gstr3b_payload,
        "gstr1_offline_json_text": ctx["gstr1_offline_text"],
        "gstr3b_offline_json_text": ctx["gstr3b_offline_text"],
        "schema_validation": ctx["schema_validation"],
        "gstr1_valid": ctx["gstr1_valid"],
        "gstr3b_valid": ctx["gstr3b_valid"],
        "result": prep_dump,
        "warnings": list(ctx["all_warnings"]),
        "exceptions": [e.model_dump(mode="json") for e in ctx["all_exceptions"]],
    }
    if final_state == SafeEndState.AUTO_VERIFIED and ctx["gstr1_valid"] and ctx["gstr3b_valid"]:
        return JSONResponse(status_code=200, content=response_body)
    return JSONResponse(status_code=422, content=response_body)
