"""Domain FastAPI router: banking endpoints."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, UploadFile
from fastapi.responses import JSONResponse


from src.ai.bank_triage import attach_bank_suspense_suggestions
from src.ai.banking_feed import BankingFeedClient
from src.engine.bank_recon import reconcile_bank_statement
from src.engine.gstp_pod import check_policy_1_2_1_isolation, evaluate_gstp_pod
from src.ingest.bank_csv import (
    MAX_BANK_CSV_BYTES,
    infer_opening_balance,
    load_sample_bank_bundle,
    parse_bank_statement_csv,
)
from src.ingest.excel_xlsx import (
    ExcelParseError,
    MAX_XLSX_BYTES,
    spreadsheet_bytes_to_csv,
)
from src.schema import (
    BankMatchStatus,
    BankRailType,
    BankReconRequest,
    BankReconResult,
    BankReconRunRecord,
    GSTPPodRequest,
    MAX_SAFE_MONEY,
    Policy121CheckRequest,
    SafeEndState,
)



from src.api.deps import (
    get_workspace_store,
    _safe_response,
)

from src.api.routers.bills import _bill_upload_error
from src.db.migrations import date_to_return_period

router = APIRouter()

MAX_LINES_LISTED = 200
_NEEDS_A_LOOK = {BankMatchStatus.UNMATCHED_SUSPENSE, BankMatchStatus.UTR_AMOUNT_MISMATCH}


def _with_saved_flows(payload: BankReconRequest) -> BankReconRequest:
    """Add the payouts and bills Lemon has saved for the statement's dates."""
    if payload.statement_csv.strip():
        rows, errors = parse_bank_statement_csv(payload.statement_csv)
    else:
        rows, errors = list(payload.rows), []
    if errors or not rows:
        return payload  # the check itself reports what is wrong with the statement
    days = [row.txn_date for row in rows]
    flows = get_workspace_store().bank_flows_for(min(days), max(days))
    return payload.model_copy(update={"expected_flows": list(flows)})


def _lines_to_check(run: BankReconRunRecord) -> BankReconRunRecord:
    """A saved check without its matched lines, so a long statement stays small to send."""
    if run.result is None:
        return run
    lines = tuple(line for line in run.result.lines if line.status in _NEEDS_A_LOOK)
    lines = lines[:MAX_LINES_LISTED]
    listed = {line.txn_id for line in lines}
    result = run.result.model_copy(
        update={
            "lines": lines,
            "trial_balance": (),
            "suspense_suggestions": tuple(
                hint for hint in run.result.suspense_suggestions if hint.txn_id in listed
            ),
        }
    )
    return run.model_copy(update={"result": result})


@router.get("/api/v1/banking/sample-bundle")
def banking_sample_bundle_endpoint() -> dict[str, Any]:
    """Return Dec 2026 HDFC bank CSV, expected D2C flows, and 2-GSTP Pod queue."""
    return load_sample_bank_bundle()


@router.post("/api/v1/banking/reconcile")
def banking_reconcile_endpoint(payload: BankReconRequest) -> JSONResponse:
    """Reconcile bank statement CSV/rows against UTRs and post balanced Dr == Cr ledger."""
    if payload.rail == BankRailType.CORPORATE_CONNECTED_BANKING_WEBHOOK:
        bf_client = BankingFeedClient(base_url=payload.provider_host)
        b_mode, b_host, bf_exs = bf_client.fetch_statement_or_simulate(
            account_masked=payload.account_masked,
            execute_live=payload.execute_live,
        )
        return _safe_response(
            BankReconResult(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                brand_name=payload.brand_name.strip(),
                bank_name=payload.bank_name.strip(),
                rail=payload.rail,
                banking_mode=b_mode,
                provider_host=b_host,
                books_balanced=True,
                exceptions=tuple(bf_exs),
                plain_english_summary=(
                    bf_exs[0].narration
                    if bf_exs
                    else "Live bank sync is disabled; upload a bank CSV statement."
                ),
            )
        )

    if payload.rail == BankRailType.CSV_STATEMENT_UPLOAD and not payload.expected_flows:
        payload = _with_saved_flows(payload)
    res = reconcile_bank_statement(payload)
    res = attach_bank_suspense_suggestions(res)
    if payload.persist_audit and res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        get_workspace_store().record_audit_event(
            entity_type="bank_recon",
            entity_id=f"{payload.bank_name.strip()}:{payload.account_masked.strip()}",
            action="bank_recon_verified",
            actor="founder",
            detail=(
                f"{res.banking_mode}: matched {res.matched_count}/{res.rows_processed} rows, "
                f"closing balance Rs {res.computed_closing_balance} (Dr == Cr)."
            ),
        )
    if res.rows_processed > 0:
        parsed_rows = list(payload.rows)
        if not parsed_rows and payload.statement_csv.strip():
            parsed_rows, _parse_errs = parse_bank_statement_csv(payload.statement_csv)
        period = (
            date_to_return_period(max(row.txn_date for row in parsed_rows))
            if parsed_rows
            else None
        )
        get_workspace_store().save_bank_recon_run(
            res,
            opening_balance=payload.opening_balance,
            return_period=period,
        )
    return _safe_response(res)


