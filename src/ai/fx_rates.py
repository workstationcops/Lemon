"""GST Rule 34(2) compliant historical USD-to-INR exchange rate lookup.

Isolated strictly inside src/ai/ (the only package allowed to make external HTTP calls).
Determines daily GAAP benchmark exchange rates (ECB daily reference via Frankfurter API,
with jsDelivr daily reference fallback) keyed by the Time of Supply / invoice date under
Section 13(3) CGST Act and Rule 34(2) CGST Rules, using exact Decimal arithmetic.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import httpx

logger = logging.getLogger(__name__)

PAISE = Decimal("0.01")
MIN_VALID_USD_INR = Decimal("10.00")
MAX_VALID_USD_INR = Decimal("1000.00")
DEFAULT_OFFLINE_USD_INR = Decimal("85.00")
RULE_34_LEGAL_BASIS = (
    "CGST Rule 34(2) — GAAP exchange rate on Time of Supply date (Section 13(3) CGST Act)"
)

_FX_CACHE: dict[tuple[str, date], FxRateQuote] = {}


@dataclass(frozen=True)
class FxRateQuote:
    """Verified foreign-currency-to-INR exchange rate quote with GAAP / GST Rule 34(2) provenance."""

    rate: Decimal
    requested_date: date
    effective_date: date
    source_label: str
    is_live_reference: bool
    legal_basis: str = RULE_34_LEGAL_BASIS


def _parse_rate_decimal(raw_val: object) -> Decimal | None:
    if raw_val is None or isinstance(raw_val, bool):
        return None
    try:
        dec = Decimal(str(raw_val)).quantize(PAISE, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite() or dec < MIN_VALID_USD_INR or dec > MAX_VALID_USD_INR:
        return None
    return dec


def _parse_iso_date(raw_val: object, fallback: date) -> date:
    if isinstance(raw_val, str) and raw_val.strip():
        try:
            return date.fromisoformat(raw_val.strip()[:10])
        except ValueError:
            return fallback
    return fallback


def _no_offline_rate_quote(currency: str, target: date) -> FxRateQuote:
    return FxRateQuote(
        rate=Decimal("0.00"),
        requested_date=target,
        effective_date=target,
        source_label=(
            f"No live {currency} rate available — type the rate from your card statement"
        ),
        is_live_reference=False,
    )


def lookup_usd_inr_rate(
    as_of: date | None = None,
    *,
    currency: str = "USD",
    offline_mode: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> FxRateQuote:
    """Look up the GAAP-compliant foreign-currency-to-INR reference rate for a Time of Supply date."""
    today = date.today()
    target = min(as_of or today, today)
    cur = (currency or "USD").strip().upper() or "USD"
    cache_key = (cur, target)

    if offline_mode:
        if cur == "USD":
            return FxRateQuote(
                rate=DEFAULT_OFFLINE_USD_INR,
                requested_date=target,
                effective_date=target,
                source_label="Offline fallback placeholder (verify against RBI/FBIL or card rate)",
                is_live_reference=False,
            )
        return _no_offline_rate_quote(cur, target)

    if transport is None and cache_key in _FX_CACHE:
        return _FX_CACHE[cache_key]

    client_kwargs: dict[str, object] = {"timeout": 6}
    if transport is not None:
        client_kwargs["transport"] = transport

    with httpx.Client(**client_kwargs) as client:  # type: ignore[arg-type]
        # Primary provider: ECB official daily reference rate (resolves weekends/holidays to prior business day)
        try:
            resp = client.get(
                f"https://api.frankfurter.dev/v1/{target.isoformat()}",
                params={"base": cur, "symbols": "INR"},
            )
            if resp.status_code == 200:
                data = resp.json()
                rates = data.get("rates") if isinstance(data, dict) else None
                inr_val = rates.get("INR") if isinstance(rates, dict) else None
                parsed_rate = _parse_rate_decimal(inr_val)
                if parsed_rate is not None:
                    eff_date = _parse_iso_date(data.get("date"), target)
                    quote = FxRateQuote(
                        rate=parsed_rate,
                        requested_date=target,
                        effective_date=eff_date,
                        source_label="ECB Daily Reference Rate (Rule 34(2) GAAP)",
                        is_live_reference=True,
                    )
                    if transport is None:
                        _FX_CACHE[cache_key] = quote
                    return quote
        except Exception as exc:
            logger.debug("Primary FX provider lookup failed: %s", type(exc).__name__)

        # Secondary fallback: jsDelivr daily currency reference feed
        try:
            resp2 = client.get(
                f"https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{target.isoformat()}/v1/currencies/{cur.lower()}.json"
            )
            if resp2.status_code == 200:
                data2 = resp2.json()
                cur_map = (
                    data2.get(cur.lower()) or data2.get(cur)
                    if isinstance(data2, dict)
                    else None
                )
                inr_val2 = cur_map.get("inr") if isinstance(cur_map, dict) else None
                parsed_rate2 = _parse_rate_decimal(inr_val2)
                if parsed_rate2 is not None:
                    eff_date2 = _parse_iso_date(data2.get("date"), target)
                    quote2 = FxRateQuote(
                        rate=parsed_rate2,
                        requested_date=target,
                        effective_date=eff_date2,
                        source_label="Daily Reference Rate Feed (Rule 34(2) GAAP)",
                        is_live_reference=True,
                    )
                    if transport is None:
                        _FX_CACHE[cache_key] = quote2
                    return quote2
        except Exception as exc:
            logger.debug("Secondary FX provider lookup failed: %s", type(exc).__name__)

    if cur != "USD":
        return _no_offline_rate_quote(cur, target)
    return FxRateQuote(
        rate=DEFAULT_OFFLINE_USD_INR,
        requested_date=target,
        effective_date=target,
        source_label="Offline fallback placeholder (network unavailable — verify RBI/FBIL rate)",
        is_live_reference=False,
    )
