"""TDS worked out from saved bills, so the total is right without logging anything.

Every booked bill that the register does not have becomes one line in memory. Nothing is stored:
an edit, an Undo or a new bill changes the next answer. Entries logged by hand are never touched,
and they count toward the yearly limits in date order.
Pure symbolic Decimal code: zero AI/HTTP imports, zero floats.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from src.engine.tds import (
    SEC_194C_SINGLE_LIMIT,
    SEC_194H_LIMIT_POST_2025,
    ZERO,
    _q,
    derive_vendor_key,
    indian_fy_for_date,
    indian_quarter_for_date,
    pre_pay_tds_calculation,
    threshold_bucket_for_section,
)
from src.engine.tds_saved_bills import (
    FOREIGN,
    GATEWAY,
    UNSURE,
    UnloggedBill,
    deductee_type_from_pan,
    same_tds_vendor,
)
from src.schemas import (
    EntityType,
    SafeEndState,
    TDSCheckResult,
    TDSDeducteeType,
    TDSRegisterEntryRecord,
    TDSSection,
)
from src.schemas.tds import TDSCaCheck, TDSPrePayCheckRequest

_NO_TDS = {
    "tds_applicable": False,
    "tds_rate": ZERO,
    "tds_amount": ZERO,
    "prior_spend_catchup_tds": ZERO,
    "total_tds_payable": ZERO,
    "tds_deposit_due_date": None,
}


@dataclass
class _Running:
    """One vendor's spend and TDS so far, for the year and for each month."""

    spend: Decimal = ZERO
    tds: Decimal = ZERO
    months: dict[str, tuple[Decimal, Decimal]] = field(default_factory=dict)
    rent: dict[tuple[str, TDSSection], Decimal] = field(default_factory=dict)

    def add(self, section: TDSSection, day: date, spend: Decimal, tds: Decimal) -> None:
        month = f"{day:%m%Y}"
        month_spend, month_tds = self.months.get(month, (ZERO, ZERO))
        self.spend += spend
        self.tds += tds
        self.months[month] = (month_spend + spend, month_tds + tds)
        self.rent[(month, section)] = self.rent.get((month, section), ZERO) + spend

    def _rent_before(self, section: TDSSection, day: date) -> Decimal:
        # Since April 2025 the rent limit counts one month. Before that it counted the year.
        by_month = day >= date(2025, 4, 1)
        return _q(
            sum(
                (
                    amount
                    for (month, kind), amount in self.rent.items()
                    if kind == section and (not by_month or month == f"{day:%m%Y}")
                ),
                ZERO,
            )
        )

    def before(self, section: TDSSection, day: date) -> dict[str, Decimal]:
        month_spend, month_tds = self.months.get(f"{day:%m%Y}", (ZERO, ZERO))
        is_rent = section in {TDSSection.SEC_194I_PLANT, TDSSection.SEC_194I_LAND}
        return {
            "prior_fy_spend_inr": _q(self.spend),
            "prior_tds_deducted_inr": _q(self.tds),
            "prior_month_spend_inr": _q(month_spend),
            "prior_month_tds_deducted_inr": _q(month_tds),
            "prior_194i_plant_spend_inr": (
                self._rent_before(TDSSection.SEC_194I_PLANT, day) if is_rent else ZERO
            ),
            "prior_194i_land_spend_inr": (
                self._rent_before(TDSSection.SEC_194I_LAND, day) if is_rent else ZERO
            ),
        }


@dataclass
class _Vendor:
    """One vendor under one yearly limit: what is logged, and what is only saved."""

    name: str
    pan: str
    gstin: str
    bucket: str
    bills: list[tuple[UnloggedBill, TDSSection]] = field(default_factory=list)
    entries: list[TDSRegisterEntryRecord] = field(default_factory=list)

    def is_same(self, name: str, pan: str, gstin: str) -> bool:
        return same_tds_vendor(self.name, self.pan, self.gstin, name, pan, gstin)


