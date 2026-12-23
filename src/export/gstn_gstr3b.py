"""Deterministic official GSTN GSTR-3B JSON builder, validator and Table 3.2 helper.

Pure symbolic Decimal module (zero floats, zero AI/HTTP client imports). Emits the
official GSTR-3B return structure: Table 3.1 outward/inward RCM supplies, Table 3.2
inter-state supplies to unregistered persons, Table 4 eligible/reversed/net/ineligible
ITC per tax head, Table 5 inward supplies, interest/late fee and Table 6.1 tax payment
with opening/closing Electronic Credit Ledger and strict Rule 88A / Sec 49(4) checks.
"""

from __future__ import annotations

import json
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from src.engine.gst import GST_STATE_PREFIX_MAP, validate_gstin
from src.schema import GSTR2BTaxHeads, GSPOutwardSupplyLine, GSTR3BCashUtilization

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
TWO_DECIMALS = Decimal("0.01")
_FP_RE = re.compile(r"^(0[1-9]|1[0-2])(20[1-9][0-9])$")
_GSTN_NUMERIC_KEYS = frozenset(
    {
        "val",
        "txval",
        "rt",
        "iamt",
        "camt",
        "samt",
        "csamt",
        "qty",
        "num",
        "totnum",
        "cancel",
        "net_issue",
        "inter",
        "intra",
        "intr",
        "fee",
        "pen",
        "oth",
        "tot",
        "igst",
        "cgst",
        "sgst",
        "cess",
        "i_pdi",
        "i_pdc",
        "i_pds",
        "c_pdi",
        "c_pdc",
        "s_pdi",
        "s_pds",
    }
)


def _q(value: Decimal) -> Decimal:
    return value.quantize(PAISE, rounding=ROUND_HALF_UP)


def _fmt(value: Decimal) -> str:
    return format(_q(value), "f")


def _vec(heads: GSTR2BTaxHeads) -> dict[str, Decimal]:
    return {
        "iamt": _q(heads.igst),
        "camt": _q(heads.cgst),
        "samt": _q(heads.sgst),
        "csamt": _q(heads.cess),
    }


def _empty_vec() -> dict[str, Decimal]:
    return {"iamt": ZERO, "camt": ZERO, "samt": ZERO, "csamt": ZERO}


def _add_vec(target: dict[str, Decimal], source: dict[str, Decimal]) -> None:
    for key in ("iamt", "camt", "samt", "csamt"):
        target[key] = _q(target[key] + source[key])


def _sub_vec(target: dict[str, Decimal], source: dict[str, Decimal]) -> None:
    for key in ("iamt", "camt", "samt", "csamt"):
        target[key] = _q(target[key] - source[key])


def _fmt_vec(vec: dict[str, Decimal]) -> dict[str, str]:
    return {
        "iamt": _fmt(vec["iamt"]),
        "camt": _fmt(vec["camt"]),
        "samt": _fmt(vec["samt"]),
        "csamt": _fmt(vec["csamt"]),
    }