@router.post("/api/v1/banking/upload-csv")
async def banking_upload_csv_endpoint(
    file: Annotated[UploadFile, File()],
    opening_balance: Annotated[str | None, Form()] = None,
    brand_name: Annotated[str, Form()] = "Lemon Apparel Studio Pvt. Ltd.",
    bank_name: Annotated[str, Form()] = "HDFC Bank",
) -> JSONResponse:
    """Upload a Top-6 Indian bank statement (.csv or .xlsx) and verify exact balances & UTRs."""
    filename = (file.filename or "statement.csv").strip()
    ext = Path(filename).suffix.lower()
    ct = (file.content_type or "").split(";", 1)[0].strip().lower()
    if ext not in {".csv", ".tsv", ".txt", ".xls", ".xlsx"}:
        return _bill_upload_error(
            f"Unsupported bank file extension '{ext or filename}'. Upload a .csv or .xlsx statement."
        )
    allowed_mimes = {
        "text/csv",
        "text/tab-separated-values",
        "application/csv",
        "text/plain",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/octet-stream",
    }
    if ct and ct not in allowed_mimes:
        return _bill_upload_error(
            f"Unsupported MIME type '{ct}'. Upload a valid .csv or .xlsx bank statement."
        )

    is_excel = ext in {".xls", ".xlsx"}
    size_limit = MAX_XLSX_BYTES if is_excel else MAX_BANK_CSV_BYTES
    raw_bytes = await file.read(size_limit + 1)
    if not raw_bytes:
        return _bill_upload_error("Uploaded bank statement file is empty.")
    if len(raw_bytes) > size_limit:
        limit_mb = "15 MB" if is_excel else "5 MB"
        return _bill_upload_error(f"Uploaded bank statement exceeds {limit_mb} limit.")

    if is_excel:
        try:
            converted = spreadsheet_bytes_to_csv(raw_bytes)
        except ExcelParseError as exc:
            return _bill_upload_error(str(exc))
        csv_text = converted.csv_text
    else:
        csv_text = raw_bytes.decode("utf-8-sig", errors="replace")
    return save_bank_statement(
        csv_text, opening_balance=opening_balance, brand_name=brand_name, bank_name=bank_name
    )


def save_bank_statement(
    csv_text: str,
    *,
    opening_balance: str | None = None,
    brand_name: str = "",
    bank_name: str = "Bank Statement",
) -> JSONResponse:
    """Check a statement's balances, match its lines to the books and save the result."""
    rows, errs = parse_bank_statement_csv(csv_text)
    if not rows:
        return _bill_upload_error(
            errs[0] if errs else "Bank statement CSV contained zero transaction rows."
        )

    raw_open = "" if opening_balance is None else opening_balance.strip()
    if raw_open == "" or raw_open.lower() == "auto":
        inferred = infer_opening_balance(rows)
        open_dec = inferred if inferred is not None else Decimal("0.00")
    else:
        try:
            open_dec = Decimal(raw_open)
        except Exception:
            return _bill_upload_error("Opening balance must be a valid Rupee number.")
    if not open_dec.is_finite() or abs(open_dec) > MAX_SAFE_MONEY:
        return _bill_upload_error("Opening balance must be a valid Rupee number.")

    days = [row.txn_date for row in rows]
    flows = get_workspace_store().bank_flows_for(min(days), max(days))
    req = BankReconRequest(
        expected_flows=list(flows),
        brand_name=brand_name,
        bank_name=bank_name,
        rail=BankRailType.CSV_STATEMENT_UPLOAD,
        opening_balance=open_dec,
        statement_csv=csv_text,
        persist_audit=False,
    )
    res = reconcile_bank_statement(req)
    res = attach_bank_suspense_suggestions(res)
    period = date_to_return_period(max(row.txn_date for row in rows))
    get_workspace_store().save_bank_recon_run(
        res,
        opening_balance=open_dec,
        return_period=period,
    )
    return _safe_response(res)


@router.get("/api/v1/banking/runs")
def banking_runs_endpoint(
    company_id: str | None = None,
    return_period: str = "",
    limit: int = 20,
) -> JSONResponse:
    """List saved bank statement reconciliation runs newest-first."""
    try:
        runs = get_workspace_store().list_bank_recon_runs(
            company_id=company_id,
            return_period=return_period,
            limit=limit,
        )
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(
        status_code=200,
        content={
            "count": len(runs),
            "runs": [_lines_to_check(run).model_dump(mode="json") for run in runs],
        },
    )


@router.post("/api/v1/pod/evaluate", include_in_schema=False, deprecated=True, tags=["internal-ops"])
def gstp_pod_evaluate_endpoint(payload: GSTPPodRequest) -> JSONResponse:
    """Evaluate 2-GSTP Salaried Pod staffing, crunch hours, Rs 5,999 economics & legal scope."""
    return _safe_response(evaluate_gstp_pod(payload))


@router.post("/api/v1/pod/policy-121-check", include_in_schema=False, deprecated=True, tags=["internal-ops"])
def policy_121_check_endpoint(payload: Policy121CheckRequest) -> JSONResponse:
    """Audit Shopify Policy 1.2.1 billing isolation between Tier 1 App and Tier 2 Direct B2B."""
    return _safe_response(check_policy_1_2_1_isolation(payload))