def register_entry_from(
    result: TDSCheckResult,
    *,
    entry_id: str,
    company_id: str,
    section: TDSSection,
    deductee_type: TDSDeducteeType,
    vendor_key: str,
    vendor_name: str,
    vendor_pan: str,
    vendor_gstin: str,
    invoice_no: str,
    invoice_date: date,
    invoice_taxable_inr: Decimal,
    prior_fy_spend_inr: Decimal,
    created_at: str = "",
    from_bill_id: str = "",
) -> TDSRegisterEntryRecord:
    """One register line from a worked-out payment."""
    return TDSRegisterEntryRecord(
        entry_id=entry_id,
        company_id=company_id,
        financial_year=indian_fy_for_date(invoice_date),
        return_period=f"{invoice_date:%m%Y}",
        quarter=indian_quarter_for_date(invoice_date),
        invoice_date=invoice_date,
        invoice_no=invoice_no,
        vendor_key=vendor_key,
        vendor_name=vendor_name,
        vendor_pan=vendor_pan,
        vendor_gstin=vendor_gstin,
        deductee_type=deductee_type,
        section_enum=section,
        section_code=result.section_code,
        threshold_bucket=threshold_bucket_for_section(section),
        challan_281_code=result.challan_281_section_code,
        challan_281_major_head=result.challan_281_major_head,
        tds_return_form=result.tds_return_form,
        invoice_taxable_inr=invoice_taxable_inr,
        gst_amount_inr=result.gst_forward_charge_18,
        gross_invoice_inr=result.gross_invoice_inr,
        prior_fy_spend_inr=prior_fy_spend_inr,
        new_fy_cumulative_spend_inr=result.new_fy_cumulative_spend_inr,
        tds_applicable=result.tds_applicable,
        tds_rate=result.tds_rate,
        tds_amount_inr=result.tds_amount,
        catchup_tds_inr=result.prior_spend_catchup_tds,
        total_tds_payable_inr=result.total_tds_payable,
        net_payable_to_vendor_inr=result.net_payable_to_vendor,
        rcm_igst_inr=result.rcm_igst_18,
        sec_206aa_applied=result.sec_206aa_applied,
        sec_195_dtaa_review_required=result.sec_195_dtaa_review_required,
        tds_deposit_due_date=result.tds_deposit_due_date,
        form_26q_due_date=result.form_26q_due_date,
        safe_end_state=result.safe_end_state,
        warnings=result.warnings,
        plain_english_summary=result.plain_english_summary,
        created_at=created_at,
        from_bill_id=from_bill_id,
    )


def _group_by_vendor(
    bills: Sequence[UnloggedBill], entries: Sequence[TDSRegisterEntryRecord]
) -> list[_Vendor]:
    vendors: list[_Vendor] = []
    for bill in bills:
        section = bill.section
        if section is None or not bill.is_booked or bill.is_goods or bill.doubt in {GATEWAY, UNSURE}:
            continue
        who = (bill.vendor_name, bill.vendor_pan, bill.vendor_gstin)
        if not bill.section_is_remembered and section != TDSSection.SEC_195:
            # What the founder logged for this vendor beats Lemon's guess.
            logged = {
                entry.section_enum
                for entry in entries
                if entry.threshold_bucket not in {"194Q", "195"}
                and same_tds_vendor(
                    *who, entry.vendor_name, entry.vendor_pan, entry.vendor_gstin
                )
            }
            if len(logged) == 1:
                section = next(iter(logged))
        bucket = threshold_bucket_for_section(section)
        vendor = next((v for v in vendors if v.bucket == bucket and v.is_same(*who)), None)
        if vendor is None:
            vendor = _Vendor(*who, bucket)
            vendor.entries = [
                entry
                for entry in entries
                if entry.threshold_bucket == bucket
                and vendor.is_same(entry.vendor_name, entry.vendor_pan, entry.vendor_gstin)
            ]
            vendors.append(vendor)
        vendor.bills.append((bill, section))
    return vendors