def compute_table_3_2_inter_sup(
    outward_lines: list[GSPOutwardSupplyLine],
    seller_state_prefix: str,
) -> dict[str, Any]:
    """Aggregate positive Table 3.2 inter-state supplies and report negative states left out."""
    seller = seller_state_prefix.strip()
    buckets: dict[str, dict[str, Decimal]] = {}

    for line in outward_lines:
        kind = line.supply_kind.strip().lower()
        pos = line.place_of_supply.strip()
        recipient = line.recipient_gstin.strip().upper()
        if recipient:
            continue
        if pos not in GST_STATE_PREFIX_MAP:
            continue

        if kind == "b2c":
            sign = Decimal("1")
        elif kind in {"cdnr_credit_note", "cdnur_credit_note"}:
            if line.cdnur_typ.strip().upper() in {"EXPWP", "EXPWOP"}:
                continue
            sign = Decimal("-1")
        elif kind in {"cdnr_debit_note", "cdnur_debit_note"}:
            if line.cdnur_typ.strip().upper() in {"EXPWP", "EXPWOP"}:
                continue
            sign = Decimal("1")
        else:
            continue

        tx = _q(line.taxable_value)
        iamt = _q(line.igst)
        rec = buckets.setdefault(pos, {"txval": ZERO, "iamt": ZERO})
        rec["txval"] = _q(rec["txval"] + sign * tx)
        rec["iamt"] = _q(rec["iamt"] + sign * iamt)

    details: list[dict[str, str]] = []
    negative_txval = ZERO
    negative_iamt = ZERO
    for pos in sorted(buckets):
        vals = buckets[pos]
        include = (
            pos != seller
            and vals["txval"] > ZERO
            and vals["iamt"] >= ZERO
        )
        if include:
            details.append(
                {
                    "pos": pos,
                    "txval": _fmt(vals["txval"]),
                    "iamt": _fmt(vals["iamt"]),
                }
            )
            continue
        if vals["txval"] < ZERO:
            negative_txval = _q(negative_txval - vals["txval"])
        if vals["iamt"] < ZERO:
            negative_iamt = _q(negative_iamt - vals["iamt"])
    return {
        "unreg_details": details,
        "comp_details": [],
        "uin_details": [],
        "negative_txval": _fmt(negative_txval),
        "negative_iamt": _fmt(negative_iamt),
    }


