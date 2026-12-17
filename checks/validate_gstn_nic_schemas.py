"""Formal Draft 2020-12 GSTN/NIC JSON Schema gate with positive and negative checks."""

from __future__ import annotations

import copy
import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from src.engine.gsp_bridge import prepare_gsp_filing_bundle
from src.engine.multichannel import (
    generate_einvoice_irn_preflight,
    validate_nic_einvoice_v1_1_payload,
)
from src.export.gstn_gstr1 import (
    dumps_gstn_gstr1_json,
    validate_gstn_gstr1_payload,
)
from src.export.gstn_gstr3b import (
    dumps_gstn_gstr3b_json,
    validate_gstn_gstr3b_payload,
)
from src.schema import (
    EInvoiceDocType,
    EInvoiceLineItem,
    EInvoicePreFlightRequest,
    EInvoiceSupplyCategory,
    EntityType,
    GSPAuthMode,
    GSPFilingPrepareRequest,
    GSPOutwardSupplyLine,
)

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_DIR = Path(__file__).resolve().parent / "schemas"
GSTR1_SCHEMA_PATH = SCHEMA_DIR / "gstn_gstr1_v3_2_2.schema.json"
GSTR3B_SCHEMA_PATH = SCHEMA_DIR / "gstn_gstr3b.schema.json"
NIC_EINVOICE_SCHEMA_PATH = SCHEMA_DIR / "nic_einvoice_v1_1.schema.json"

ZERO = Decimal("0.00")


def _load_validator(schema_path: Path) -> Draft202012Validator:
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _schema_errors(
    validator: Draft202012Validator, payload: dict[str, Any]
) -> list[str]:
    errors: list[str] = []
    for err in sorted(
        validator.iter_errors(payload),
        key=lambda e: [str(part) for part in e.absolute_path],
    ):
        loc = ".".join(str(part) for part in err.absolute_path) or "<root>"
        errors.append(f"{loc}: {err.message}")
    return errors


def _parse_gstn_json(json_text: str) -> dict[str, Any]:
    """Parse serialized GSTN JSON with exact Decimal numbers (no float drift)."""
    parsed = json.loads(json_text, parse_float=Decimal, parse_int=int)
    if not isinstance(parsed, dict):
        raise ValueError("Serialized GSTN payload root must be a JSON object.")
    return parsed


def _line(**kwargs: object) -> GSPOutwardSupplyLine:
    defaults: dict[str, object] = {
        "doc_no": "INV-1",
        "supply_kind": "b2c",
        "recipient_gstin": "",
        "place_of_supply": "27",
        "hsn_code": "610910",
        "taxable_value": Decimal("1000.00"),
        "cgst": ZERO,
        "sgst": ZERO,
        "igst": ZERO,
        "doc_date": date(2026, 12, 5),
    }
    defaults.update(kwargs)
    return GSPOutwardSupplyLine(**defaults)  # type: ignore[arg-type]


