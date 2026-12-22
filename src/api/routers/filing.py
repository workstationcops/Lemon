"""Domain FastAPI router: filing endpoints."""
from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse


from src.ai.gsp_client import GSPClient
from src.db.migrations import normalize_return_period
from src.db.store import WorkspaceStore
from src.engine.gsp_bridge import (
    load_sample_gsp_bundle,
    prepare_gsp_filing_bundle,
    recompute_ims_to_gstr2b,
    validate_gsp_submission,
)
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
    GSPReturnType,
    GSPSubmitRequest,
    GSPSubmitResult,
    GSTR2BMatchStatus,
    IMSRecomputeRequest,
    OpeningCreditLedgerUpdateRequest,
    ReconciliationException,
    SafeEndState,
    TriageBucket,
    UnifiedFilingPrepareRequest,
)



from src.api.deps import (
    get_workspace_store,
    _safe_response,
)

router = APIRouter()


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


@router.post("/api/v1/gsp/stage-or-file")
def gsp_stage_or_file_endpoint(payload: GSPSubmitRequest) -> JSONResponse:
    """Stage or file ONLY founder-approved returns via official GSP HTTPS API (or Rs 0 Sandbox)."""
    prep_req = GSPFilingPrepareRequest(
        taxpayer_gstin=payload.taxpayer_gstin,
        brand_name=payload.brand_name,
        entity_type=payload.entity_type,
        return_period=payload.return_period,
        as_of_date=payload.as_of_date,
        aato_inr=payload.aato_inr,
        auth_mode=payload.auth_mode,
        gstr1_already_filed=payload.gstr1_already_filed,
        gstr1a_already_filed=payload.gstr1a_already_filed,
        gstr3b_already_filed=payload.gstr3b_already_filed,
        outward_lines=payload.outward_lines,
        late_adjustments=payload.late_adjustments,
        rcm_taxable_value=payload.rcm_taxable_value,
        rcm_igst=payload.rcm_igst,
        ims_records=payload.ims_records,
        claimed_itc_override=payload.claimed_itc_override,
    )
    prep = prepare_gsp_filing_bundle(prep_req)
    gate_blocks = validate_gsp_submission(
        prep, payload.return_type, payload.explicit_founder_approval
    )
    if gate_blocks:
        blocked = GSPSubmitResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            return_type=payload.return_type,
            taxpayer_gstin=prep.taxpayer_gstin,
            return_period=prep.return_period,
            auth_mode=payload.auth_mode,
            mode="blocked",
            cost_inr=Decimal("0.00"),
            exceptions=tuple(gate_blocks),
            plain_english_summary=gate_blocks[0].narration,
        )
        return _safe_response(blocked)

    if payload.return_type == GSPReturnType.IMS_SAVE:
        body_payload: dict[str, Any] = {
            "gstin": prep.taxpayer_gstin,
            "ret_period": prep.return_period,
            "ims_summary": prep.ims_summary.model_dump(mode="json"),
        }
    elif payload.return_type == GSPReturnType.GSTR1:
        body_payload = prep.gstr1_payload
    elif payload.return_type == GSPReturnType.GSTR1A:
        body_payload = prep.gstr1a_payload or {}
    else:
        body_payload = prep.gstr3b_payload

    client = GSPClient()
    mode, host, ref_id, exec_exs = client.submit_return(
        return_type=payload.return_type,
        taxpayer_gstin=prep.taxpayer_gstin,
        return_period=prep.return_period,
        auth_mode=payload.auth_mode,
        payload=body_payload,
        execute_live=payload.execute_live,
    )

    if mode != "blocked" and payload.persist_audit:
        get_workspace_store().record_audit_event(
            entity_type="gsp_filing",
            entity_id=f"{prep.taxpayer_gstin}:{prep.return_period}",
            action="gsp_return_staged",
            actor="founder",
            detail=(
                f"{mode} staged {payload.return_type.value.upper()} ({prep.return_period}) "
                f"via {payload.auth_mode.value} — Ref: {ref_id}."
            ),
        )

    has_hard = any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exec_exs)
    warnings = list(
        ex.narration for ex in exec_exs if ex.severity == SafeEndState.NEEDS_REVIEW
    )
    if (
        payload.return_type == GSPReturnType.IMS_SAVE
        and prep.ims_summary.no_action_risk_count > 0
    ):
        warnings.append(
            f"IMS saved with {prep.ims_summary.no_action_risk_count} unrecognized bill(s) still on 'No Action' "
            "(risk of GSTN auto-accepting on the 14th)."
        )
    if has_hard or mode == "blocked":
        final_state = SafeEndState.HARD_INTEGRITY_BLOCK
        summary = exec_exs[0].narration if exec_exs else "GSP submission blocked."
    elif warnings:
        final_state = SafeEndState.NEEDS_REVIEW
        summary = warnings[0]
    else:
        final_state = SafeEndState.AUTO_VERIFIED
        summary = (
            f"Staged {payload.return_type.value.upper()} for {prep.return_period} safely in "
            f"{mode} ({host}). Reference: {ref_id}."
        )

    res = GSPSubmitResult(
        safe_end_state=final_state,
        return_type=payload.return_type,
        taxpayer_gstin=prep.taxpayer_gstin,
        return_period=prep.return_period,
        auth_mode=payload.auth_mode,
        mode=mode,
        arn_or_reference_id=ref_id,
        gsp_provider_host=host,
        cost_inr=Decimal("0.00"),
        warnings=tuple(warnings),
        exceptions=tuple(exec_exs),
        payload_preview=body_payload,
        plain_english_summary=summary,
    )
    return _safe_response(res)