def build_gstn_gstr3b_payload(
    *,
    gstin: str,
    ret_period: str,
    utilization: GSTR3BCashUtilization,
    osup_det_txval: Decimal,
    osup_det_igst: Decimal,
    osup_det_cgst: Decimal,
    osup_det_sgst: Decimal,
    osup_det_cess: Decimal = ZERO,
    osup_zero_txval: Decimal = ZERO,
    osup_zero_igst: Decimal = ZERO,
    osup_zero_cess: Decimal = ZERO,
    osup_nil_exmp_txval: Decimal = ZERO,
    isup_rev_txval: Decimal = ZERO,
    isup_rev_igst: Decimal = ZERO,
    isup_rev_cgst: Decimal = ZERO,
    isup_rev_sgst: Decimal = ZERO,
    isup_rev_cess: Decimal = ZERO,
    osup_nongst_txval: Decimal = ZERO,
    inter_sup: dict[str, Any] | None = None,
    itc_4a1_impg: GSTR2BTaxHeads | None = None,
    itc_4a2_imps: GSTR2BTaxHeads | None = None,
    itc_4a3_isrc: GSTR2BTaxHeads | None = None,
    itc_4a4_isd: GSTR2BTaxHeads | None = None,
    itc_4a5_oth: GSTR2BTaxHeads | None = None,
    itc_4b1_rul: GSTR2BTaxHeads | None = None,
    table_4b1_sec_17_5_reversal: GSTR2BTaxHeads | None = None,
    itc_4b2_oth: GSTR2BTaxHeads | None = None,
    itc_4d1_rul: GSTR2BTaxHeads | None = None,
    itc_4d2_oth: GSTR2BTaxHeads | None = None,
) -> dict[str, Any]:
    """Build the official GSTN GSTR-3B JSON payload with exact per-head Decimal math.

    Table 4(B)(1) RUL carries permanent Sec 17(5) / rule 38/42/43 reversals per CBIC
    Circular 170/02/2022-GST while 4(A)(5) OTH includes the full gross credit.
    """
    if itc_4b1_rul is None and table_4b1_sec_17_5_reversal is not None:
        itc_4b1_rul = table_4b1_sec_17_5_reversal
    if inter_sup is None:
        inter: dict[str, list[Any]] = {
            "unreg_details": [],
            "comp_details": [],
            "uin_details": [],
        }
    else:
        inter = {
            "unreg_details": list(inter_sup.get("unreg_details", [])),
            "comp_details": list(inter_sup.get("comp_details", [])),
            "uin_details": list(inter_sup.get("uin_details", [])),
        }

    avl_sources = (
        ("IMPG", itc_4a1_impg),
        ("IMPS", itc_4a2_imps),
        ("ISRC", itc_4a3_isrc),
        ("ISD", itc_4a4_isd),
        ("OTH", itc_4a5_oth),
    )
    rev_sources = (
        ("RUL", itc_4b1_rul),
        ("OTH", itc_4b2_oth),
    )
    inelg_sources = (
        ("RUL", itc_4d1_rul),
        ("OTH", itc_4d2_oth),
    )

    itc_avl: list[dict[str, Any]] = []
    avl_total = _empty_vec()
    for ty, heads in avl_sources:
        vec = _vec(heads or GSTR2BTaxHeads())
        _add_vec(avl_total, vec)
        itc_avl.append({"ty": ty, **_fmt_vec(vec)})

    itc_rev: list[dict[str, Any]] = []
    rev_total = _empty_vec()
    for ty, heads in rev_sources:
        vec = _vec(heads or GSTR2BTaxHeads())
        _add_vec(rev_total, vec)
        itc_rev.append({"ty": ty, **_fmt_vec(vec)})

    net_vec = _empty_vec()
    _add_vec(net_vec, avl_total)
    _sub_vec(net_vec, rev_total)

    itc_inelg: list[dict[str, Any]] = []
    for ty, heads in inelg_sources:
        vec = _vec(heads or GSTR2BTaxHeads())
        itc_inelg.append({"ty": ty, **_fmt_vec(vec)})

    rcm_cash_total = _q(
        utilization.rcm_igst_cash_mandatory
        + utilization.rcm_cgst_cash_mandatory
        + utilization.rcm_sgst_cash_mandatory
    )
    if rcm_cash_total == ZERO and utilization.cash_payable_rcm_igst > ZERO:
        # Backward-compatible fallback when legacy utilization objects populate only
        # the aggregate RCM cash field.
        rcm_igst_for_pdcash = utilization.cash_payable_rcm_igst
    else:
        rcm_igst_for_pdcash = utilization.rcm_igst_cash_mandatory

    pdcash_igst = _q(utilization.cash_payable_igst + rcm_igst_for_pdcash)
    pdcash_cgst = _q(utilization.cash_payable_cgst)
    pdcash_sgst = _q(utilization.cash_payable_sgst)

    other_rcm = {
        "igst": _q(utilization.output_igst),
        "cgst": _q(utilization.output_cgst),
        "sgst": _q(utilization.output_sgst),
        "cess": ZERO,
    }
    rcm_payable = {
        "igst": _q(utilization.rcm_igst_cash_mandatory),
        "cgst": _q(utilization.rcm_cgst_cash_mandatory),
        "sgst": _q(utilization.rcm_sgst_cash_mandatory),
        "cess": ZERO,
    }
    total_payable = {
        key: _q(other_rcm[key] + rcm_payable[key])
        for key in ("igst", "cgst", "sgst", "cess")
    }

    payload: dict[str, Any] = {
        "gstin": gstin.strip().upper(),
        "ret_period": ret_period.strip(),
        "sup_details": {
            "osup_det": {
                "txval": _fmt(osup_det_txval),
                "iamt": _fmt(osup_det_igst),
                "camt": _fmt(osup_det_cgst),
                "samt": _fmt(osup_det_sgst),
                "csamt": _fmt(osup_det_cess),
            },
            "osup_zero": {
                "txval": _fmt(osup_zero_txval),
                "iamt": _fmt(osup_zero_igst),
                "csamt": _fmt(osup_zero_cess),
            },
            "osup_nil_exmp": {"txval": _fmt(osup_nil_exmp_txval)},
            "isup_rev": {
                "txval": _fmt(isup_rev_txval),
                "iamt": _fmt(isup_rev_igst),
                "camt": _fmt(isup_rev_cgst),
                "samt": _fmt(isup_rev_sgst),
                "csamt": _fmt(isup_rev_cess),
            },
            "osup_nongst": {"txval": _fmt(osup_nongst_txval)},
        },
        "inter_sup": inter,
        "itc_elg": {
            "itc_avl": itc_avl,
            "itc_rev": itc_rev,
            "itc_net": _fmt_vec(net_vec),
            "itc_inelg": itc_inelg,
        },
        "inward_sup": {
            "isup_details": [
                {"ty": "GST", "inter": "0.00", "intra": "0.00"},
                {"ty": "NONGST", "inter": "0.00", "intra": "0.00"},
            ]
        },
        "intr_ltfee": {
            "intr_details": {"camt": "0.00", "samt": "0.00", "iamt": "0.00", "csamt": "0.00"},
            "ltfee_details": {"camt": "0.00", "samt": "0.00", "iamt": "0.00", "csamt": "0.00"},
        },
        "tx_pmt": {
            "tx_py": {
                "other_than_rcm": {k: _fmt(v) for k, v in other_rcm.items()},
                "rcm": {k: _fmt(v) for k, v in rcm_payable.items()},
                "total": {k: _fmt(v) for k, v in total_payable.items()},
            },
            "pdcash": [
                {
                    "ty": "IGST",
                    "intr": "0.00",
                    "fee": "0.00",
                    "pen": "0.00",
                    "oth": "0.00",
                    "tot": _fmt(pdcash_igst),
                },
                {
                    "ty": "CGST",
                    "intr": "0.00",
                    "fee": "0.00",
                    "pen": "0.00",
                    "oth": "0.00",
                    "tot": _fmt(pdcash_cgst),
                },
                {
                    "ty": "SGST",
                    "intr": "0.00",
                    "fee": "0.00",
                    "pen": "0.00",
                    "oth": "0.00",
                    "tot": _fmt(pdcash_sgst),
                },
                {
                    "ty": "CESS",
                    "intr": "0.00",
                    "fee": "0.00",
                    "pen": "0.00",
                    "oth": "0.00",
                    "tot": "0.00",
                },
            ],
            "pditc": {
                "i_pdi": _fmt(utilization.igst_itc_used_for_igst),
                "i_pdc": _fmt(utilization.igst_itc_used_for_cgst),
                "i_pds": _fmt(utilization.igst_itc_used_for_sgst),
                "c_pdi": _fmt(utilization.cgst_itc_used_for_igst),
                "c_pdc": _fmt(utilization.cgst_itc_used_for_cgst),
                "s_pdi": _fmt(utilization.sgst_itc_used_for_igst),
                "s_pds": _fmt(utilization.sgst_itc_used_for_sgst),
            },
            "credit_ledger_summary": {
                "opening": {
                    "igst": _fmt(utilization.opening_itc_igst),
                    "cgst": _fmt(utilization.opening_itc_cgst),
                    "sgst": _fmt(utilization.opening_itc_sgst),
                },
                "closing": {
                    "igst": _fmt(utilization.closing_itc_igst),
                    "cgst": _fmt(utilization.closing_itc_cgst),
                    "sgst": _fmt(utilization.closing_itc_sgst),
                },
            },
        },
    }
    return payload


