"""Pure order-reference matching index for Razorpay settlements."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from src.schema import RazorpaySettlement, ShopifyOrder

_TRAILING_VERSION_PATTERN = re.compile(r"\.\d+$")


@dataclass(frozen=True)
class SettlementMatch:
    order_key: str = ""
    matched_on: str = ""
    candidate_keys: tuple[str, ...] = ()


def _normalize_order_key(raw: str) -> str:
    return raw.strip().lstrip("#").strip().upper()


def _normalize_payment_ref(raw: str) -> str:
    return _TRAILING_VERSION_PATTERN.sub("", raw.strip()).lower()


class OrderReferenceIndex:
    """O(1) reference matcher: payment reference, then order number, then Shopify Id."""

    def __init__(self, orders: Iterable[ShopifyOrder]) -> None:
        self._payment_refs: dict[str, set[str]] = {}
        self._order_keys: dict[str, str] = {}
        self._shopify_ids: dict[str, set[str]] = {}

        for order in orders:
            key = _normalize_order_key(order.order_id)
            if not key:
                continue
            self._order_keys.setdefault(key, key)
            for reference in order.payment_references:
                normalized_ref = _normalize_payment_ref(reference)
                if normalized_ref:
                    self._payment_refs.setdefault(normalized_ref, set()).add(key)
            shopify_id = _normalize_order_key(order.shopify_id)
            if shopify_id:
                self._shopify_ids.setdefault(shopify_id, set()).add(key)

    @staticmethod
    def _resolve(matched: set[str], matched_on: str) -> SettlementMatch | None:
        if not matched:
            return None
        if len(matched) == 1:
            return SettlementMatch(order_key=next(iter(matched)), matched_on=matched_on)
        return SettlementMatch(candidate_keys=tuple(sorted(matched)))

    def match(self, settlement: RazorpaySettlement) -> SettlementMatch:
        references = settlement.match_references

        matched_payment_refs: set[str] = set()
        for reference in references:
            normalized_ref = _normalize_payment_ref(reference)
            if normalized_ref:
                matched_payment_refs.update(self._payment_refs.get(normalized_ref, ()))
        result = self._resolve(matched_payment_refs, "payment_reference")
        if result is not None:
            return result

        values: list[str] = []
        if settlement.order_id:
            values.append(settlement.order_id)
        values.extend(references)

        matched_order_numbers: set[str] = set()
        for value in values:
            normalized = _normalize_order_key(value)
            if normalized in self._order_keys:
                matched_order_numbers.add(self._order_keys[normalized])
        result = self._resolve(matched_order_numbers, "order_number")
        if result is not None:
            return result

        matched_shopify_ids: set[str] = set()
        for value in values:
            normalized = _normalize_order_key(value)
            keys = self._shopify_ids.get(normalized)
            if keys:
                matched_shopify_ids.update(keys)
        result = self._resolve(matched_shopify_ids, "shopify_id")
        if result is not None:
            return result

        return SettlementMatch()