def _filing_q(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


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
    has_sales_data = sales_run is not None
    sales_run_id = ""
    g2b_run_id = ""
    rcm_bills_count = sum(1 for b in bills if b.result.is_rcm)
    outward_lines: list[GSPOutwardSupplyLine] = []
    converted_cn_count = 0
    sales_summary_out = None
    sales_recon_date_out = None

    if sales_run is not None:
        summary, recon_date, _run_id = sales_run
        sales_summary_out = summary
        sales_recon_date_out = recon_date
        sales_run_id = _run_id
        for ex in summary.exceptions:
            if ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK:
                compile_exceptions.append(ex)
        outward_lines.extend(summary.outward_lines)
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
    else:
        compile_warnings.append(
            f"No saved sales reconciliation run found for {period}."
        )
        if bills:
            if any(
                b.result.posted_to_ledger
                and b.result.safe_end_state == SafeEndState.AUTO_VERIFIED
                and (b.result.eligible_goods_itc + b.result.eligible_services_itc) > z
                for b in bills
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

    rcm_taxable = z
    rcm_igst_req = z
    rcm_cgst_req = z
    rcm_sgst_req = z
    booked_domestic_rcm_i = z
    booked_domestic_rcm_c = z
    booked_domestic_rcm_s = z
    posted_domestic_itc = z
    for stored_bill in bills:
        res = stored_bill.result
        if not res.posted_to_ledger or res.safe_end_state != SafeEndState.AUTO_VERIFIED:
            continue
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
                period_bill_ids = {b.bill_id for b in bills}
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
    )
    if has_hard:
        final_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif has_review:
        final_state = SafeEndState.NEEDS_REVIEW
    else:
        final_state = SafeEndState.AUTO_VERIFIED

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
        "final_state": final_state,
        "replayed_gstr2b_recon": replayed_gstr2b_recon,
        "gstr2b_replay_failed": gstr2b_replay_failed,
        "sales_summary": sales_summary_out,
        "sales_recon_date": sales_recon_date_out,
        "sales_run_id": sales_run_id,
        "period_bills": bills,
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
    prep_dump = prep.model_dump(mode="json")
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
        "plain_english_summary": prep.plain_english_summary,
        "compiled_sources": {
            "sales_run_id": ctx["sales_run_id"],
            "gstr2b_run_id": ctx["g2b_run_id"],
            "purchase_bills_count": len(ctx["period_bills"]),
            "rcm_bills_count": ctx["rcm_bills_count"],
        },
        "has_sales_data": ctx["has_sales_data"],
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
        "warnings": list(prep.warnings) + list(ctx["compile_warnings"]),
        "exceptions": [e.model_dump(mode="json") for e in ctx["all_exceptions"]],
    }
    if final_state == SafeEndState.AUTO_VERIFIED and ctx["gstr1_valid"] and ctx["gstr3b_valid"]:
        return JSONResponse(status_code=200, content=response_body)
    return JSONResponse(status_code=422, content=response_body)