def _to_decimal(value: Any) -> tuple[Decimal | None, str]:
    if isinstance(value, bool):
        return None, "boolean is not numeric"
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None, "non-finite Decimal"
        return value, ""
    if isinstance(value, int):
        return Decimal(value), ""
    if isinstance(value, float):
        return None, "float values are forbidden; use Decimal/string"
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None, "empty numeric string"
        try:
            dec = Decimal(cleaned)
        except Exception:
            return None, f"invalid decimal '{value}'"
        if not dec.is_finite():
            return None, f"non-finite decimal '{value}'"
        return dec, ""
    return None, f"unsupported numeric type {type(value).__name__}"


def _check_amounts(
    obj: Any,
    keys: tuple[str, ...],
    where: str,
    errors: list[str],
    *,
    allow_negative: bool = False,
) -> dict[str, Decimal]:
    result: dict[str, Decimal] = {}
    if not isinstance(obj, dict):
        errors.append(f"{where} must be an object.")
        return result
    for key in keys:
        if key not in obj:
            errors.append(f"{where}: missing {key}.")
            continue
        dec, err = _to_decimal(obj[key])
        if dec is None:
            errors.append(f"{where}.{key} invalid ({err}).")
        else:
            if dec < ZERO and not allow_negative:
                errors.append(f"{where}.{key} cannot be negative.")
            result[key] = dec
    return result


