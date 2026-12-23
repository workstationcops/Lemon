"""Ship-readiness acceptance scenarios for the Helpers tools, run as a skincare brand."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore

FEATURE = "HELPERS"
PROFILE = {
    "brand_name": "Glow Co",
    "brand_gstin": "27AABCL1234C1Z4",
    "brand_state": "MH",
    "entity_type": "private_limited",
}
NO_PAPERS = {
    "premises_type": "rented",
    "pan_number": "",
    "expected_annual_turnover_inr": "0.00",
    "ships_interstate": False,
    "sells_on_marketplace": False,
    "uses_foreign_saas_usd": False,
    "aadhaar_mobile_linked": False,
    "has_pan_and_aadhaar": False,
    "has_entity_constitution_doc": False,
    "has_premises_agreement_or_noc": False,
    "has_owner_utility_or_tax_bill": False,
    "owner_name_matches_utility_bill": False,
    "utility_bill_age_days": 0,
    "has_head_lease_or_operator_noc": False,
    "has_bank_proof_ready": False,
    "has_director_class3_dsc": False,
}
PAPERS = (
    "aadhaar_mobile_linked",
    "has_pan_and_aadhaar",
    "has_entity_constitution_doc",
    "has_premises_agreement_or_noc",
    "has_owner_utility_or_tax_bill",
    "owner_name_matches_utility_bill",
    "has_bank_proof_ready",
    "has_director_class3_dsc",
)
Checks = Callable[[TestClient], tuple[dict[str, Any], dict[str, Any], str]]


def _scenario(scenario_id: str, title: str, run: Checks) -> ScenarioOutcome:
    """Run against an empty store; every metric has to equal its expected value."""
    with tempfile.TemporaryDirectory() as tmp:
        store = WorkspaceStore(Path(tmp) / "helpers.db")
        set_workspace_store(store)
        try:
            client = TestClient(app)
            response = client.post("/api/v1/workspace/profile", json=PROFILE)
            if response.status_code != 200:
                raise RuntimeError(response.text)
            metrics, expected, state = run(client)
        finally:
            set_workspace_store(None)
    wrong = tuple(
        f"{key}: expected {value!r}, got {metrics.get(key)!r}"
        for key, value in expected.items()
        if metrics.get(key) != value
    )
    return ScenarioOutcome(
        feature_id=FEATURE,
        scenario_id=scenario_id,
        title=title,
        passed=not wrong,
        safe_end_state=state,
        books_balanced=True,
        metrics=metrics,
        alerts=wrong,
        detail="All figures match." if not wrong else "; ".join(wrong),
    )


def _line(name: str, code: str, price: str, sku: str = "") -> dict[str, str]:
    return {
        "sku": sku,
        "description": name,
        "hsn_code": code,
        "quantity": "1",
        "mrp_inclusive": price,
        "discount_amount": "0",
    }


def _post(client: TestClient, path: str, body: dict[str, Any]) -> dict[str, Any]:
    """The answer's figures; a review draft wraps them in "result"."""
    answer = client.post(path, json=body).json()
    return answer.get("result", answer)


def _invoice(client: TestClient, items: list[dict[str, str]]) -> dict[str, Any]:
    return _post(
        client,
        "/api/v1/invoices/generate",
        {
            "invoice_no": "INV/001",
            "invoice_date": "2026-12-23",
            "supplier_name": PROFILE["brand_name"],
            "supplier_gstin": PROFILE["brand_gstin"],
            "supplier_address": "12 Hill Road, Bandra, Mumbai 400050",
            "supplier_state": "MH",
            "buyer_name": "Asha Rao",
            "buyer_state": "MH",
            "items": items,
        },
    )