def live_tds_entries(
    bills: Sequence[UnloggedBill],
    entries: Sequence[TDSRegisterEntryRecord],
    *,
    company_id: str,
    entity_type: EntityType,
    prior_fy_turnover_inr: Decimal,
) -> tuple[TDSRegisterEntryRecord, ...]:
    """The register lines that the booked bills of one financial year stand for, oldest first."""

    def work_out(
        so_far: _Running,
        section: TDSSection,
        *,
        name: str,
        pan: str,
        gstin: str,
        kind: TDSDeducteeType,
        day: date,
        taxable: Decimal,
        gst_rate: Decimal,
    ) -> TDSCheckResult:
        return pre_pay_tds_calculation(
            TDSPrePayCheckRequest(
                section=section,
                vendor_name=name or "Supplier",
                vendor_pan=pan,
                vendor_gstin=gstin,
                deductee_type=kind,
                invoice_date=day,
                invoice_taxable_inr=taxable,
                gst_rate=gst_rate,
            ),
            entity_type=entity_type,
            prior_fy_turnover_inr=prior_fy_turnover_inr,
            **so_far.before(section, day),
        )

    lines: list[TDSRegisterEntryRecord] = []
    for vendor in _group_by_vendor(bills, entries):
        everything, only_logged = _Running(), _Running()
        steps: list[tuple[date, int, str, TDSRegisterEntryRecord | tuple[UnloggedBill, TDSSection]]]
        steps = [(e.invoice_date, 0, e.entry_id, e) for e in vendor.entries]
        steps += [(b.invoice_date, 1, b.bill_id, (b, section)) for b, section in vendor.bills]
        for day, _, _, step in sorted(steps, key=lambda one: one[:3]):
            if isinstance(step, TDSRegisterEntryRecord):
                section = step.section_enum
                missed = ZERO
                if everything.spend != only_logged.spend and step.invoice_taxable_inr > ZERO:
                    # Saved bills before it can put a logged payment over the limit.
                    asked = {
                        "name": step.vendor_name,
                        "pan": step.vendor_pan,
                        "gstin": step.vendor_gstin,
                        "kind": step.deductee_type,
                        "day": day,
                        "taxable": step.invoice_taxable_inr,
                        "gst_rate": ZERO,
                    }
                    full = work_out(everything, section, **asked)  # type: ignore[arg-type]
                    alone = work_out(only_logged, section, **asked)  # type: ignore[arg-type]
                    missed = _q(full.total_tds_payable - alone.total_tds_payable)
                    if missed > ZERO:
                        lines.append(
                            step.model_copy(
                                update={
                                    "entry_id": f"bills-{step.entry_id}",
                                    "invoice_taxable_inr": ZERO,
                                    "gst_amount_inr": ZERO,
                                    "gross_invoice_inr": ZERO,
                                    "tds_applicable": True,
                                    "tds_rate": full.tds_rate,
                                    "tds_amount_inr": ZERO,
                                    "catchup_tds_inr": missed,
                                    "total_tds_payable_inr": missed,
                                    "net_payable_to_vendor_inr": ZERO,
                                    "tds_deposit_due_date": full.tds_deposit_due_date,
                                    "form_26q_due_date": full.form_26q_due_date,
                                    "safe_end_state": SafeEndState.NEEDS_REVIEW,
                                    "plain_english_summary": (
                                        "With your saved bills this vendor is over the limit, so "
                                        "more TDS is due than was logged for this payment."
                                    ),
                                    "from_bill_id": step.entry_id,
                                }
                            )
                        )
                spend = step.invoice_taxable_inr
                everything.add(section, day, spend, step.total_tds_payable_inr + max(missed, ZERO))
                only_logged.add(section, day, spend, step.total_tds_payable_inr)
                continue
            bill, section = step
            kind = (
                TDSDeducteeType.FOREIGN_NON_RESIDENT
                if section == TDSSection.SEC_195
                else deductee_type_from_pan(bill.vendor_pan)
            )
            before = _q(everything.spend)
            result = work_out(
                everything,
                section,
                name=bill.vendor_name,
                pan=bill.vendor_pan,
                gstin=bill.vendor_gstin,
                kind=kind,
                day=day,
                taxable=bill.taxable_inr,
                gst_rate=bill.gst_rate,
            )
            if section == TDSSection.SEC_195:
                # The tax treaty decides the rate. A CA answers that, so there is no amount.
                result = result.model_copy(
                    update={
                        **_NO_TDS,
                        "net_payable_to_vendor": result.gross_invoice_inr,
                        "sec_195_dtaa_review_required": True,
                        "safe_end_state": SafeEndState.NEEDS_REVIEW,
                        "plain_english_summary": (
                            "Foreign payment. Ask your CA which tax treaty rate applies."
                        ),
                    }
                )
            everything.add(section, day, bill.taxable_inr, result.total_tds_payable)
            key, pan = derive_vendor_key(bill.vendor_name, bill.vendor_pan, bill.vendor_gstin)
            lines.append(
                register_entry_from(
                    result,
                    entry_id=f"bill-{bill.bill_id}",
                    company_id=company_id,
                    section=section,
                    deductee_type=kind,
                    vendor_key=key,
                    vendor_name=bill.vendor_name,
                    vendor_pan=pan,
                    vendor_gstin=bill.vendor_gstin,
                    invoice_no=bill.invoice_no,
                    invoice_date=day,
                    invoice_taxable_inr=bill.taxable_inr,
                    prior_fy_spend_inr=before,
                    from_bill_id=bill.bill_id,
                )
            )
    lines.sort(key=lambda line: (line.invoice_date, line.entry_id))
    return tuple(lines)


