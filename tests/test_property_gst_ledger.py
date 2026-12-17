"""Hypothesis property-based tests for GST, double-entry ledger, and GSTR-3B Rule 88A."""

from __future__ import annotations

import unittest
from datetime import date
from decimal import ROUND_DOWN, Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from src.engine.gst import compute_apparel_gst, compute_d2c_gst
from src.engine.gsp_bridge import compute_gstr3b_utilization
from src.engine.ledger import Ledger, UnbalancedVoucherError
from src.schema import (
    MultiSlabCheckRequest,
    MultiSlabItemInput,
    Posting,
    TaxSupplyType,
    Voucher,
)

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
HUNDRED = Decimal("100")
GST_2_0_DATE = date(2025, 9, 22)

STATE_ALIAS_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("MH", "Maharashtra", "27"),
    ("KA", "Karnataka", "29"),
    ("DL", "Delhi", "07"),
    ("GJ", "Gujarat", "24"),
)
STATE_TOKENS: tuple[str, ...] = tuple(
    token for pair in STATE_ALIAS_PAIRS for token in pair
)
HSN_CHOICES: tuple[str, ...] = (
    "610910",
    "620342",
    "330499",
    "340111",
    "481910",
    "640399",
)
LEDGER_ACCOUNTS: tuple[str, ...] = (
    "Bank_Account",
    "Sales_Revenue",
    "Output_IGST",
    "Output_CGST",
    "Output_SGST",
    "Purchases",
    "Input_IGST",
    "Input_CGST",
    "Input_SGST",
    "Freight_Inward",
    "Duties_Taxes",
    "Suspense",
)
HYPOTHESIS_SETTINGS = settings(max_examples=75, derandomize=True, deadline=None)


def _money_strategy(min_paise: int, max_paise: int) -> st.SearchStrategy[Decimal]:
    return st.integers(min_value=min_paise, max_value=max_paise).map(
        lambda paise: Decimal(paise) / HUNDRED
    )


def _apparel_discount_strategy(
    mrp: Decimal, discount_pct: int
) -> Decimal:
    raw = (mrp * Decimal(discount_pct) / HUNDRED).quantize(
        PAISE, rounding=ROUND_DOWN
    )
    ceiling = mrp - PAISE if mrp > PAISE else ZERO
    if raw < ZERO:
        return ZERO
    return min(raw, ceiling)


def _date_strategy() -> st.SearchStrategy[date]:
    return st.dates(min_value=date(2024, 4, 1), max_value=date(2027, 3, 31))


def _supply_date_strategy() -> st.SearchStrategy[date]:
    return st.one_of(
        st.dates(min_value=date(2024, 4, 1), max_value=date(2025, 9, 21)),
        st.dates(min_value=date(2025, 9, 22), max_value=date(2027, 3, 31)),
    )


@st.composite
def _voucher_strategy(draw: st.DrawFn) -> Voucher:
    pair_count = draw(st.integers(min_value=1, max_value=6))
    lines: list[Posting] = []
    for _ in range(pair_count):
        amount = draw(_money_strategy(1, 5_000_000))
        debit_account = draw(st.sampled_from(LEDGER_ACCOUNTS))
        credit_account = draw(st.sampled_from(LEDGER_ACCOUNTS))
        lines.append(Posting(account=debit_account, dr=amount, cr=ZERO))
        lines.append(Posting(account=credit_account, dr=ZERO, cr=amount))
    return Voucher(
        posting_date=date(2026, 12, 5),
        purpose="Property test balanced voucher",
        lines=tuple(lines),
    )


@st.composite
def _unbalanced_pair_strategy(draw: st.DrawFn) -> tuple[Voucher, Voucher]:
    voucher = draw(_voucher_strategy())
    delta = draw(_money_strategy(1, 100_000))
    mutated_lines = list(voucher.lines)
    first = mutated_lines[0]
    if first.dr > ZERO:
        mutated_lines[0] = Posting(
            account=first.account, dr=first.dr + delta, cr=first.cr
        )
    else:
        mutated_lines[0] = Posting(
            account=first.account, dr=first.dr, cr=first.cr + delta
        )
    unbalanced = Voucher(
        posting_date=voucher.posting_date,
        purpose="Property test unbalanced voucher",
        lines=tuple(mutated_lines),
    )
    return voucher, unbalanced