def _serum_invoice(client: TestClient) -> tuple[dict[str, Any], dict[str, Any], str]:
    result = _invoice(client, [_line("Face Serum", "330499", "1000")])
    html = result["html_preview"]
    metrics = {
        "taxable": result["total_taxable"],
        "cgst": result["total_cgst"],
        "sgst": result["total_sgst"],
        "grand_total": result["grand_total"],
        "rupee_sign": "₹1,000.00" in html,
        "plain_date": "23 Dec 2026" in html,
        "internal_wording": "Rule 46" in html or "Rs " in html,
    }
    expected = {
        "taxable": "847.46",
        "cgst": "76.27",
        "sgst": "76.27",
        "grand_total": "1000.00",
        "rupee_sign": True,
        "plain_date": True,
        "internal_wording": False,
    }
    return metrics, expected, result["safe_end_state"]


def _unknown_then_own_code(client: TestClient) -> tuple[dict[str, Any], dict[str, Any], str]:
    blocked = _invoice(client, [_line("Face Serum", "", "1000", "NEW-1")])
    client.post(
        "/api/v1/hsn/overrides",
        json={"sku": "NEW-1", "hsn_code": "330499", "custom_gst_rate": "0.18"},
    )
    made = _invoice(client, [_line("Face Serum", "330499", "1000", "NEW-1")])
    metrics = {
        "blocked_state": blocked["safe_end_state"],
        "blocked_preview": blocked["html_preview"],
        "blocked_total": blocked["grand_total"],
        "names_the_product": any('"Face Serum"' in text for text in blocked["validation_errors"]),
        "own_code_gst": [made["total_cgst"], made["total_sgst"]],
    }
    expected = {
        "blocked_state": "hard_integrity_block",
        "blocked_preview": "",
        "blocked_total": "0.00",
        "names_the_product": True,
        "own_code_gst": ["76.27", "76.27"],
    }
    return metrics, expected, blocked["safe_end_state"]


def _discount_and_combo(client: TestClient) -> tuple[dict[str, Any], dict[str, Any], str]:
    base = {"seller_state": "MH", "buyer_state": "KA", "supply_date": "2026-12-23"}
    dress = _line("Cotton kurta", "610910", "2999")
    dress["discount_amount"] = "450"
    one = _post(client, "/api/v1/gst/check-multi", {**base, "items": [dress]})
    box = _post(
        client,
        "/api/v1/gst/check-multi",
        {
            **base,
            "is_combo_pack": True,
            "combo_price_inclusive": "1499",
            "items": [_line("Tee", "610910", "999"), _line("Serum", "330499", "799")],
        },
    )
    metrics = {
        "price_to_pay": one["items"][0]["paid_amount"],
        "rate": one["items"][0]["gst_rate"],
        "hint": one["items"][0]["warnings"],
        "box_rate": box["applied_combo_rate"],
        "box_gst": box["total_tax"],
    }
    expected = {
        "price_to_pay": "2549.00",
        "rate": "0.05",
        "hint": [
            "With this discount the price before GST falls to ₹2,427.62, so GST is 5%, not 18%. "
            "If Shopify still charges 18%, you collect ₹267.45 too much."
        ],
        "box_rate": "0.18",
        "box_gst": "228.66",
    }
    return metrics, expected, one["safe_end_state"]


def _ads_and_software(client: TestClient) -> tuple[dict[str, Any], dict[str, Any], str]:
    rcm = client.post(
        "/api/v1/audit/rcm-check", json={"usd_amount": "39", "fx_rate": "85"}
    ).json()
    tds = _post(
        client,
        "/api/v1/tds/meta-check",
        {
            "entity_type": "private_limited",
            "vendor_kind": "meta_india",
            "invoice_taxable_inr": "120000",
            "invoice_date": "2026-12-23",
        },
    )
    metrics = {
        "software_gst": rcm["rcm_igst_18"],
        "tds": tds["total_tds_payable"],
        "rate": tds["tds_rate"],
        "pay_by": tds["tds_deposit_due_date"],
        "report_by": tds["form_26q_due_date"],
        "form": tds["applicable_form"],
    }
    expected = {
        "software_gst": "596.70",
        "tds": "2400.00",
        "rate": "0.02",
        "pay_by": "2027-01-07",
        "report_by": "2027-01-31",
        "form": "Form 140",
    }
    return metrics, expected, tds["safe_end_state"]


