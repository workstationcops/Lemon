"""Domain FastAPI router: filing endpoints."""
from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

from src import app_control
from src.db.migrations import normalize_return_period
from src.db.store import WorkspaceStore, resolve_default_db_path
from src.engine.gst import validate_gstin
from src.engine.gsp_bridge import (
    load_sample_gsp_bundle,
    prepare_gsp_filing_bundle,
    recompute_ims_to_gstr2b,
)
from src.engine.reconcile_sales import sanitize_gst_invoice_number
from src.export.gstn_gstr1 import (
    dumps_gstn_gstr1_json,
    validate_gstn_gstr1_payload,
)
from src.export.gstn_gstr3b import (
    dumps_gstn_gstr3b_json,
    validate_gstn_gstr3b_payload,
)
from src.engine.gstr2b import reconcile_gstr2b
from src.engine.reconcile_sales import STATE_CODE_TO_GST_PREFIX
from src.ingest.gstr2b_json import (
    parse_gstr2b_json,
)
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    EntityType,
    GSPAuthMode,
    GSPFilingPrepareRequest,
    GSPOutwardSupplyLine,
    GSTR2BMatchStatus,
    IMSRecomputeRequest,
    OpeningCreditLedgerUpdateRequest,
    ReconciliationException,
    SafeEndState,
    StoredPurchaseBill,
    TriageBucket,
    UnifiedFilingPrepareRequest,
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


