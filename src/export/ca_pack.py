"""CA-ready Tally Prime XML, Zoho Books CSV, GSTR-2B CSV & GSTR-3B JSON export helpers.

Pure export serializer using exact Decimal string formatting (zero AI/HTTP imports,
zero floats, formula-injection sanitized CSV cells, and strict Dr == Cr Tally XML).
"""

from __future__ import annotations

import csv
import hashlib
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from io import StringIO
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from src.schema import (
    GSTCheckResult,
    GSTR2BReconResult,
    PurchaseBillResult,
    Voucher,
)

ZERO = Decimal("0.00")
XML_ILLEGAL_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n", "\x0b", "\x0c")


def _sanitize_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection (=, +, -, @, whitespace controls) on text cells."""
    text = str(value if value is not None else "")
    stripped = text.lstrip()
    if text.startswith(CSV_FORMULA_PREFIXES) or stripped.startswith(CSV_FORMULA_PREFIXES):
        return f"'{text}"
    return text


def _sanitize_xml_text(value: Any) -> str:
    """Strip XML 1.0 illegal control characters and XML-escape safely."""
    raw = str(value if value is not None else "")
    cleaned = XML_ILLEGAL_CONTROL_RE.sub("", raw)
    return xml_escape(cleaned, entities={'"': "&quot;", "'": "&apos;"})


def serialize_gst_check_pack(results: list[GSTCheckResult]) -> dict[str, object]:
    """Serialize GST check results into a CA-ready summary dictionary."""
    return {
        "count": len(results),
        "items": [
            {
                "safe_end_state": r.safe_end_state.value,
                "supply_type": r.supply_type.value,
                "paid_amount": str(r.paid_amount),
                "taxable_value": str(r.taxable_value),
                "gst_rate": str(r.gst_rate),
                "cgst": str(r.cgst),
                "sgst": str(r.sgst),
                "igst": str(r.igst),
                "total_tax": str(r.total_tax),
                "over_tax_risk": str(r.over_tax_risk),
                "warnings": list(r.warnings),
            }
            for r in results
        ],
    }


def export_gst_check_csv(results: list[GSTCheckResult]) -> str:
    """Export GST check results to CSV with exact stringified Decimals."""
    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "safe_end_state",
            "supply_type",
            "paid_amount",
            "taxable_value",
            "gst_rate",
            "cgst",
            "sgst",
            "igst",
            "total_tax",
            "over_tax_risk",
        ]
    )
    for r in results:
        writer.writerow(
            [
                r.safe_end_state.value,
                r.supply_type.value,
                str(r.paid_amount),
                str(r.taxable_value),
                str(r.gst_rate),
                str(r.cgst),
                str(r.sgst),
                str(r.igst),
                str(r.total_tax),
                str(r.over_tax_risk),
            ]
        )
    return buf.getvalue()


def _tally_parent_group(account: str) -> str:
    acc = account.strip()
    low = acc.lower()
    tax_tokens = (
        "cgst",
        "sgst",
        "igst",
        "gst",
        "tds",
    )
    if (
        acc
        in {
            "Output_CGST",
            "Output_SGST",
            "Output_IGST",
            "Output_Cess",
            "RCM_GST_Payable",
            "Sales_Tax_Suspense",
        }
        or acc.startswith("Input_GST_ITC_")
        or acc.startswith("Blocked_ITC_") and "gst" in low
        or any(tok in low for tok in tax_tokens)
    ):
        return "Duties & Taxes"
    if acc in {"Sales_Revenue", "Sales_Returns_RTO"} or acc.startswith("Sales_") or low.startswith(
        "sales "
    ):
        return "Sales Accounts"
    if acc == "Bank_Account" or "bank" in low:
        return "Bank Accounts"
    if "cash" in low:
        return "Cash-in-Hand"
    if acc.startswith("Accounts_Payable") or "payable" in low or acc.startswith("Vendor_"):
        return "Sundry Creditors"
    if acc.startswith("Accounts_Receivable") or "Clearing_Asset" in acc:
        return "Sundry Debtors"
    if (
        acc.startswith("Purchase_")
        or acc.startswith("Inventory_")
        or acc.startswith("Raw_Material")
        or acc.startswith("Packaging_")
        or acc.startswith("COGS")
    ):
        return "Purchase Accounts"
    if "_Suspense" in acc:
        return "Suspense A/c"
    return "Indirect Expenses"


def _is_billwise(account: str) -> bool:
    """Suppliers and customers have bills. A clearing account has none."""
    parent = _tally_parent_group(account)
    return parent in {"Sundry Creditors", "Sundry Debtors"} and "Clearing_Asset" not in account


def _tally_gst_duty_head(account: str, parent: str) -> str:
    low = account.lower()
    if "cess" in low:
        return "Cess"
    if "cgst" in low or "central" in low:
        return "Central Tax"
    if "sgst" in low or "state" in low:
        return "State Tax"
    if "igst" in low or "integrated" in low or "rcm" in low or "gst" in low:
        return "Integrated Tax"
    if parent == "Duties & Taxes":
        return "Integrated Tax"
    return ""


# A bill, and a credit note that corrects one.
_SUPPLIER_VOUCHERS = ("Purchase", "Debit Note")


def _infer_tally_voucher_type(v: Voucher, explicit_voucher_type: str | None) -> str:
    if explicit_voucher_type is not None:
        cleaned = explicit_voucher_type.strip()
        if cleaned and cleaned.lower() != "auto":
            return cleaned
    purpose = v.purpose.lower()
    dr_accounts = [line.account for line in v.lines if line.dr > ZERO]
    cr_accounts = [line.account for line in v.lines if line.cr > ZERO]
    all_accounts = [line.account for line in v.lines]

    if "consolidated sales" in purpose or "settlement summary" in purpose:
        return "Journal"
    if purpose.startswith("supplier credit note"):
        # You owe the supplier less. Tally's "Credit Note" is the other way round: a refund to
        # your own customer.
        return "Debit Note"
    rto_is_credit_note = "rto" in purpose and not any(
        w in purpose for w in ("freight", "charge", "weight", "discrepancy")
    )
    if (
        any(k in purpose for k in ("credit note", "sales return"))
        or rto_is_credit_note
        or any(acc.startswith("Sales_Returns") for acc in all_accounts)
    ):
        return "Credit Note"
    if (
        any(k in purpose for k in ("sale", "shopify", "sales invoice"))
        or any(acc.startswith("Sales_Revenue") for acc in cr_accounts)
    ):
        return "Sales"
    if (
        any(k in purpose for k in ("remittance", "settlement", "payout", "receipt"))
        or (
            any("Bank_Account" in acc for acc in dr_accounts)
            and any(
                ("Clearing" in acc or "Receivable" in acc or "Debtor" in acc)
                for acc in cr_accounts
            )
        )
    ):
        return "Receipt"
    if (
        any(k in purpose for k in ("refund", "payment", "paid", "challan", "deposit"))
        or (
            any("Bank_Account" in acc for acc in cr_accounts)
            and any(
                ("Payable" in acc or "Refund" in acc or "Vendor" in acc or "Creditor" in acc)
                for acc in dr_accounts
            )
        )
    ):
        return "Payment"
    purchase_by_purpose = any(
        k in purpose for k in ("purchase", "bill", "vendor", "rcm", "saas")
    )
    purchase_by_accounts = (
        any(
            acc.startswith(("Input_GST_ITC_", "Purchase_"))
            for acc in dr_accounts
        )
        or any(acc.startswith("Accounts_Payable") for acc in cr_accounts)
    ) and not any("Bank_Account" in acc for acc in cr_accounts)
    if purchase_by_purpose or purchase_by_accounts:
        return "Purchase"
    return "Journal"


def _choose_party_ledger(v: Voucher, resolved_vtype: str) -> str:
    accounts = [line.account for line in v.lines]
    preferred_patterns: dict[str, tuple[str, ...]] = {
        "Sales": ("Clearing_Asset", "Receivable", "Customer", "Debtor", "Bank_Account"),
        "Credit Note": (
            "Customer_Refund",
            "Refund",
            "Receivable",
            "Clearing_Asset",
            "Customer",
            "Debtor",
        ),
        "Purchase": ("Accounts_Payable", "Payable", "Vendor", "Creditor", "Bank_Account"),
        "Debit Note": ("Accounts_Payable", "Payable", "Vendor", "Creditor"),
        "Payment": ("Payable", "Vendor", "Creditor", "Refund", "Clearing_Asset", "Bank_Account"),
        "Receipt": ("Clearing_Asset", "Receivable", "Debtor", "Customer", "Bank_Account"),
        "Journal": ("Payable", "Receivable", "Bank_Account", "Suspense"),
    }
    patterns = preferred_patterns.get(
        resolved_vtype,
        ("Payable", "Receivable", "Clearing_Asset", "Bank_Account"),
    )
    for pattern in patterns:
        for account in accounts:
            if pattern.lower() in account.lower():
                return account
    internal_tokens = (
        "sales_revenue",
        "sales_returns",
        "output_cgst",
        "output_sgst",
        "output_igst",
        "input_gst",
        "input_gst_itc",
    )
    for account in accounts:
        low = account.lower()
        if not any(tok in low for tok in internal_tokens):
            return account
    return accounts[0]


def _extract_tally_voucher_number(
    purpose: str,
    resolved_vtype: str,
    posting_date_str: str,
    idx: int,
) -> str:
    text = purpose.strip()
    match = re.search(
        r"(?i)(?:invoice|inv|credit note|cn|debit note|dn|order|bill|ref)"
        r"\s*(?:no\.?|number)?\s*[:#-]?\s*([A-Za-z0-9][A-Za-z0-9/_\-]{1,31})",
        text,
    )
    if match is None:
        match = re.search(r"#\s*([A-Za-z0-9][A-Za-z0-9/_\-]{1,31})", text)
    if match is not None:
        return match.group(1)
    prefix_map = {
        "Sales": "SAL",
        "Purchase": "PUR",
        "Credit Note": "CN",
        "Debit Note": "DN",
        "Receipt": "RCPT",
        "Payment": "PMT",
        "Journal": "JRNL",
    }
    prefix = prefix_map.get(resolved_vtype, "VCH")
    return f"{prefix}-{posting_date_str}-{idx:04d}"


def _match_bill_result(
    purpose: str,
    sorted_bill_ids: list[str],
    bill_by_id: dict[str, PurchaseBillResult],
) -> PurchaseBillResult | None:
    """Find the PurchaseBillResult referenced by a voucher narration (prefer longest match)."""
    for bill_id in sorted_bill_ids:
        pattern = rf"(?<![A-Za-z0-9_-]){re.escape(bill_id)}(?![A-Za-z0-9_-])"
        if re.search(pattern, purpose):
            return bill_by_id[bill_id]
    return None


def _valid_return_period(raw: str | None) -> str:
    cleaned = (raw or "").strip()
    if len(cleaned) != 6 or not cleaned.isdigit():
        return ""
    month = int(cleaned[:2])
    year = int(cleaned[2:])
    if not (1 <= month <= 12 and 2017 <= year <= 2100):
        return ""
    return cleaned


@dataclass(frozen=True)
class _TallyValidatedVoucher:
    idx: int
    voucher: Voucher
    resolved_vtype: str
    effective_date: date
    tally_date: str
    voucher_number: str
    party_ledger: str
    matched_bill: PurchaseBillResult | None


def export_tally_prime_xml(
    vouchers: list[Voucher],
    *,
    company_name: str = "Lemon Apparel Studio Pvt. Ltd.",
    voucher_type: str | None = None,
    company_id: str = "default",
    return_period: str | None = None,
    bill_results: list[PurchaseBillResult] | None = None,
    brand_gstin: str = "",
) -> str:
    """Generate idempotent Tally Prime XML with LEDGER masters, GUID/REMOTEID and Dr == Cr."""
    safe_company = _sanitize_xml_text(company_name or "Lemon D2C Brand")
    company_slug = (
        re.sub(r"[^a-z0-9]+", "-", (company_id or "default").strip().lower()).strip("-")
        or "default"
    )
    norm_brand_gstin = (brand_gstin or "").strip().upper()
    period_filter = _valid_return_period(return_period)
    bill_by_id = {
        b.bill_id.strip(): b
        for b in (bill_results or [])
        if b.bill_id.strip()
    }
    sorted_bill_ids = sorted(bill_by_id, key=len, reverse=True)

    validated: list[_TallyValidatedVoucher] = []
    for idx, v in enumerate(vouchers, start=1):
        if not v.lines:
            raise ValueError(f"Voucher #{idx} ('{v.purpose}') has zero ledger lines.")
        dr_sum = ZERO
        cr_sum = ZERO
        for line in v.lines:
            if line.dr < ZERO or line.cr < ZERO or (line.dr > ZERO and line.cr > ZERO):
                raise ValueError(
                    f"Invalid Dr/Cr amounts in voucher #{idx} ('{line.account}')."
                )
            dr_sum += line.dr
            cr_sum += line.cr
        if dr_sum != cr_sum or dr_sum <= ZERO:
            raise ValueError(
                f"Unbalanced voucher #{idx} ('{v.purpose}'): Dr={dr_sum} != Cr={cr_sum}."
            )
        resolved_vtype = _infer_tally_voucher_type(v, voucher_type)
        matched_bill = (
            _match_bill_result(v.purpose, sorted_bill_ids, bill_by_id)
            if resolved_vtype in _SUPPLIER_VOUCHERS
            else None
        )
        effective_date = (
            matched_bill.invoice_date
            if matched_bill is not None and matched_bill.invoice_date is not None
            else v.posting_date
        )
        tally_date = effective_date.strftime("%Y%m%d")
        if (
            period_filter
            and f"{effective_date.month:02d}{effective_date.year:04d}" != period_filter
        ):
            continue
        extracted_number = _extract_tally_voucher_number(
            v.purpose, resolved_vtype, tally_date, idx
        )
        if matched_bill is not None:
            voucher_number = (
                matched_bill.invoice_no.strip()
                or matched_bill.bill_id.strip()
                or extracted_number
            )
        else:
            voucher_number = extracted_number
        party_ledger = _choose_party_ledger(v, resolved_vtype)
        validated.append(
            _TallyValidatedVoucher(
                idx=idx,
                voucher=v,
                resolved_vtype=resolved_vtype,
                effective_date=effective_date,
                tally_date=tally_date,
                voucher_number=voucher_number,
                party_ledger=party_ledger,
                matched_bill=matched_bill,
            )
        )

    ledger_names: set[str] = set()
    party_gstins_by_ledger: dict[str, set[str]] = {}
    for entry in validated:
        for line in entry.voucher.lines:
            ledger_names.add(line.account)
        bill = entry.matched_bill
        if (
            entry.resolved_vtype in _SUPPLIER_VOUCHERS
            and bill is not None
            and bill.vendor_gstin.strip()
        ):
            party_gstins_by_ledger.setdefault(entry.party_ledger, set()).add(
                bill.vendor_gstin.strip().upper()
            )

    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<ENVELOPE>",
        "  <HEADER>",
        "    <TALLYREQUEST>Import Data</TALLYREQUEST>",
        "  </HEADER>",
        "  <BODY>",
        "    <IMPORTDATA>",
        "      <REQUESTDESC>",
        "        <REPORTNAME>Vouchers</REPORTNAME>",
        "        <STATICVARIABLES>",
        f"          <SVCURRENTCOMPANY>{safe_company}</SVCURRENTCOMPANY>",
        "        </STATICVARIABLES>",
        "      </REQUESTDESC>",
        "      <REQUESTDATA>",
    ]

    # Structure as in https://help.tallysolutions.com/sample-xml/: ledgers before entries, both
    # with ACTION="Create". "Alter" is only for an entry that is in Tally already.
    for account in sorted(ledger_names):
        parent = _tally_parent_group(account)
        safe_acc = _sanitize_xml_text(account)
        safe_parent = _sanitize_xml_text(parent)
        billwise = "Yes" if _is_billwise(account) else "No"
        parts.extend(
            [
                '        <TALLYMESSAGE xmlns:UDF="TallyUDF">',
                f'          <LEDGER NAME="{safe_acc}" ACTION="Create">',
                f"            <NAME.LIST><NAME>{safe_acc}</NAME></NAME.LIST>",
                f"            <PARENT>{safe_parent}</PARENT>",
                f"            <ISBILLWISEON>{billwise}</ISBILLWISEON>",
                "            <AFFECTSSTOCK>No</AFFECTSSTOCK>",
            ]
        )
        gstin_set = party_gstins_by_ledger.get(account, set())
        if len(gstin_set) == 1:
            safe_gstin = _sanitize_xml_text(next(iter(gstin_set)))
            parts.append(f"            <PARTYGSTIN>{safe_gstin}</PARTYGSTIN>")
        if parent == "Duties & Taxes":
            if "tds" in account.lower():
                parts.append("            <TAXTYPE>TDS</TAXTYPE>")
            else:
                duty_head = _tally_gst_duty_head(account, parent)
                parts.extend(
                    [
                        "            <TAXTYPE>GST</TAXTYPE>",
                        f"            <GSTDUTYHEAD>{_sanitize_xml_text(duty_head)}</GSTDUTYHEAD>",
                    ]
                )
        elif parent in {"Sales Accounts", "Purchase Accounts"}:
            parts.append("            <ISGSTAPPLICABLE>Applicable</ISGSTAPPLICABLE>")
        parts.extend(
            [
                "          </LEDGER>",
                "        </TALLYMESSAGE>",
            ]
        )

    occurrence_counters: dict[tuple[str, ...], int] = {}
    for entry in validated:
        v = entry.voucher
        resolved_vtype = entry.resolved_vtype
        effective_date = entry.effective_date
        tally_date = entry.tally_date
        matched_bill = entry.matched_bill
        voucher_number = entry.voucher_number
        party_ledger = entry.party_ledger
        # The ID leaves out the amounts. With "Overwrite voucher when a voucher with same GUID
        # exists" turned on, Tally then updates a corrected entry instead of adding a second one.
        base_key = (
            company_slug,
            norm_brand_gstin,
            resolved_vtype,
            *(
                ("bill", matched_bill.bill_id.strip())
                if matched_bill is not None
                else (effective_date.isoformat(), voucher_number)
            ),
        )
        occurrence_idx = occurrence_counters.get(base_key, 0) + 1
        occurrence_counters[base_key] = occurrence_idx
        digest_input = "|".join([*base_key, str(occurrence_idx)])
        digest = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()
        guid = f"lemon-{company_slug}-{digest[:24]}"
        safe_guid = _sanitize_xml_text(guid)
        safe_remote = safe_guid
        safe_vtype = _sanitize_xml_text(resolved_vtype)
        safe_narration = _sanitize_xml_text(v.purpose)
        safe_vnum = _sanitize_xml_text(voucher_number)
        safe_party = _sanitize_xml_text(party_ledger)

        parts.extend(
            [
                '        <TALLYMESSAGE xmlns:UDF="TallyUDF">',
                (
                    f'          <VOUCHER REMOTEID="{safe_remote}" VCHTYPE="{safe_vtype}" '
                    'ACTION="Create" OBJVIEW="Accounting Voucher View">'
                ),
                f"            <GUID>{safe_guid}</GUID>",
                f"            <REMOTEID>{safe_remote}</REMOTEID>",
                f"            <DATE>{tally_date}</DATE>",
                f"            <EFFECTIVEDATE>{tally_date}</EFFECTIVEDATE>",
                f"            <VOUCHERTYPENAME>{safe_vtype}</VOUCHERTYPENAME>",
                "            <PERSISTEDVIEW>Accounting Voucher View</PERSISTEDVIEW>",
                "            <ISINVOICE>No</ISINVOICE>",
                f"            <VOUCHERNUMBER>{safe_vnum}</VOUCHERNUMBER>",
                f"            <PARTYLEDGERNAME>{safe_party}</PARTYLEDGERNAME>",
                f"            <NARRATION>{safe_narration}</NARRATION>",
            ]
        )
        against_invoice = (
            matched_bill.against_invoice_no.strip()
            if resolved_vtype == "Debit Note" and matched_bill is not None
            else ""
        )
        safe_bill_ref = _sanitize_xml_text(against_invoice) if against_invoice else safe_vnum
        bill_ref_type = "Agst Ref" if against_invoice else "New Ref"
        if resolved_vtype in _SUPPLIER_VOUCHERS:
            if matched_bill is not None:
                reference = matched_bill.invoice_no.strip()
                ref_date_value = matched_bill.invoice_date or effective_date
                party_gstin_value = matched_bill.vendor_gstin.strip().upper()
            else:
                reference = voucher_number
                ref_date_value = effective_date
                party_gstin_value = ""
            if reference:
                parts.append(
                    f"            <REFERENCE>{_sanitize_xml_text(reference)}</REFERENCE>"
                )
            parts.append(
                f"            <REFERENCEDATE>{ref_date_value.strftime('%Y%m%d')}</REFERENCEDATE>"
            )
            if party_gstin_value:
                parts.append(
                    "            <PARTYGSTIN>"
                    f"{_sanitize_xml_text(party_gstin_value)}"
                    "</PARTYGSTIN>"
                )
        for line in v.lines:
            safe_ledger = _sanitize_xml_text(line.account)
            if line.dr > ZERO:
                deemed = "Yes"
                amount_str = f"-{line.dr}"
            else:
                deemed = "No"
                amount_str = f"{line.cr}"
            party = "Yes" if line.account == party_ledger else "No"
            parts.extend(
                [
                    "            <ALLLEDGERENTRIES.LIST>",
                    f"              <LEDGERNAME>{safe_ledger}</LEDGERNAME>",
                    f"              <ISDEEMEDPOSITIVE>{deemed}</ISDEEMEDPOSITIVE>",
                    f"              <ISPARTYLEDGER>{party}</ISPARTYLEDGER>",
                    f"              <AMOUNT>{amount_str}</AMOUNT>",
                ]
            )
            if _is_billwise(line.account):
                parts.extend(
                    [
                        "              <BILLALLOCATIONS.LIST>",
                        f"                <NAME>{safe_bill_ref}</NAME>",
                        f"                <BILLTYPE>{bill_ref_type}</BILLTYPE>",
                        f"                <AMOUNT>{amount_str}</AMOUNT>",
                        "              </BILLALLOCATIONS.LIST>",
                    ]
                )
            parts.append("            </ALLLEDGERENTRIES.LIST>")
        parts.extend(
            [
                "          </VOUCHER>",
                "        </TALLYMESSAGE>",
            ]
        )

    parts.extend(
        [
            "      </REQUESTDATA>",
            "    </IMPORTDATA>",
            "  </BODY>",
            "</ENVELOPE>",
        ]
    )
    return "\n".join(parts)


def _itc_eligibility_label(bill: PurchaseBillResult) -> str:
    """The credit wording for one bill. A supplier credit note has the same rules, with a minus."""
    if bill.sec_17_5_blocked:
        return "Ineligible - Sec 17(5)"
    if bill.blocked_itc != ZERO:
        return "Ineligible - Other State GST"
    if not bill.posted_to_ledger:
        return "Pending Approval - Hold ITC"
    if bill.is_rcm:
        return "Eligible - RCM Services"
    if bill.eligible_goods_itc != ZERO:
        return "Eligible - Goods"
    if bill.eligible_services_itc != ZERO:
        return "Eligible - Services"
    return "No GST Credit"


def export_zoho_books_bills_csv(
    bills: list[PurchaseBillResult],
    *,
    posted_only: bool = True,
) -> str:
    """Export purchase bills in Zoho Books import format with exact Decimals & formula safety."""
    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Bill Number",
            "Bill Date",
            "Vendor Name",
            "Vendor GSTIN",
            "Category",
            "HSN/SAC",
            "Currency",
            "SubTotal",
            "CGST Amount",
            "SGST Amount",
            "IGST Amount",
            "Total",
            "ITC Eligibility",
            "Safe Status",
        ]
    )
    for b in bills:
        if posted_only and not b.posted_to_ledger:
            continue
        writer.writerow(
            [
                _sanitize_csv_cell(b.invoice_no or b.bill_id),
                b.invoice_date.isoformat() if b.invoice_date else "",
                _sanitize_csv_cell(b.vendor_name),
                _sanitize_csv_cell(b.vendor_gstin),
                _sanitize_csv_cell(b.category.value),
                _sanitize_csv_cell(b.hsn_or_sac),
                _sanitize_csv_cell(b.currency),
                str(b.taxable_value),
                str(b.cgst),
                str(b.sgst),
                str(b.igst),
                str(b.total_amount),
                _sanitize_csv_cell(_itc_eligibility_label(b)),
                _sanitize_csv_cell(b.safe_end_state.value),
            ]
        )
    return buf.getvalue()


def export_gstr2b_recon_csv(recon: GSTR2BReconResult) -> str:
    """Export line-by-line GSTR-2B vs Books reconciliation sheet for CA review."""
    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Match Status",
            "Supplier GSTIN",
            "Supplier Name",
            "Invoice No",
            "Invoice Date",
            "Books Taxable",
            "Books Tax",
            "GSTR-2B Taxable",
            "GSTR-2B Tax",
            "Tax Variance",
            "Safe Claimable ITC",
            "At Risk ITC",
            "Ineligible ITC",
            "Action Required",
        ]
    )
    for item in recon.items:
        writer.writerow(
            [
                _sanitize_csv_cell(item.status.value),
                _sanitize_csv_cell(item.supplier_gstin),
                _sanitize_csv_cell(item.supplier_name),
                _sanitize_csv_cell(item.invoice_no),
                item.invoice_date.isoformat() if item.invoice_date else "",
                str(item.books_taxable),
                str(item.books_tax),
                str(item.gstr2b_taxable),
                str(item.gstr2b_tax),
                str(item.tax_variance),
                str(item.safe_claimable_itc),
                str(item.at_risk_itc),
                str(item.ineligible_itc),
                _sanitize_csv_cell(item.action_required),
            ]
        )
    return buf.getvalue()


def export_gstr3b_ca_summary_json(
    recon: GSTR2BReconResult,
    *,
    brand_gstin: str = "",
    return_period: str = "",
) -> dict[str, Any]:
    """Produce CA-ready GSTR-3B ITC Table 3.1(d) / 4(A) / 4(B) / 4(D)(1) JSON summary."""
    gstin = brand_gstin.strip().upper() or recon.recipient_gstin
    period = return_period.strip() or recon.return_period
    return {
        "schema_version": "1.0",
        "brand_gstin": gstin,
        "return_period": period,
        "safe_end_state": recon.safe_end_state.value,
        "gstr3b_tables": {
            "table_3_1_d_inward_rcm_igst_liability": str(
                recon.rcm_itc_table_4a3 + recon.rcm_itc_table_4a2
            ),
            "table_4_a_2_import_of_services_itc": str(recon.rcm_itc_table_4a2),
            "table_4_a_3_inward_rcm_itc": str(recon.rcm_itc_table_4a3),
            "table_4_a_1_import_of_goods_itc": str(recon.import_goods_itc_table_4a1),
            "table_4_a_4_isd_itc": str(recon.isd_itc_table_4a4),
            "table_4_a_5_all_other_safe_itc": str(recon.safe_claimable_itc_table_4a5),
            "table_4_a_5_all_other_gross_itc": str(
                recon.safe_claimable_itc_table_4a5
                + recon.table_4b1_sec_17_5_reversal
            ),
            "table_4_b_net_itc_reversal": str(recon.net_itc_reversal_table_4b),
            "table_4_b_1_sec_17_5_reversal": str(
                recon.table_4b1_sec_17_5_reversal
            ),
            "table_4_d_1_ineligible_sec_17_5_and_blocked": str(
                recon.ineligible_itc_table_4d1
            ),
        },
        "reconciliation_kpis": {
            "matched_count": recon.matched_count,
            "value_mismatch_count": recon.value_mismatch_count,
            "missing_in_2b_count": recon.missing_in_2b_count,
            "ineligible_count": recon.ineligible_count,
            "only_in_2b_count": recon.only_in_2b_count,
            "rcm_self_assessed_count": recon.rcm_self_assessed_count,
            "at_risk_itc_missing_or_mismatch": str(recon.at_risk_itc_missing_or_mismatch),
            "unbooked_only_in_2b_itc": str(recon.unbooked_only_in_2b_itc),
            "cdnr_net_itc_adjustment": str(recon.cdnr_net_itc_adjustment),
        },
        "vendor_followups_needed": [
            {
                "vendor_name": n.vendor_name,
                "vendor_gstin": n.vendor_gstin,
                "invoice_no": n.invoice_no,
                "stuck_itc": str(n.stuck_itc),
                "issue_status": n.issue_status.value,
                "whatsapp_message": n.whatsapp_message,
            }
            for n in recon.whatsapp_nudges
        ],
        "plain_english_summary": recon.plain_english_summary,
    }