_CA_LINES = (
    (
        FOREIGN,
        "Foreign payments",
        "TDS on these depends on the tax treaty, so Lemon adds no amount. Ask your CA which rate "
        "applies.",
        ZERO,
    ),
    (
        GATEWAY,
        "Payment gateway fees",
        "The gateway keeps its fee before it pays you. Ask your CA once whether you need to "
        "deduct TDS on it.",
        SEC_194H_LIMIT_POST_2025,
    ),
    (
        UNSURE,
        "Other services",
        "Lemon cannot tell what kind of payment these are. Check them once and it remembers.",
        SEC_194C_SINGLE_LIMIT,
    ),
)


def ca_checks(bills: Sequence[UnloggedBill]) -> tuple[TDSCaCheck, ...]:
    """Bills left out of the total, one line per kind. Small yearly amounts are not worth asking."""
    found: list[TDSCaCheck] = []
    for kind, title, detail, limit in _CA_LINES:
        by_vendor: dict[str, list[UnloggedBill]] = {}
        for bill in bills:
            if bill.is_booked and not bill.is_goods and bill.doubt == kind:
                key, _ = derive_vendor_key(bill.vendor_name, bill.vendor_pan, bill.vendor_gstin)
                by_vendor.setdefault(key, []).append(bill)
        worth_asking = [
            own for own in by_vendor.values() if sum((b.taxable_inr for b in own), ZERO) > limit
        ]
        if worth_asking:
            listed = [bill for own in worth_asking for bill in own]
            found.append(
                TDSCaCheck.model_validate(
                    {
                        "kind": kind,
                        "title": title,
                        "detail": detail,
                        "vendor_names": tuple(own[0].vendor_name for own in worth_asking),
                        "bill_count": len(listed),
                        "billed_inr": _q(sum((bill.taxable_inr for bill in listed), ZERO)),
                    }
                )
            )
    return tuple(found)