def _excluded_bill_note(stored_bill: StoredPurchaseBill) -> str:
    """Plain-English note explaining why one bill was left out of the return/exports."""
    result = stored_bill.result
    draft = stored_bill.draft
    vendor = result.vendor_name.strip() or draft.vendor_name.strip() or stored_bill.bill_id
    invoice = result.invoice_no.strip() or draft.invoice_no.strip() or "no invoice number"
    total = _filing_q(result.total_amount if result.total_amount > Decimal("0.00") else draft.total_amount)
    hard_exc = next(
        (e for e in result.exceptions if e.severity == SafeEndState.HARD_INTEGRITY_BLOCK),
        None,
    )
    reason_exc = hard_exc or (result.exceptions[0] if result.exceptions else None)
    if reason_exc is not None:
        reason = f"{reason_exc.code} — {reason_exc.narration.strip()}"
    else:
        reason = (
            result.plain_english_summary.strip()
            or "waiting for your approval before it can be booked"
        )
    return (
        f"Bill {stored_bill.bill_id} ({vendor}, invoice {invoice}, Rs {total}) was left out of "
        f"this return: {reason} Fix it in To-Do and prepare again."
    )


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
) -> str:
    """Derive the founder summary strictly from the FINAL safe end-state."""
    if final_state == SafeEndState.HARD_INTEGRITY_BLOCK:
        if not gstr1_valid or not gstr3b_valid:
            return (
                f"Filing blocked for {period}: the official GSTN JSON schema check failed. "
                "Fix the highlighted data before these files can be used."
            )
        hard_exceptions = [
            e for e in exceptions if e.severity == SafeEndState.HARD_INTEGRITY_BLOCK
        ]
        first = hard_exceptions[0] if hard_exceptions else None
        detail = f" {first.narration.strip()}" if first and first.narration.strip() else ""
        return (
            f"Filing blocked for {period}: fix {max(len(hard_exceptions), 1)} integrity "
            f"error(s) before these GST files can be used.{detail}"
        )

    if final_state == SafeEndState.NEEDS_REVIEW:
        parts: list[str] = []
        if no_sales_uploaded and not nil_return_confirmed:
            parts.append(
                "No sales uploaded for this month yet. Upload your sales CSVs, or confirm if this is a Nil return."
            )
        elif orders_total_count > 0 and orders_excluded_reasons:
            parts.append(
                f"{orders_included_count} of {orders_total_count} orders included in this return. "
                f"{len(orders_excluded_reasons)} order issue(s) were left out or flagged — review the reasons before filing."
            )
        if excluded_bill_notes:
            parts.append(
                f"{len(excluded_bill_notes)} purchase bill(s) were left out of this return until fixed."
            )
        if any(
            e.code == "INVALID_BUYER_GSTIN_TREATED_B2CS" for e in exceptions
        ):
            parts.append(
                "A mistyped customer GSTIN was safely filed as B2C (B2CS) without B2B credit; "
                "fix or confirm the buyer GSTIN before filing."
            )
        if not parts:
            review_count = sum(
                1 for e in exceptions if e.severity == SafeEndState.NEEDS_REVIEW
            )
            parts.append(
                f"Draft prepared for {period}, but {review_count or len(warnings) or 1} "
                "item(s) need review before filing."
            )
        return " ".join(parts)

    if no_sales_uploaded:
        return (
            f"Nil return confirmed for {period}: no sales uploaded, and GSTR-1/GSTR-3B passed "
            "schema validation with Rs 0.00 tax."
        )
    return prep_summary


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
    as_of_date = request.as_of_date or date.today()
    compile_exceptions: list[ReconciliationException] = []
    compile_warnings: list[str] = []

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

    if sales_run is not None:
        summary, recon_date, _run_id = sales_run
        sales_summary_out = summary
        sales_recon_date_out = recon_date
        sales_run_id = _run_id
        orders_total_count = summary.total_orders
        no_sales_uploaded = summary.total_orders == 0
        for ex in summary.exceptions:
            if ex.severity in {
                SafeEndState.HARD_INTEGRITY_BLOCK,
                SafeEndState.NEEDS_REVIEW,
            }:
                compile_exceptions.append(ex)
        for raw_line in summary.outward_lines:
            recipient = raw_line.recipient_gstin.strip().upper()
            if recipient:
                gstin_check = validate_gstin(recipient)
                if not gstin_check.valid:
                    compile_exceptions.append(
                        ReconciliationException(
                            source="filing_compiler",
                            code="INVALID_BUYER_GSTIN_TREATED_B2CS",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=_filing_q(
                                raw_line.cgst + raw_line.sgst + raw_line.igst
                            ),
                            narration=(
                                f"Order {raw_line.doc_no} has an invalid customer GSTIN "
                                f"'{recipient}' ({gstin_check.error}). It was filed safely as "
                                "B2C (B2CS) without B2B credit; fix or confirm the buyer GSTIN "
                                "in Shopify before filing."
                            ),
                            metadata={
                                "order_id": raw_line.doc_no,
                                "recipient_gstin": recipient,
                            },
                        )
                    )
                    outward_lines.append(
                        raw_line.model_copy(
                            update={"supply_kind": "b2c", "recipient_gstin": ""}
                        )
                    )
                    included_order_ids.add(raw_line.doc_no)
                    continue
            outward_lines.append(raw_line)
            included_order_ids.add(raw_line.doc_no)
        for cn in summary.credit_notes:
            state_code = normalize_state_code(cn.buyer_state)
            if state_code not in STATE_CODE_TO_GST_PREFIX:
                continue
            outward_lines.append(
                GSPOutwardSupplyLine(
                    doc_no=cn.credit_note_no,
                    doc_date=cn.credit_note_date,
                    supply_kind="cdnr_credit_note",
                    recipient_gstin=cn.buyer_gstin.strip().upper(),
                    place_of_supply=STATE_CODE_TO_GST_PREFIX.get(state_code, "27"),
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
                            "Legacy saved sales summary has no per-invoice outward lines; "
                            f"reconstructed an aggregated B2C line for Rs {leg_tax} output GST "
                            "from the trial balance. Re-run sales reconciliation for invoice-level GSTR-1."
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
            for ex in summary.exceptions:
                order_id = str(ex.metadata.get("order_id") or "").strip()
                sanitized_oid = (
                    sanitize_gst_invoice_number(order_id) if order_id else ""
                )
                if (
                    order_id
                    and order_id not in included_order_ids
                    and sanitized_oid not in included_order_ids
                ):
                    excluded_order_ids.add(order_id)
                    reason = ex.narration.strip() or f"{ex.code} on order {order_id}"
                    if reason not in orders_excluded_reasons:
                        orders_excluded_reasons.append(reason)
            unexplained_orders = (
                orders_total_count - orders_included_count - len(excluded_order_ids)
            )
            if unexplained_orders > 0 and summary.cancelled_or_unshipped_orders > 0:
                orders_excluded_reasons.append(
                    f"{min(unexplained_orders, summary.cancelled_or_unshipped_orders)} cancelled or unshipped order(s) did not produce a GST tax invoice."
                )
    else:
        compile_warnings.append(
            f"No saved sales reconciliation run found for {period}."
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
                            f"Purchase bills exist in {period} but no sales reconciliation run was "
                            "saved for this period. Reconcile Shopify sales before filing."
                        ),
                        metadata={"return_period": period},
                    )
                )

    marketplace_lines = store.get_period_marketplace_outward_lines(
        period, company_id=cid
    )
    if marketplace_lines:
        has_sales_data = True
        no_sales_uploaded = False
        mkt_docs: set[str] = set()
        for m_line in marketplace_lines:
            recipient = m_line.recipient_gstin.strip().upper()
            if recipient and not validate_gstin(recipient).valid:
                compile_exceptions.append(
                    ReconciliationException(
                        source="filing_compiler",
                        code="INVALID_BUYER_GSTIN_TREATED_B2CS",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=_filing_q(m_line.cgst + m_line.sgst + m_line.igst),
                        narration=(
                            f"Marketplace invoice {m_line.doc_no} has an invalid customer GSTIN "
                            f"'{recipient}'. It was filed safely as B2C (B2CS) without B2B credit."
                        ),
                        metadata={"order_id": m_line.doc_no, "recipient_gstin": recipient},
                    )
                )
                outward_lines.append(
                    m_line.model_copy(update={"supply_kind": "b2c", "recipient_gstin": ""})
                )
            else:
                outward_lines.append(m_line)
            if m_line.doc_no:
                mkt_docs.add(m_line.doc_no)
        orders_total_count += len(mkt_docs)
        orders_included_count += len(mkt_docs)

    if no_sales_uploaded and not request.nil_return_confirmed:
        compile_exceptions.append(
            ReconciliationException(
                source="filing_compiler",
                code="NO_SALES_UPLOADED_FOR_PERIOD",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=z,
                narration=(
                    "No sales uploaded for this month yet. Upload your sales CSVs, or "
                    "confirm if this is a Nil return."
                ),
                metadata={"return_period": period},
            )
        )

    rcm_taxable = z
    rcm_igst_req = z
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
    if request.ims_records is None:
        g2b_run = store.get_latest_gstr2b_run(return_period=period, company_id=cid)
        if g2b_run is None:
            if posted_domestic_itc > z:
                compile_exceptions.append(
                    ReconciliationException(
                        source="filing_compiler",
                        code="GSTR2B_NOT_AVAILABLE_FAIL_CLOSED",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=posted_domestic_itc,
                        narration=(
                            f"No GSTR-2B run exists for {period}; claiming Rs 0.00 GSTR-2B ITC "
                            "under Rule 36(4) fail-closed until GSTR-2B is uploaded and reconciled."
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
                        narration=f"Saved GSTR-2B JSON for {period} could not be replayed: {exc}",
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
                if h_4a3 is not None:
                    extra_rcm_i = max(z, _filing_q(h_4a3.igst - rcm_igst_req))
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
                                    "GSTR-2B reverse-charge tax was found but the real taxable "
                                    "value could not be derived; review RCM Table 3.1(d) before filing."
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
        ims_records=request.ims_records or [],
        claimed_itc_override=request.claimed_itc_override,
    )
    prep = prepare_gsp_filing_bundle(prep_request)

    gstr1_errors = validate_gstn_gstr1_payload(prep.gstr1_payload)
    gstr3b_errors = validate_gstn_gstr3b_payload(prep.gstr3b_payload)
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

    all_warnings = list(dict.fromkeys([*prep.warnings, *compile_warnings]))
    plain_english_summary = _honest_filing_summary(
        final_state=final_state,
        period=period,
        prep_summary=prep.plain_english_summary,
        no_sales_uploaded=no_sales_uploaded,
        nil_return_confirmed=request.nil_return_confirmed,
        orders_total_count=orders_total_count,
        orders_included_count=orders_included_count,
        orders_excluded_reasons=orders_excluded_reasons,
        excluded_bill_notes=excluded_bill_notes,
        exceptions=all_exceptions,
        warnings=all_warnings,
        gstr1_valid=gstr1_valid,
        gstr3b_valid=gstr3b_valid,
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
        "rcm_taxable": rcm_taxable,
        "rcm_igst_req": rcm_igst_req,
        "rcm_cgst_req": rcm_cgst_req,
        "rcm_sgst_req": rcm_sgst_req,
        "all_exceptions": all_exceptions,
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