def build_rich_gsp_bundle() -> tuple[dict[str, Any], dict[str, Any]]:
    """Build rich GSTR-1 & GSTR-3B payloads exercising every major table."""
    lines = [
        _line(
            doc_no="INV-B2B-01",
            supply_kind="b2b",
            recipient_gstin="24ABCDE1234F1Z6",
            place_of_supply="24",
            hsn_code="610910",
            taxable_value=Decimal("50000.00"),
            igst=Decimal("9000.00"),
            quantity=Decimal("50"),
            doc_date=date(2026, 12, 5),
        ),
        _line(
            doc_no="INV-B2B-02",
            supply_kind="b2b",
            recipient_gstin="27AABCP3322K1ZI",
            place_of_supply="27",
            hsn_code="610910",
            taxable_value=Decimal("100000.00"),
            cgst=Decimal("2500.00"),
            sgst=Decimal("2500.00"),
            quantity=Decimal("100"),
            doc_date=date(2026, 12, 6),
        ),
        _line(
            doc_no="INV-B2CL-01",
            supply_kind="b2c",
            recipient_gstin="",
            place_of_supply="29",
            hsn_code="610910",
            taxable_value=Decimal("150000.00"),
            igst=Decimal("27000.00"),
            quantity=Decimal("75"),
            doc_date=date(2026, 12, 7),
        ),
        _line(
            doc_no="INV-B2CS-INTRA-01",
            supply_kind="b2c",
            recipient_gstin="",
            place_of_supply="27",
            hsn_code="610910",
            taxable_value=Decimal("2000.00"),
            cgst=Decimal("100.00"),
            sgst=Decimal("100.00"),
            quantity=Decimal("2"),
            doc_date=date(2026, 12, 8),
        ),
        _line(
            doc_no="INV-B2CS-INTER-01",
            supply_kind="b2c",
            recipient_gstin="",
            place_of_supply="29",
            hsn_code="610910",
            taxable_value=Decimal("1500.00"),
            igst=Decimal("75.00"),
            quantity=Decimal("1"),
            doc_date=date(2026, 12, 8),
        ),
        _line(
            doc_no="CN-2627-01",
            supply_kind="cdnr_credit_note",
            recipient_gstin="27AABCP3322K1ZI",
            place_of_supply="27",
            hsn_code="610910",
            taxable_value=Decimal("1000.00"),
            cgst=Decimal("25.00"),
            sgst=Decimal("25.00"),
            quantity=Decimal("1"),
            doc_date=date(2026, 12, 9),
        ),
        _line(
            doc_no="DN-2627-01",
            supply_kind="cdnr_debit_note",
            recipient_gstin="24ABCDE1234F1Z6",
            place_of_supply="24",
            hsn_code="610910",
            taxable_value=Decimal("500.00"),
            igst=Decimal("90.00"),
            quantity=Decimal("1"),
            doc_date=date(2026, 12, 9),
        ),
        _line(
            doc_no="CN-B2CL-01",
            supply_kind="cdnur_credit_note",
            recipient_gstin="",
            place_of_supply="29",
            hsn_code="610910",
            cdnur_typ="B2CL",
            taxable_value=Decimal("120000.00"),
            igst=Decimal("21600.00"),
            quantity=Decimal("60"),
            doc_date=date(2026, 12, 10),
        ),
        _line(
            doc_no="EXP-WOP-01",
            supply_kind="exp_wop",
            recipient_gstin="",
            place_of_supply="96",
            hsn_code="610910",
            taxable_value=Decimal("50000.00"),
            igst=ZERO,
            quantity=Decimal("25"),
            doc_date=date(2026, 12, 10),
        ),
        _line(
            doc_no="EXP-WP-01",
            supply_kind="exp_wp",
            recipient_gstin="",
            place_of_supply="96",
            hsn_code="610910",
            taxable_value=Decimal("25000.00"),
            igst=ZERO,
            quantity=Decimal("12"),
            doc_date=date(2026, 12, 11),
        ),
    ]
    req = GSPFilingPrepareRequest(
        brand_name="Lemon Apparel Studio Pvt. Ltd.",
        taxpayer_gstin="27AABCL1234C1Z4",
        entity_type=EntityType.PRIVATE_LIMITED,
        return_period="122026",
        as_of_date=date(2027, 1, 10),
        aato_inr=Decimal("60000000.00"),
        auth_mode=GSPAuthMode.DSC_CLASS3,
        outward_lines=lines,
        cancelled_doc_nos=["INV-CANCEL-77"],
        rcm_taxable_value=Decimal("10000.00"),
        rcm_igst=Decimal("1800.00"),
        opening_itc_igst=Decimal("5000.00"),
        opening_itc_cgst=Decimal("2000.00"),
        opening_itc_sgst=Decimal("2000.00"),
        import_goods_itc_igst=Decimal("3000.00"),
        isd_itc_igst=Decimal("1000.00"),
        isd_itc_cgst=Decimal("500.00"),
        isd_itc_sgst=Decimal("500.00"),
        direct_gstr2b_itc_igst=Decimal("4000.00"),
        direct_gstr2b_itc_cgst=Decimal("3000.00"),
        direct_gstr2b_itc_sgst=Decimal("3000.00"),
        direct_gstr2b_rev_igst=Decimal("500.00"),
        direct_gstr2b_rev_cgst=Decimal("200.00"),
        direct_gstr2b_rev_sgst=Decimal("200.00"),
        direct_gstr2b_inelig_igst=Decimal("300.00"),
        direct_gstr2b_inelig_cgst=Decimal("100.00"),
        direct_gstr2b_inelig_sgst=Decimal("100.00"),
        export_zero_rated_taxable=Decimal("75000.00"),
        nil_exempt_taxable=Decimal("3000.00"),
        non_gst_taxable=Decimal("1000.00"),
    )
    res = prepare_gsp_filing_bundle(req)
    return res.gstr1_payload, res.gstr3b_payload


