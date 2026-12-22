"""Ship scenario: official GST 2.0 HSN rate lookups for everyday D2C products."""

from __future__ import annotations

from decimal import Decimal

from checks.scenario_types import ScenarioOutcome
from src.engine.gst import compute_d2c_gst, lookup_hsn, search_hsn_catalog
from src.engine.hsn_words import match_hsn_products
from src.schema import MultiSlabCheckRequest, MultiSlabItemInput, SafeEndState

ZERO = Decimal("0.00")
ONE = Decimal("1")


def _line_rate(hsn_code: str, description: str, mrp: str) -> tuple[Decimal, SafeEndState]:
    result = compute_d2c_gst(
        MultiSlabCheckRequest(
            seller_state="MH",
            buyer_state="MH",
            items=[
                MultiSlabItemInput(
                    sku="",
                    description=description,
                    hsn_code=hsn_code,
                    quantity=ONE,
                    mrp_inclusive=Decimal(mrp),
                )
            ],
        )
    )
    return result.items[0].gst_rate, result.safe_end_state


def _scenario_hsn_rates() -> ScenarioOutcome:
    catalog = search_hsn_catalog()
    cases = (
        ("notebook", "482020", Decimal("0.00"), "Ruled notebook", "200.00"),
        ("diary", "482010", Decimal("0.18"), "Leather diary", "236.00"),
        ("dumbbells", "950691", Decimal("0.18"), "Dumbbells", "999.00"),
        ("yoga mat", "950691", Decimal("0.18"), "Yoga mat", "999.00"),
        ("cricket bat", "950699", Decimal("0.05"), "Cricket bat", "999.00"),
        ("dog food", "230910", Decimal("0.18"), "Dog food", "999.00"),
        ("t-shirt", "610910", Decimal("0.05"), "Cotton T-shirt", "999.00"),
        ("t-shirt", "610910", Decimal("0.18"), "Cotton T-shirt", "2999.00"),
        ("face cream", "330499", Decimal("0.18"), "Face cream", "499.00"),
        ("shampoo", "330510", Decimal("0.05"), "Shampoo", "399.00"),
        ("cotton bedsheet", "630221", Decimal("0.05"), "Cotton bedsheet", "1200.00"),
    )
    mismatches: list[str] = []
    metrics: dict[str, str] = {}
    all_auto = True
    for query, expected_code, expected_rate, description, mrp in cases:
        matches, question = match_hsn_products(query, catalog)
        codes = {entry.code for entry in matches}
        if expected_code not in codes or question:
            mismatches.append(
                f"{query}: matched {sorted(codes)} question={question!r}, expected {expected_code}"
            )
            continue
        entry = lookup_hsn(expected_code)
        if entry is None:
            mismatches.append(f"{query}: lookup_hsn({expected_code}) returned None")
            continue
        rate, state = _line_rate(expected_code, description, mrp)
        metrics[f"{query}@{mrp}"] = str(rate)
        if rate != expected_rate:
            mismatches.append(
                f"{query}@{mrp}: rate {rate} != expected {expected_rate}"
            )
        if state != SafeEndState.AUTO_VERIFIED:
            all_auto = False
            mismatches.append(f"{query}@{mrp}: state {state.value} != auto_verified")

    # Explicit nil-rate check on the official notebook entry.
    notebook_entry = lookup_hsn("482020")
    nil_ok = notebook_entry is not None and notebook_entry.flat_rate == ZERO
    if not nil_ok:
        mismatches.append("482020 notebook flat_rate is not Decimal('0.00')")

    passed = not mismatches and all_auto and nil_ok
    return ScenarioOutcome(
        feature_id="F03",
        scenario_id="F03-HSN-RATES",
        title="Official GST 2.0 HSN Rates: Nil Notebooks, Split Headings & Everyday Product Words",
        passed=passed,
        safe_end_state="auto_verified" if passed else "needs_review",
        books_balanced=True,
        metrics=metrics,
        alerts=tuple(mismatches),
        detail=(
            "Verified official GST 2.0 rates through lookup_hsn, compute_d2c_gst and "
            "match_hsn_products for notebooks, diaries, gym gear, sports goods, pet food, "
            "apparel slabs, face cream, shampoo and cotton bedsheets."
            if passed
            else "; ".join(mismatches)
        ),
    )


SCENARIOS = [("F03", _scenario_hsn_rates)]