def validate_gstn_gstr3b_payload(
    payload: dict[str, Any],
    inter_sup_negative_txval: Decimal = ZERO,
    inter_sup_negative_iamt: Decimal = ZERO,
) -> list[str]:
    """Return a list of statutory schema errors for a GSTN GSTR-3B payload (empty = valid)."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["GSTR-3B payload must be a JSON object."]

    gstin = str(payload.get("gstin", "")).strip().upper()
    if not gstin:
        errors.append("gstin is required.")
    else:
        chk = validate_gstin(gstin)
        if not chk.valid:
            errors.append(f"Invalid gstin '{gstin}': {chk.error}")

    ret_period = str(payload.get("ret_period", "")).strip()
    if not _FP_RE.match(ret_period):
        errors.append(f"Invalid ret_period '{ret_period}' (must be MMYYYY).")

    sup_details = payload.get("sup_details")
    osup_txval = ZERO
    osup_iamt = ZERO
    if not isinstance(sup_details, dict):
        errors.append("sup_details must be an object.")
    else:
        for key in ("osup_det", "osup_zero", "osup_nil_exmp", "isup_rev", "osup_nongst"):
            if key not in sup_details:
                errors.append(f"sup_details.{key} is required.")
        if "osup_det" in sup_details:
            osup_det = _check_amounts(
                sup_details.get("osup_det"),
                ("txval", "iamt", "camt", "samt", "csamt"),
                "sup_details.osup_det",
                errors,
                allow_negative=True,
            )
            osup_txval = osup_det.get("txval", ZERO)
            osup_iamt = osup_det.get("iamt", ZERO)
        if "osup_zero" in sup_details:
            _check_amounts(
                sup_details.get("osup_zero"),
                ("txval", "iamt", "csamt"),
                "sup_details.osup_zero",
                errors,
                allow_negative=True,
            )
        if "osup_nil_exmp" in sup_details:
            _check_amounts(
                sup_details.get("osup_nil_exmp"),
                ("txval",),
                "sup_details.osup_nil_exmp",
                errors,
                allow_negative=True,
            )
        if "isup_rev" in sup_details:
            _check_amounts(
                sup_details.get("isup_rev"),
                ("txval", "iamt", "camt", "samt", "csamt"),
                "sup_details.isup_rev",
                errors,
            )
        if "osup_nongst" in sup_details:
            _check_amounts(
                sup_details.get("osup_nongst"), ("txval",), "sup_details.osup_nongst", errors
            )

    inter_sup = payload.get("inter_sup")
    if not isinstance(inter_sup, dict):
        errors.append("inter_sup must be an object.")
    else:
        for key in ("unreg_details", "comp_details", "uin_details"):
            if not isinstance(inter_sup.get(key), list):
                errors.append(f"inter_sup.{key} must be a list.")
        inter_total_txval = ZERO
        inter_total_iamt = ZERO
        for bucket_name in ("unreg_details", "comp_details", "uin_details"):
            rows = inter_sup.get(bucket_name)
            if not isinstance(rows, list):
                continue
            for ri, row in enumerate(rows):
                where = f"inter_sup.{bucket_name}[{ri}]"
                if not isinstance(row, dict):
                    errors.append(f"{where} must be an object.")
                    continue
                pos = str(row.get("pos", "")).strip()
                if pos not in GST_STATE_PREFIX_MAP:
                    errors.append(f"{where}: invalid POS '{pos}'.")
                tx_d, tx_err = _to_decimal(row.get("txval"))
                if tx_d is None:
                    errors.append(f"{where}.txval invalid ({tx_err}).")
                else:
                    if tx_d < ZERO:
                        errors.append(f"{where}.txval cannot be negative.")
                    inter_total_txval = _q(inter_total_txval + tx_d)
                if "iamt" in row:
                    i_d, i_err = _to_decimal(row.get("iamt"))
                    if i_d is None:
                        errors.append(f"{where}.iamt invalid ({i_err}).")
                    else:
                        if i_d < ZERO:
                            errors.append(f"{where}.iamt cannot be negative.")
                        inter_total_iamt = _q(inter_total_iamt + i_d)
        comparable_txval = _q(osup_txval + _q(inter_sup_negative_txval))
        comparable_iamt = _q(osup_iamt + _q(inter_sup_negative_iamt))
        if _q(inter_total_txval) > comparable_txval:
            errors.append(
                f"inter_sup total txval {inter_total_txval} exceeds sup_details.osup_det.txval {comparable_txval}."
            )
        if _q(inter_total_iamt) > comparable_iamt:
            errors.append(
                f"inter_sup total iamt {inter_total_iamt} exceeds sup_details.osup_det.iamt {comparable_iamt}."
            )

    itc_elg = payload.get("itc_elg")
    if not isinstance(itc_elg, dict):
        errors.append("itc_elg must be an object.")
    else:
        avl_rows = itc_elg.get("itc_avl")
        avl_sum = _empty_vec()
        if not isinstance(avl_rows, list):
            errors.append("itc_elg.itc_avl must be a list.")
        else:
            seen_avl: set[str] = set()
            for ri, row in enumerate(avl_rows):
                where = f"itc_elg.itc_avl[{ri}]"
                if not isinstance(row, dict):
                    errors.append(f"{where} must be an object.")
                    continue
                ty = str(row.get("ty", ""))
                if ty not in {"IMPG", "IMPS", "ISRC", "ISD", "OTH"}:
                    errors.append(f"{where}: invalid ty '{ty}'.")
                seen_avl.add(ty)
                vals = _check_amounts(
                    row, ("iamt", "camt", "samt", "csamt"), where, errors
                )
                for key in ("iamt", "camt", "samt", "csamt"):
                    avl_sum[key] = _q(avl_sum[key] + vals.get(key, ZERO))
            for required_ty in ("IMPG", "IMPS", "ISRC", "ISD", "OTH"):
                if required_ty not in seen_avl:
                    errors.append(
                        f"itc_elg.itc_avl missing required head '{required_ty}'."
                    )

        rev_rows = itc_elg.get("itc_rev")
        rev_sum = _empty_vec()
        if not isinstance(rev_rows, list):
            errors.append("itc_elg.itc_rev must be a list.")
        else:
            seen_rev: set[str] = set()
            for ri, row in enumerate(rev_rows):
                where = f"itc_elg.itc_rev[{ri}]"
                if not isinstance(row, dict):
                    errors.append(f"{where} must be an object.")
                    continue
                ty = str(row.get("ty", ""))
                if ty not in {"RUL", "OTH"}:
                    errors.append(f"{where}: invalid ty '{ty}'.")
                seen_rev.add(ty)
                vals = _check_amounts(
                    row, ("iamt", "camt", "samt", "csamt"), where, errors
                )
                for key in ("iamt", "camt", "samt", "csamt"):
                    rev_sum[key] = _q(rev_sum[key] + vals.get(key, ZERO))
            for required_ty in ("RUL", "OTH"):
                if required_ty not in seen_rev:
                    errors.append(f"itc_elg.itc_rev missing required head '{required_ty}'.")

        expected_net = {
            key: _q(avl_sum[key] - rev_sum[key])
            for key in ("iamt", "camt", "samt", "csamt")
        }
        itc_net = _check_amounts(
            itc_elg.get("itc_net"),
            ("iamt", "camt", "samt", "csamt"),
            "itc_elg.itc_net",
            errors,
            allow_negative=True,
        )
        for key in ("iamt", "camt", "samt", "csamt"):
            if key in itc_net and _q(itc_net[key]) != expected_net[key]:
                errors.append(
                    f"itc_elg.itc_net.{key} {itc_net[key]} != sum(itc_avl) - sum(itc_rev) "
                    f"({expected_net[key]})."
                )

        inelg_rows = itc_elg.get("itc_inelg")
        if not isinstance(inelg_rows, list):
            errors.append("itc_elg.itc_inelg must be a list.")
        else:
            seen_inelg: set[str] = set()
            for ri, row in enumerate(inelg_rows):
                where = f"itc_elg.itc_inelg[{ri}]"
                if not isinstance(row, dict):
                    errors.append(f"{where} must be an object.")
                    continue
                ty = str(row.get("ty", ""))
                if ty not in {"RUL", "OTH"}:
                    errors.append(f"{where}: invalid ty '{ty}'.")
                seen_inelg.add(ty)
                _check_amounts(row, ("iamt", "camt", "samt", "csamt"), where, errors)
            for required_ty in ("RUL", "OTH"):
                if required_ty not in seen_inelg:
                    errors.append(f"itc_elg.itc_inelg missing required head '{required_ty}'.")

    inward_sup = payload.get("inward_sup")
    if not isinstance(inward_sup, dict) or not isinstance(
        inward_sup.get("isup_details"), list
    ):
        errors.append("inward_sup.isup_details must be a list.")
    else:
        seen_inward: set[str] = set()
        for ri, row in enumerate(inward_sup["isup_details"]):
            where = f"inward_sup.isup_details[{ri}]"
            if not isinstance(row, dict):
                errors.append(f"{where} must be an object.")
                continue
            ty = str(row.get("ty", ""))
            if ty not in {"GST", "NONGST"}:
                errors.append(f"{where}: invalid ty '{ty}'.")
            seen_inward.add(ty)
            _check_amounts(row, ("inter", "intra"), where, errors)
        for required_ty in ("GST", "NONGST"):
            if required_ty not in seen_inward:
                errors.append(f"inward_sup missing '{required_ty}' row.")

    intr_ltfee = payload.get("intr_ltfee")
    if not isinstance(intr_ltfee, dict):
        errors.append("intr_ltfee must be an object.")
    else:
        for key in ("intr_details", "ltfee_details"):
            if key not in intr_ltfee:
                errors.append(f"intr_ltfee.{key} is required.")
            else:
                _check_amounts(
                    intr_ltfee.get(key),
                    ("camt", "samt", "iamt", "csamt"),
                    f"intr_ltfee.{key}",
                    errors,
                )

    tx_pmt = payload.get("tx_pmt")
    if not isinstance(tx_pmt, dict):
        errors.append("tx_pmt must be an object.")
    else:
        tx_py = tx_pmt.get("tx_py")
        rcm_total = ZERO
        if not isinstance(tx_py, dict):
            errors.append("tx_pmt.tx_py must be an object.")
        else:
            for key in ("other_than_rcm", "rcm", "total"):
                if key not in tx_py:
                    errors.append(f"tx_pmt.tx_py.{key} is required.")
            if isinstance(tx_py.get("rcm"), dict):
                rcm = _check_amounts(
                    tx_py.get("rcm"),
                    ("igst", "cgst", "sgst", "cess"),
                    "tx_pmt.tx_py.rcm",
                    errors,
                )
                rcm_total = _q(sum(rcm.values(), ZERO))

        pdcash = tx_pmt.get("pdcash")
        cash_total = ZERO
        if not isinstance(pdcash, list):
            errors.append("tx_pmt.pdcash must be a list.")
        else:
            seen_pdcash: set[str] = set()
            for ri, row in enumerate(pdcash):
                where = f"tx_pmt.pdcash[{ri}]"
                if not isinstance(row, dict):
                    errors.append(f"{where} must be an object.")
                    continue
                ty = str(row.get("ty", ""))
                if ty not in {"IGST", "CGST", "SGST", "CESS"}:
                    errors.append(f"{where}: invalid ty '{ty}'.")
                seen_pdcash.add(ty)
                vals = _check_amounts(
                    row, ("intr", "fee", "pen", "oth", "tot"), where, errors
                )
                cash_total = _q(cash_total + vals.get("tot", ZERO))
            for required_ty in ("IGST", "CGST", "SGST", "CESS"):
                if required_ty not in seen_pdcash:
                    errors.append(f"tx_pmt.pdcash missing '{required_ty}' row.")
        if _q(rcm_total) > _q(cash_total):
            errors.append(
                f"RCM payable Rs {rcm_total} must be paid 100% in cash; total pdcash Rs {cash_total} is lower."
            )

        pditc = tx_pmt.get("pditc")
        if not isinstance(pditc, dict):
            errors.append("tx_pmt.pditc must be an object.")
        else:
            if "c_pds" in pditc:
                errors.append("CGST ITC cannot be cross-utilized against SGST (c_pds forbidden).")
            if "s_pdc" in pditc:
                errors.append("SGST ITC cannot be cross-utilized against CGST (s_pdc forbidden).")
            allowed_pditc = {
                "i_pdi",
                "i_pdc",
                "i_pds",
                "c_pdi",
                "c_pdc",
                "s_pdi",
                "s_pds",
            }
            for key in allowed_pditc:
                if key not in pditc:
                    errors.append(f"tx_pmt.pditc.{key} is required.")
                else:
                    dec, err = _to_decimal(pditc[key])
                    if dec is None:
                        errors.append(f"tx_pmt.pditc.{key} invalid ({err}).")
                    elif dec < ZERO:
                        errors.append(f"tx_pmt.pditc.{key} cannot be negative.")

        cls = tx_pmt.get("credit_ledger_summary")
        if not isinstance(cls, dict):
            errors.append("tx_pmt.credit_ledger_summary must be an object.")
        else:
            for section in ("opening", "closing"):
                if section not in cls:
                    errors.append(f"tx_pmt.credit_ledger_summary.{section} is required.")
                else:
                    _check_amounts(
                        cls.get(section),
                        ("igst", "cgst", "sgst"),
                        f"tx_pmt.credit_ledger_summary.{section}",
                        errors,
                    )

    return errors


def _json_number_token(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return format(value, "f")
    if isinstance(value, float):
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if re.match(r"^-?[0-9]+(\.[0-9]+)?$", cleaned):
            return cleaned
        return None
    return None


def _dump_gstn_value(value: Any, *, indent: int, level: int) -> str:
    pad = " " * (indent * level)
    child_pad = " " * (indent * (level + 1))
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, Decimal)):
        token = _json_number_token(value)
        if token is not None:
            return token
        return json.dumps(str(value), ensure_ascii=False)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        if not value:
            return "[]"
        items = [
            f"{child_pad}{_dump_gstn_value(item, indent=indent, level=level + 1)}"
            for item in value
        ]
        return "[\n" + ",\n".join(items) + f"\n{pad}]"
    if isinstance(value, dict):
        if not value:
            return "{}"
        parts: list[str] = []
        for key, val in value.items():
            key_token = json.dumps(str(key), ensure_ascii=False)
            if key in _GSTN_NUMERIC_KEYS:
                num_token = _json_number_token(val)
                if num_token is not None:
                    rendered = num_token
                else:
                    rendered = _dump_gstn_value(val, indent=indent, level=level + 1)
            else:
                rendered = _dump_gstn_value(val, indent=indent, level=level + 1)
            parts.append(f"{child_pad}{key_token}: {rendered}")
        return "{\n" + ",\n".join(parts) + f"\n{pad}}}"
    return json.dumps(str(value), ensure_ascii=False)


def dumps_gstn_gstr3b_json(payload: dict[str, Any], *, indent: int = 2) -> str:
    """Serialize GSTR-3B payload with official unquoted numeric fields (zero floats)."""
    return _dump_gstn_value(payload, indent=indent, level=0)