def _build_nic_scenarios() -> list[tuple[str, dict[str, Any]]]:
    scenarios: list[tuple[str, dict[str, Any]]] = [
        (
            "interstate_b2b_igst",
            {
                "brand_name": "Aura Botanics Pvt Ltd",
                "supplier_gstin": "27AABCL1234C1Z4",
                "supplier_state": "MH",
                "buyer_name": "Blinkit Commerce Pvt Ltd",
                "buyer_gstin": "06AABCG1234R1ZI",
                "buyer_state": "HR",
                "doc_no": "INV-2627-001",
                "doc_date": date(2026, 12, 10),
                "as_of_date": date(2026, 12, 12),
                "current_fy_aato_inr": Decimal("120000000.00"),
                "max_prior_fy_aato_since_2017_inr": Decimal("120000000.00"),
                "supply_category": EInvoiceSupplyCategory.B2B,
                "items": [
                    EInvoiceLineItem(
                        description="Cotton Tee",
                        hsn_code="610910",
                        quantity=Decimal("10"),
                        unit="PCS",
                        taxable_value=Decimal("10000.00"),
                        gst_rate_pct=Decimal("5.00"),
                        igst=Decimal("500.00"),
                    )
                ],
            },
        ),
        (
            "intrastate_b2b_cgst_sgst",
            {
                "brand_name": "Aura Botanics Pvt Ltd",
                "supplier_gstin": "27AABCL1234C1Z4",
                "supplier_state": "MH",
                "buyer_name": "Pune Retail LLP",
                "buyer_gstin": "27AABCP3322K1ZI",
                "buyer_state": "MH",
                "doc_no": "INV-2627-002",
                "doc_date": date(2026, 12, 11),
                "as_of_date": date(2026, 12, 12),
                "current_fy_aato_inr": Decimal("120000000.00"),
                "max_prior_fy_aato_since_2017_inr": Decimal("120000000.00"),
                "supply_category": EInvoiceSupplyCategory.B2B,
                "items": [
                    EInvoiceLineItem(
                        description="Soap Bar",
                        hsn_code="340111",
                        quantity=Decimal("5"),
                        unit="PCS",
                        taxable_value=Decimal("5000.00"),
                        gst_rate_pct=Decimal("5.00"),
                        cgst=Decimal("125.00"),
                        sgst=Decimal("125.00"),
                    )
                ],
            },
        ),
        (
            "credit_note_crn",
            {
                "brand_name": "Aura Botanics Pvt Ltd",
                "supplier_gstin": "27AABCL1234C1Z4",
                "supplier_state": "MH",
                "buyer_name": "Blinkit Commerce Pvt Ltd",
                "buyer_gstin": "06AABCG1234R1ZI",
                "buyer_state": "HR",
                "doc_type": EInvoiceDocType.CRN,
                "doc_no": "CN-2627-001",
                "doc_date": date(2026, 12, 11),
                "as_of_date": date(2026, 12, 12),
                "current_fy_aato_inr": Decimal("120000000.00"),
                "max_prior_fy_aato_since_2017_inr": Decimal("120000000.00"),
                "supply_category": EInvoiceSupplyCategory.B2B,
                "items": [
                    EInvoiceLineItem(
                        description="Cotton Tee Return",
                        hsn_code="610910",
                        quantity=Decimal("1"),
                        unit="PCS",
                        taxable_value=Decimal("1000.00"),
                        gst_rate_pct=Decimal("5.00"),
                        igst=Decimal("50.00"),
                    )
                ],
            },
        ),
    ]
    payloads: list[tuple[str, dict[str, Any]]] = []
    for label, kwargs in scenarios:
        res = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest(**kwargs)  # type: ignore[arg-type]
        )
        if res.nic_schema_payload is None:
            raise RuntimeError(
                f"NIC E-Invoice preflight produced no payload for {label}: "
                f"{res.plain_english_summary}"
            )
        payloads.append((label, res.nic_schema_payload))
    return payloads