class TestPropertyGSTLedger(unittest.TestCase):
    @HYPOTHESIS_SETTINGS
    @given(
        mrp=_money_strategy(1, 25_000_000),
        discount_pct=st.integers(min_value=0, max_value=100),
        seller_state=st.sampled_from(STATE_TOKENS),
        buyer_state=st.sampled_from(STATE_TOKENS),
        supply_date=_date_strategy(),
    )
    def test_prop_apparel_gst_invariants(
        self,
        mrp: Decimal,
        discount_pct: int,
        seller_state: str,
        buyer_state: str,
        supply_date: date,
    ) -> None:
        discount = _apparel_discount_strategy(mrp, discount_pct)
        self.assertGreaterEqual(discount, ZERO)
        self.assertLess(discount, mrp)

        result = compute_apparel_gst(
            mrp=mrp,
            discount=discount,
            seller_state=seller_state,
            buyer_state=buyer_state,
            supply_date=supply_date,
        )

        self.assertGreater(result.paid_amount, ZERO)
        self.assertEqual(result.taxable_value + result.total_tax, result.paid_amount)
        self.assertEqual(result.total_tax, result.igst + result.cgst + result.sgst)
        if result.supply_type == TaxSupplyType.INTRA_STATE:
            self.assertEqual(result.igst, ZERO)
            self.assertEqual(result.cgst, result.sgst)
        else:
            self.assertEqual(result.supply_type, TaxSupplyType.INTER_STATE)
            self.assertEqual(result.cgst, ZERO)
            self.assertEqual(result.sgst, ZERO)
            self.assertEqual(result.igst, result.total_tax)

        for value in (
            result.taxable_value,
            result.cgst,
            result.sgst,
            result.igst,
            result.total_tax,
        ):
            self.assertGreaterEqual(value, ZERO)

        if supply_date >= GST_2_0_DATE:
            threshold = Decimal("2500.00")
            low_rate = Decimal("0.05")
            high_rate = Decimal("0.18")
        else:
            threshold = Decimal("1000.00")
            low_rate = Decimal("0.05")
            high_rate = Decimal("0.12")

        if result.metadata.get("dead_zone"):
            # The statutory MRP dead zone intentionally uses the higher rate and routes
            # the invoice to CA review; assert that documented branch rather than skipping it.
            self.assertEqual(result.gst_rate, high_rate)
            self.assertLessEqual(result.taxable_value, threshold)
        else:
            expected_rate = low_rate if result.taxable_value <= threshold else high_rate
            self.assertEqual(result.gst_rate, expected_rate)

    @HYPOTHESIS_SETTINGS
    @given(
        mrp=_money_strategy(1, 25_000_000),
        discount_pct=st.integers(min_value=0, max_value=100),
        seller_pair=st.sampled_from(STATE_ALIAS_PAIRS),
        buyer_pair=st.sampled_from(STATE_ALIAS_PAIRS),
        supply_date=_date_strategy(),
    )
    def test_prop_apparel_state_normalization_equivalence(
        self,
        mrp: Decimal,
        discount_pct: int,
        seller_pair: tuple[str, str, str],
        buyer_pair: tuple[str, str, str],
        supply_date: date,
    ) -> None:
        discount = _apparel_discount_strategy(mrp, discount_pct)
        baseline = compute_apparel_gst(
            mrp, discount, seller_pair[0], buyer_pair[0], supply_date
        )
        baseline_key = (
            baseline.supply_type,
            baseline.taxable_value,
            baseline.igst,
            baseline.cgst,
            baseline.sgst,
        )
        for seller_alias in seller_pair:
            for buyer_alias in buyer_pair:
                candidate = compute_apparel_gst(
                    mrp, discount, seller_alias, buyer_alias, supply_date
                )
                self.assertEqual(
                    (
                        candidate.supply_type,
                        candidate.taxable_value,
                        candidate.igst,
                        candidate.cgst,
                        candidate.sgst,
                    ),
                    baseline_key,
                )

    @HYPOTHESIS_SETTINGS
    @given(
        item_specs=st.lists(
            st.tuples(
                st.sampled_from(HSN_CHOICES),
                st.integers(min_value=1, max_value=10),
                _money_strategy(100, 2_500_000),
                st.integers(min_value=0, max_value=100),
            ),
            min_size=1,
            max_size=6,
        ),
        seller_state=st.sampled_from(("MH", "KA", "DL", "GJ")),
        buyer_state=st.sampled_from(("MH", "KA", "DL", "GJ")),
        invoice_date=_supply_date_strategy(),
    )
    def test_prop_multislab_d2c_gst_invariants(
        self,
        item_specs: list[tuple[str, int, Decimal, int]],
        seller_state: str,
        buyer_state: str,
        invoice_date: date,
    ) -> None:
        items: list[MultiSlabItemInput] = []
        for idx, (hsn_code, quantity_int, unit_mrp, discount_pct) in enumerate(
            item_specs
        ):
            discount = _apparel_discount_strategy(unit_mrp, discount_pct)
            items.append(
                MultiSlabItemInput(
                    sku=f"PROP-{idx}",
                    description="Property item",
                    hsn_code=hsn_code,
                    quantity=Decimal(quantity_int),
                    mrp_inclusive=unit_mrp,
                    discount_amount=discount,
                )
            )
        request = MultiSlabCheckRequest(
            seller_state=seller_state,
            buyer_state=buyer_state,
            items=items,
            supply_date=invoice_date,
        )
        result = compute_d2c_gst(request)

        self.assertEqual(result.total_cgst, result.total_sgst)
        self.assertEqual(
            result.total_tax, result.total_igst + result.total_cgst + result.total_sgst
        )
        self.assertEqual(result.total_taxable + result.total_tax, result.total_paid)
        self.assertEqual(
            sum((line.taxable_value for line in result.items), ZERO),
            result.total_taxable,
        )
        self.assertEqual(
            sum((line.total_tax for line in result.items), ZERO), result.total_tax
        )
        if result.supply_type == TaxSupplyType.INTRA_STATE:
            self.assertEqual(result.total_igst, ZERO)
        else:
            self.assertEqual(result.supply_type, TaxSupplyType.INTER_STATE)
            self.assertEqual(result.total_cgst, ZERO)
            self.assertEqual(result.total_sgst, ZERO)
        for amount in (
            result.total_taxable,
            result.total_cgst,
            result.total_sgst,
            result.total_igst,
            result.total_tax,
        ):
            self.assertGreaterEqual(amount, ZERO)

    @HYPOTHESIS_SETTINGS
    @given(vouchers=st.lists(_voucher_strategy(), min_size=1, max_size=12))
    def test_prop_ledger_balanced_and_order_invariant(
        self, vouchers: list[Voucher]
    ) -> None:
        ledger = Ledger()
        for voucher in vouchers:
            ledger.post(voucher)
        trial = ledger.trial_balance()
        total_dr = sum((p.dr for p in trial), ZERO)
        total_cr = sum((p.cr for p in trial), ZERO)
        self.assertEqual(total_dr, total_cr)
        self.assertEqual(sum((p.dr - p.cr for p in trial), ZERO), ZERO)
        forward = {p.account: (p.dr, p.cr) for p in trial}

        reversed_ledger = Ledger()
        for voucher in reversed(vouchers):
            reversed_ledger.post(voucher)
        reversed_trial = reversed_ledger.trial_balance()
        reversed_map = {p.account: (p.dr, p.cr) for p in reversed_trial}
        self.assertEqual(forward, reversed_map)

    @HYPOTHESIS_SETTINGS
    @given(pair=_unbalanced_pair_strategy())
    def test_prop_ledger_rejects_any_unbalanced_voucher(
        self, pair: tuple[Voucher, Voucher]
    ) -> None:
        balanced, unbalanced = pair
        ledger = Ledger()
        ledger.post(balanced)
        before_balances = dict(ledger.balances_map)
        before_vouchers = list(ledger.vouchers)

        with self.assertRaises(UnbalancedVoucherError):
            ledger.post(unbalanced)

        self.assertEqual(dict(ledger.balances_map), before_balances)
        self.assertEqual(list(ledger.vouchers), before_vouchers)

    @HYPOTHESIS_SETTINGS
    @given(
        output_igst=_money_strategy(0, 50_000_000),
        output_cgst=_money_strategy(0, 50_000_000),
        output_sgst=_money_strategy(0, 50_000_000),
        itc_igst=_money_strategy(0, 50_000_000),
        itc_cgst=_money_strategy(0, 50_000_000),
        itc_sgst=_money_strategy(0, 50_000_000),
        opening_itc_igst=_money_strategy(0, 50_000_000),
        opening_itc_cgst=_money_strategy(0, 50_000_000),
        opening_itc_sgst=_money_strategy(0, 50_000_000),
    )
    def test_prop_gstr3b_rule_88a_and_sec_49_4_invariants(
        self,
        output_igst: Decimal,
        output_cgst: Decimal,
        output_sgst: Decimal,
        itc_igst: Decimal,
        itc_cgst: Decimal,
        itc_sgst: Decimal,
        opening_itc_igst: Decimal,
        opening_itc_cgst: Decimal,
        opening_itc_sgst: Decimal,
    ) -> None:
        res = compute_gstr3b_utilization(
            output_igst=output_igst,
            output_cgst=output_cgst,
            output_sgst=output_sgst,
            rcm_igst=ZERO,
            itc_igst=itc_igst,
            itc_cgst=itc_cgst,
            itc_sgst=itc_sgst,
            table_4a3_rcm_itc=ZERO,
            table_4a5_eligible_itc=itc_igst + itc_cgst + itc_sgst,
            opening_itc_igst=opening_itc_igst,
            opening_itc_cgst=opening_itc_cgst,
            opening_itc_sgst=opening_itc_sgst,
        )

        # Rule 88A: IGST ITC is exhausted before any CGST/SGST ITC is applied.
        igst_credit_used = (
            res.igst_itc_used_for_igst
            + res.igst_itc_used_for_cgst
            + res.igst_itc_used_for_sgst
        )
        non_igst_credit_used = (
            res.cgst_itc_used_for_igst
            + res.cgst_itc_used_for_cgst
            + res.sgst_itc_used_for_igst
            + res.sgst_itc_used_for_sgst
        )
        if non_igst_credit_used > ZERO:
            self.assertEqual(res.closing_itc_igst, ZERO)
            self.assertEqual(igst_credit_used, res.itc_igst_available)

        # Sec 49(4): CGST credit never offsets SGST liability and vice versa.
        self.assertEqual(getattr(res, "cgst_itc_used_for_sgst", ZERO), ZERO)
        self.assertEqual(getattr(res, "sgst_itc_used_for_cgst", ZERO), ZERO)
        self.assertNotIn("cgst_itc_used_for_sgst", type(res).model_fields)
        self.assertNotIn("sgst_itc_used_for_cgst", type(res).model_fields)

        # Exact settlement per tax head: ITC applied + cash payable == outward liability.
        self.assertEqual(res.itc_used_on_igst + res.cash_payable_igst, res.output_igst)
        self.assertEqual(res.itc_used_on_cgst + res.cash_payable_cgst, res.output_cgst)
        self.assertEqual(res.itc_used_on_sgst + res.cash_payable_sgst, res.output_sgst)
        self.assertEqual(
            res.itc_used_on_igst,
            res.igst_itc_used_for_igst
            + res.cgst_itc_used_for_igst
            + res.sgst_itc_used_for_igst,
        )
        self.assertEqual(
            res.itc_used_on_cgst,
            res.igst_itc_used_for_cgst + res.cgst_itc_used_for_cgst,
        )
        self.assertEqual(
            res.itc_used_on_sgst,
            res.igst_itc_used_for_sgst + res.sgst_itc_used_for_sgst,
        )

        # Exact per-head Electronic Credit Ledger conservation.
        self.assertEqual(
            opening_itc_igst + itc_igst - igst_credit_used,
            res.closing_itc_igst,
        )
        self.assertEqual(
            opening_itc_cgst
            + itc_cgst
            - (res.cgst_itc_used_for_igst + res.cgst_itc_used_for_cgst),
            res.closing_itc_cgst,
        )
        self.assertEqual(
            opening_itc_sgst
            + itc_sgst
            - (res.sgst_itc_used_for_igst + res.sgst_itc_used_for_sgst),
            res.closing_itc_sgst,
        )
        self.assertGreaterEqual(res.closing_itc_igst, ZERO)
        self.assertGreaterEqual(res.closing_itc_cgst, ZERO)
        self.assertGreaterEqual(res.closing_itc_sgst, ZERO)


if __name__ == "__main__":
    unittest.main()