def _new_brand(client: TestClient) -> tuple[dict[str, Any], dict[str, Any], str]:
    def checklist(entity: str, **changes: Any) -> dict[str, Any]:
        return _post(
            client,
            "/api/v1/launch/reg01-preflight",
            {**NO_PAPERS, "entity_type": entity, "brand_state": "MH", **changes},
        )

    def not_ready(result: dict[str, Any]) -> list[str]:
        return [item["doc_code"] for item in result["checklist"] if item["status"] != "ready"]

    nothing = checklist("private_limited")
    proprietor = checklist("proprietorship")
    everything = checklist("private_limited", **{paper: True for paper in PAPERS})
    name = _post(
        client,
        "/api/v1/launch/trademark-check",
        {
            "brand_name": "Zyvora Botanica",
            "category_keys": ["skincare_cosmetics"],
            "entity_type": "private_limited",
            "has_udyam_or_dpiit": False,
        },
    )
    metrics = {
        "company_missing": len(not_ready(nothing)),
        "proprietor_missing": len(not_ready(proprietor)),
        "everything_missing": len(not_ready(everything)),
        "registration_required": nothing["gst_registration_mandatory"],
        "fee_per_class": name["govt_fee_per_class_inr"],
        "look_alikes": len(name["conflicts"]),
    }
    expected = {
        "company_missing": 7,
        "proprietor_missing": 5,
        "everything_missing": 0,
        "registration_required": False,
        "fee_per_class": "9000.00",
        "look_alikes": 0,
    }
    return metrics, expected, nothing["safe_end_state"]


def _deadlines_and_codes(client: TestClient) -> tuple[dict[str, Any], dict[str, Any], str]:
    overview = _post(
        client,
        "/api/v1/compliance/overview",
        {
            "brand_name": "Glow Co",
            "entity_type": "private_limited",
            "brand_state": "MH",
            "brand_gstin": PROFILE["brand_gstin"],
            "as_of_date": "2026-12-23",
            "horizon_days": 365,
            "use_workspace_books": True,
        },
    )
    client.post("/api/v1/hsn/overrides", json={"sku": "SR-1", "hsn_code": "330499"})
    client.post(
        "/api/v1/hsn/overrides",
        json={"sku": "SR-2", "hsn_code": "330499", "custom_gst_rate": "0.125"},
    )
    rows = {
        row["sku"]: row for row in client.get("/api/v1/hsn/overrides").json()["overrides"]
    }
    upcoming = [d for d in overview["calendar"]["deadlines"] if d["days_remaining"] >= 0]
    metrics = {
        "has_five_dates": len(upcoming) >= 5,
        "catalogue_rate": rows["SR-1"]["catalog_rate"]["flat_rate"],
        "odd_rate_usable": rows["SR-2"]["rate_is_valid"],
    }
    expected = {"has_five_dates": True, "catalogue_rate": "0.18", "odd_rate_usable": False}
    return metrics, expected, overview["safe_end_state"]


def _register(scenario_id: str, title: str, run: Checks) -> tuple[str, Callable[[], ScenarioOutcome]]:
    return FEATURE, lambda: _scenario(scenario_id, title, run)


SCENARIOS = [
    _register("HELPERS-INVOICE", "Serum invoice charges 18% on clean paper", _serum_invoice),
    _register("HELPERS-UNKNOWN", "Unknown product is blocked until its code is saved", _unknown_then_own_code),
    _register("HELPERS-PRICE", "Discount hint and gift box GST", _discount_and_combo),
    _register("HELPERS-ADS", "Software GST and Meta ads TDS", _ads_and_software),
    _register("HELPERS-LAUNCH", "GST papers and brand name for a new brand", _new_brand),
    _register("HELPERS-DEADLINES", "Next due dates and saved product codes", _deadlines_and_codes),
]