def validate_all_gstn_nic_schemas() -> list[str]:
    """Return schema gate errors (empty list means all positive + negative checks passed)."""
    errors: list[str] = []
    gstr1_validator = _load_validator(GSTR1_SCHEMA_PATH)
    gstr3b_validator = _load_validator(GSTR3B_SCHEMA_PATH)
    nic_validator = _load_validator(NIC_EINVOICE_SCHEMA_PATH)

    try:
        gstr1_payload, gstr3b_payload = build_rich_gsp_bundle()
    except Exception as exc:
        return [f"Failed to build rich GSP filing bundle: {type(exc).__name__}: {exc}"]

    # Positive GSTR-1 validation on serialized official JSON.
    gstr1_json = dumps_gstn_gstr1_json(gstr1_payload)
    gstr1_parsed = _parse_gstn_json(gstr1_json)
    gstr1_schema_errors = _schema_errors(gstr1_validator, gstr1_parsed)
    gstr1_semantic_errors = validate_gstn_gstr1_payload(gstr1_parsed)
    errors.extend(f"GSTR-1 schema: {e}" for e in gstr1_schema_errors)
    errors.extend(f"GSTR-1 semantic: {e}" for e in gstr1_semantic_errors)

    # Richness assertions so the positive cases genuinely exercise every table.
    richness_g1 = [
        ("b2b", bool(gstr1_parsed.get("b2b"))),
        ("b2cl", bool(gstr1_parsed.get("b2cl"))),
        (
            "b2cs intra+inter",
            {row.get("sply_ty") for row in gstr1_parsed.get("b2cs", [])}
            >= {"INTRA", "INTER"},
        ),
        ("cdnr", bool(gstr1_parsed.get("cdnr"))),
        ("cdnur", bool(gstr1_parsed.get("cdnur"))),
        ("exp", bool(gstr1_parsed.get("exp"))),
        ("hsn_b2b", bool(gstr1_parsed.get("hsn", {}).get("hsn_b2b"))),
        ("hsn_b2c", bool(gstr1_parsed.get("hsn", {}).get("hsn_b2c"))),
        ("doc_issue", bool(gstr1_parsed.get("doc_issue", {}).get("doc_det"))),
    ]
    for name, ok in richness_g1:
        if not ok:
            errors.append(f"GSTR-1 rich fixture missing populated section: {name}")

    # Positive GSTR-3B validation on serialized official JSON.
    gstr3b_json = dumps_gstn_gstr3b_json(gstr3b_payload)
    gstr3b_parsed = _parse_gstn_json(gstr3b_json)
    gstr3b_schema_errors = _schema_errors(gstr3b_validator, gstr3b_parsed)
    gstr3b_semantic_errors = validate_gstn_gstr3b_payload(gstr3b_parsed)
    errors.extend(f"GSTR-3B schema: {e}" for e in gstr3b_schema_errors)
    errors.extend(f"GSTR-3B semantic: {e}" for e in gstr3b_semantic_errors)

    itc_avl = gstr3b_parsed.get("itc_elg", {}).get("itc_avl", [])
    richness_g3b = [
        ("osup_det", bool(gstr3b_parsed.get("sup_details", {}).get("osup_det"))),
        (
            "inter_sup unreg",
            bool(gstr3b_parsed.get("inter_sup", {}).get("unreg_details")),
        ),
        (
            "itc eligible",
            any(
                any(Decimal(str(row.get(k, 0))) > ZERO for k in ("iamt", "camt", "samt"))
                for row in itc_avl
            ),
        ),
        (
            "itc reversed",
            any(
                any(
                    Decimal(str(row.get(k, 0))) > ZERO
                    for k in ("iamt", "camt", "samt")
                )
                for row in gstr3b_parsed.get("itc_elg", {}).get("itc_rev", [])
            ),
        ),
        ("tx_pmt", bool(gstr3b_parsed.get("tx_pmt", {}).get("pdcash"))),
    ]
    for name, ok in richness_g3b:
        if not ok:
            errors.append(f"GSTR-3B rich fixture missing populated section: {name}")

    # Positive NIC E-Invoice v1.1 validation across 3 scenarios.
    try:
        nic_scenarios = _build_nic_scenarios()
    except Exception as exc:
        errors.append(f"Failed to build NIC E-Invoice fixtures: {type(exc).__name__}: {exc}")
        nic_scenarios = []

    nic_parsed_by_label: dict[str, dict[str, Any]] = {}
    for label, nic_payload in nic_scenarios:
        nic_serialized = json.dumps(nic_payload, ensure_ascii=False)
        nic_parsed = json.loads(nic_serialized)
        if not isinstance(nic_parsed, dict):
            errors.append(f"NIC {label}: serialized payload is not an object.")
            continue
        nic_parsed_by_label[label] = nic_parsed
        nic_schema_errs = _schema_errors(nic_validator, nic_parsed)
        nic_semantic_errs = validate_nic_einvoice_v1_1_payload(nic_parsed)
        errors.extend(f"NIC {label} schema: {e}" for e in nic_schema_errs)
        errors.extend(f"NIC {label} semantic: {e}" for e in nic_semantic_errs)

    if not nic_parsed_by_label:
        errors.append("No NIC E-Invoice payloads were produced for schema validation.")
        return errors

    # Negative mutation checks: each mutated payload MUST be rejected by schema+semantics.
    def _rejected(
        label: str,
        validator: Draft202012Validator,
        payload: dict[str, Any],
        semantic_fn: Any,
        *,
        require_schema_error: bool = True,
        require_semantic_error: bool = False,
    ) -> None:
        schema_errs = _schema_errors(validator, payload)
        semantic_errs = semantic_fn(payload)
        if require_schema_error and not schema_errs:
            errors.append(
                f"Negative mutation '{label}' was erroneously ACCEPTED by JSON Schema "
                "(no JSON Schema errors emitted)."
            )
        if require_semantic_error and not semantic_errs:
            errors.append(
                f"Negative mutation '{label}' was erroneously ACCEPTED by semantic validator "
                "(no semantic errors emitted)."
            )
        if not require_schema_error and not require_semantic_error and not schema_errs and not semantic_errs:
            errors.append(f"Negative mutation '{label}' was erroneously ACCEPTED.")

    m1 = copy.deepcopy(gstr1_parsed)
    m1["gstin"] = "27INVALIDGSTIN00"
    _rejected("gstr1_invalid_gstin", gstr1_validator, m1, validate_gstn_gstr1_payload)

    m2 = copy.deepcopy(gstr1_parsed)
    m2.pop("doc_issue", None)
    _rejected("gstr1_missing_doc_issue", gstr1_validator, m2, validate_gstn_gstr1_payload)

    m3 = copy.deepcopy(gstr1_parsed)
    m3["b2b"][0]["inv"][0]["itms"][0]["itm_det"]["txval"] = "50000.00"
    _rejected(
        "gstr1_string_txval_not_number", gstr1_validator, m3, validate_gstn_gstr1_payload
    )

    m4 = copy.deepcopy(gstr1_parsed)
    m4["b2cl"][0]["inv"][0]["val"] = Decimal("100000.00")
    _rejected(
        "gstr1_b2cl_val_not_above_1L", gstr1_validator, m4, validate_gstn_gstr1_payload
    )

    m5 = copy.deepcopy(gstr1_parsed)
    m5["hsn"]["hsn_b2b"][0]["txval"] = "1000.00"
    _rejected("gstr1_hsn_string_txval", gstr1_validator, m5, validate_gstn_gstr1_payload)

    m6 = copy.deepcopy(gstr3b_parsed)
    m6.pop("inter_sup", None)
    _rejected("gstr3b_missing_inter_sup", gstr3b_validator, m6, validate_gstn_gstr3b_payload)

    m7 = copy.deepcopy(gstr3b_parsed)
    m7["sup_details"]["osup_det"]["txval"] = "183000.00"
    _rejected(
        "gstr3b_string_txval_not_number", gstr3b_validator, m7, validate_gstn_gstr3b_payload
    )

    m8 = copy.deepcopy(gstr3b_parsed)
    m8["tx_pmt"]["pditc"]["c_pds"] = Decimal("1.00")
    _rejected(
        "gstr3b_cross_utilized_cgst_to_sgst",
        gstr3b_validator,
        m8,
        validate_gstn_gstr3b_payload,
        require_semantic_error=True,
    )

    nic_base = next(iter(nic_parsed_by_label.values()))
    m9 = copy.deepcopy(nic_base)
    m9["SellerDtls"].pop("Pin", None)
    _rejected("nic_missing_seller_pin", nic_validator, m9, validate_nic_einvoice_v1_1_payload)

    m10 = copy.deepcopy(nic_base)
    m10["DocDtls"]["Dt"] = "2026-12-10"
    _rejected("nic_invalid_doc_date_format", nic_validator, m10, validate_nic_einvoice_v1_1_payload)

    m11 = copy.deepcopy(nic_base)
    m11["ValDtls"]["AssVal"] = "10000.00"
    _rejected("nic_string_assval_not_number", nic_validator, m11, validate_nic_einvoice_v1_1_payload)

    return errors


def main() -> int:
    errors = validate_all_gstn_nic_schemas()
    if errors:
        print("GSTN/NIC JSON Schema gate FAILED:")
        for err in errors:
            print(f"  - {err}")
        return 1
    print(
        "GSTN/NIC JSON Schema gate PASSED "
        "(Draft 2020-12 GSTR-1 v3.2.2, GSTR-3B, NIC E-Invoice v1.1; positives + mutations)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
