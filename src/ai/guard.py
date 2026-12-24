"""Shared safety rails for every AI call: plain reasons, retries, the monthly budget and ledgers.

Lives inside ``src/ai/``; never imports ``src.engine``.
"""

from __future__ import annotations

import json
import logging
import os
import random
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

from src import secrets as secret_store
from src.ai.models import (
    DEFAULT_CHAT_MODEL,
    model_label,
    resolve_model_pricing,
    thinking_level_for,
)
from src.paths import get_user_data_dir

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Reasons and the words a founder reads
# ---------------------------------------------------------------------------

AI_OFF = "ai_off"
NO_KEY = "no_key"
WRONG_KEY = "wrong_key"
BUDGET_REACHED = "budget_reached"
OFFLINE = "offline"
BUSY = "busy"
CUT_OFF = "cut_off"
BLOCKED = "blocked"
FAILED = "failed"

# reason -> (message on a bill, message in chat and the browser helper)
_MESSAGES: dict[str, tuple[str, str]] = {
    AI_OFF: (
        "AI is off, so Lemon has not read this. Check the bill and type the details yourself.",
        "AI is off, so Lemon is working from your saved numbers and built-in rules.",
    ),
    NO_KEY: (
        "AI reading is off because no Gemini key is saved. Add it in Setup, or check this "
        "bill yourself.",
        "AI help is off because no Gemini key is saved. Add it in Setup.",
    ),
    WRONG_KEY: (
        "AI reading is paused: Google did not accept your Gemini key. Check the key in Setup, "
        "or check this bill yourself.",
        "AI help is paused: Google did not accept your Gemini key. Check the key in Setup.",
    ),
    OFFLINE: (
        "Lemon could not reach Google, so it did not read this bill. Check your internet, or "
        "check this bill yourself.",
        "Lemon could not reach Google. Check your internet and try again.",
    ),
    BUSY: (
        "Google's AI was busy, so Lemon did not read this bill. Try again in a few minutes, or "
        "check it yourself.",
        "Google's AI is busy right now. Try again in a few minutes.",
    ),
    CUT_OFF: (
        "The AI answer stopped halfway, so Lemon did not use it. Try again, or check this bill "
        "yourself.",
        "The AI answer stopped halfway, so Lemon did not use it. Try asking again.",
    ),
    BLOCKED: (
        "Google's AI would not read this document. Check this bill yourself.",
        "Google's AI would not answer that.",
    ),
    FAILED: (
        "AI reading did not work this time. Try again, or check this bill yourself.",
        "AI help did not work this time. Try again.",
    ),
}


def format_rupees(amount: Decimal) -> str:
    """"Rs 1,00,000" (Indian grouping), with paise only when there are any."""
    value = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    whole, paise = f"{abs(value):.2f}".split(".")
    head, tail = whole[:-3], whole[-3:]
    groups: list[str] = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    grouped = ",".join([*groups, tail])
    sign = "-" if value < 0 else ""
    return f"{sign}Rs {grouped}" if paise == "00" else f"{sign}Rs {grouped}.{paise}"


def founder_message(
    reason: str,
    surface: str = "bill",
    *,
    budget: Decimal | None = None,
    feature_cap: bool = False,
) -> str:
    """Plain words for a reason code. ``surface`` is "bill" or "help"."""
    on_bill = surface == "bill"
    if reason == BUDGET_REACHED:
        lead = "AI reading is paused" if on_bill else "AI help is paused"
        amount = format_rupees(
            budget if budget is not None else secret_store.read_ai_budget()
        )
        if feature_cap:
            tail = "or check this bill yourself." if on_bill else "or carry on by hand."
            return (
                f"{lead}: this month's {amount} allowance for this kind of AI check is used up. "
                f"It starts again next month, {tail}"
            )
        tail = "or check this bill yourself." if on_bill else "or carry on by hand."
        return (
            f"{lead}: this month's AI budget of {amount} is used up. Raise it in Setup, {tail}"
        )
    return _MESSAGES.get(reason, _MESSAGES[FAILED])[0 if on_bill else 1]


class AIError(RuntimeError):
    """An AI call that produced no usable answer. ``reason`` is machine-readable."""

    def __init__(
        self, reason: str, *, budget: Decimal | None = None, feature_cap: bool = False
    ) -> None:
        self.reason = reason
        self.budget = budget
        self.feature_cap = feature_cap
        super().__init__(self.message_for("help"))

    def message_for(self, surface: str) -> str:
        return founder_message(
            self.reason, surface, budget=self.budget, feature_cap=self.feature_cap
        )


# ---------------------------------------------------------------------------
# Retries
# ---------------------------------------------------------------------------

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_ATTEMPTS = 3
RETRY_BASE_DELAY_S = 1.0
MAX_RETRY_DELAY_S = 65.0
# Helium at its deepest thinking takes up to a minute, so three tries need room.
RETRY_TOTAL_LIMIT_S = 180.0


def reason_for_status(response: httpx.Response) -> str:
    status = response.status_code
    if status in {401, 403}:
        return WRONG_KEY
    if status == 400 and (
        "API_KEY_INVALID" in response.text or "API key not valid" in response.text
    ):
        return WRONG_KEY
    if status == 429 or status >= 500:
        return BUSY
    return FAILED


def _retry_after_seconds(response: httpx.Response) -> float:
    raw = (response.headers.get("Retry-After") or "").strip()
    if not raw:
        return 0.0
    try:
        seconds = float(raw)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(raw) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            return 0.0
    return seconds if 0 < seconds < float("inf") else 0.0


def send_with_retries(
    send: Callable[[float], httpx.Response],
    *,
    timeout_s: float,
    sleep_fn: Callable[[float], None] = time.sleep,
    jitter_fn: Callable[[], float | Decimal] = random.random,
    base_delay_s: float = RETRY_BASE_DELAY_S,
) -> httpx.Response:
    """Call ``send(timeout)`` up to three times; return a 2xx response or raise ``AIError``.

    Retries 429/500/502/503/504, connection errors and timeouts with exponential backoff
    and jitter, honouring Retry-After, inside ``RETRY_TOTAL_LIMIT_S``.
    """
    started = time.monotonic()
    reason = FAILED
    for attempt in range(MAX_ATTEMPTS):
        remaining = RETRY_TOTAL_LIMIT_S - (time.monotonic() - started)
        response: httpx.Response | None = None
        try:
            response = send(min(timeout_s, max(remaining, 1.0)))
        except httpx.TransportError as exc:
            logger.warning("AI request did not get through: %s", type(exc).__name__)
            reason = OFFLINE
        except httpx.HTTPError as exc:
            logger.warning("AI request failed: %s", type(exc).__name__)
            raise AIError(FAILED) from exc
        else:
            if response.is_success:
                return response
            reason = reason_for_status(response)
            logger.warning("AI request returned HTTP %d", response.status_code)
            if response.status_code not in RETRY_STATUSES:
                raise AIError(reason)
        if attempt == MAX_ATTEMPTS - 1:
            break
        delay = _retry_after_seconds(response) if response is not None else 0.0
        if not delay:
            delay = base_delay_s * (2**attempt) * (1 + float(jitter_fn()) / 2)
        delay = min(delay, MAX_RETRY_DELAY_S)
        if time.monotonic() - started + delay >= RETRY_TOTAL_LIMIT_S:
            break
        sleep_fn(delay)
    raise AIError(reason)


# ---------------------------------------------------------------------------
# Ledgers and the monthly budget
# ---------------------------------------------------------------------------

_IST = timezone(timedelta(hours=5, minutes=30))
_LEDGER_LOCK = threading.Lock()
_BUDGET_LOCK = threading.Lock()
_PENDING: dict[int, Decimal] = {}  # estimates of calls that have not been recorded yet


def default_ai_ledger_path() -> Path:
    # Always beside the books, so the budget is the same whichever folder Lemon starts in.
    return get_user_data_dir() / "reports" / "ai_cost_ledger.jsonl"


def default_decisions_ledger_path() -> Path:
    override = os.getenv("LEMON_DECISIONS_LEDGER", "").strip()
    if override:
        return Path(override).expanduser()
    return get_user_data_dir() / "reports" / "decisions_ledger.jsonl"


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Stop two Lemon processes (app and command line) writing one ledger at once."""
    with path.with_name(f"{path.name}.lock").open("a+b") as handle:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def append_row(path: Path, row: dict[str, Any]) -> None:
    """Append one JSON line, whole, even with many calls finishing together."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(row) + "\n").encode("utf-8")
    with _LEDGER_LOCK, _file_lock(path):
        with path.open("ab") as handle:
            handle.write(data)


def read_rows(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Could not read AI ledger: %s", type(exc).__name__)
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line, parse_float=Decimal)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def month_key(moment: datetime) -> str:
    """Calendar month in Indian time, as "YYYY-MM"."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(_IST).strftime("%Y-%m")


def month_rows(path: Path, now: datetime | None = None) -> list[dict[str, Any]]:
    """Rows of the current Indian month. Rows without a readable time do not count."""
    wanted = month_key(now or datetime.now(timezone.utc))
    kept = []
    for row in read_rows(path):
        try:
            stamp = datetime.fromisoformat(str(row.get("ts", "")))
        except ValueError:
            continue
        if month_key(stamp) == wanted:
            kept.append(row)
    return kept


def row_cost(row: dict[str, Any]) -> Decimal:
    raw = row.get("inr_cost", row.get("cost_inr", "0"))
    try:
        cost = Decimal(str(raw))
    except InvalidOperation:
        return Decimal("0")
    return cost if cost.is_finite() and cost > 0 else Decimal("0")


def month_spend(
    paths: Iterable[Path], *, feature: str | None = None, now: datetime | None = None
) -> Decimal:
    total = Decimal("0")
    for path in {p.resolve(): p for p in paths}.values():
        for row in month_rows(path, now):
            if feature is None or str(row.get("feature", "")).strip() == feature:
                total += row_cost(row)
    return total


@contextmanager
def reserve(paths: tuple[Path, ...], budget: Decimal, estimate: Decimal) -> Iterator[None]:
    """Hold room for one call, or raise ``AIError(budget_reached)`` before it is made."""
    token = object()
    with _BUDGET_LOCK:
        spent = month_spend(paths) + sum(_PENDING.values(), Decimal("0"))
        if spent >= budget or spent + estimate > budget:
            raise AIError(BUDGET_REACHED, budget=budget)
        _PENDING[id(token)] = estimate
    try:
        yield
    finally:
        with _BUDGET_LOCK:
            _PENDING.pop(id(token), None)


# Cautious output-token guesses by thinking level (live Helium XHIGH calls cost up to Rs 8.61).
_OUTPUT_ESTIMATE = {"MINIMAL": 2_000, "LOW": 4_000, "MEDIUM": 8_000, "HIGH": 12_000, "XHIGH": 16_000}


def estimate_call_inr(model: str, thinking: str, input_tokens: int, usd_to_inr: Decimal) -> Decimal:
    input_usd, output_usd, _known = resolve_model_pricing(model)
    output_tokens = _OUTPUT_ESTIMATE.get(thinking_level_for(model, thinking), 8_000)
    usd = (input_tokens * input_usd + output_tokens * output_usd) / Decimal("1000000")
    return usd * usd_to_inr


# ---------------------------------------------------------------------------
# Status and the free key check
# ---------------------------------------------------------------------------

GEMINI_MODEL_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}"
_MONTHS = (
    "January February March April May June July August September October November December"
).split()


def _chat_model_settings() -> tuple[str, str]:
    dotenv = secret_store.load_dotenv()
    model = secret_store.get_setting("AI_MODEL_CHAT", DEFAULT_CHAT_MODEL, dotenv)
    thinking = secret_store.get_setting("AI_THINKING_LEVEL", "", dotenv).strip().upper()
    return model, thinking


def _money(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def ai_status(now: datetime | None = None) -> dict[str, Any]:
    """Everything the Setup screen and ``lemon ai status`` show. Money is strings."""
    moment = now or datetime.now(timezone.utc)
    state = secret_store.read_ai_state()
    model, thinking = _chat_model_settings()
    budget = secret_store.read_ai_budget()
    paths = (default_ai_ledger_path(), default_decisions_ledger_path())
    spent = month_spend(paths, now=moment)
    calls = sum(
        1 for path in paths for row in month_rows(path, moment) if not row.get("offline")
    )
    remaining = max(budget - spent, Decimal("0"))
    rate = secret_store.read_usd_to_inr()
    any_enabled = state.enabled or state.datalab_enabled
    paused = any_enabled and (
        remaining <= 0
        or (state.enabled and estimate_call_inr(model, thinking, 1_000, rate) > remaining)
    )
    india = moment.astimezone(_IST)
    return {
        "key_saved": state.key_saved,
        "key_preview": secret_store.mask_secret(state.key),
        "enabled": state.enabled,
        "consent_given": state.consent_given,
        "consent_at": state.consent_at,
        "consent_outdated": state.consent_outdated,
        "model_label": model_label(model, thinking),
        "monthly_budget_inr": _money(budget),
        "spent_this_month_inr": _money(spent),
        "remaining_inr": _money(remaining),
        "month_label": f"{_MONTHS[india.month - 1]} {india.year}",
        "calls_this_month": calls,
        "paused": paused,
        "pause_reason": founder_message(BUDGET_REACHED, "bill", budget=budget) if paused else "",
        "managed_by_environment": state.managed_by_environment,
        "what_is_sent": secret_store.what_is_sent(),
        "datalab_key_saved": state.datalab_saved,
        "datalab_key_preview": secret_store.mask_secret(state.datalab_key),
        "datalab_enabled": state.datalab_enabled,
    }


def check_key(transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    """One free model-details request: does the saved key work for the chosen model?"""
    state = secret_store.read_ai_state()
    model, thinking = _chat_model_settings()
    label = model_label(model, thinking)

    def outcome(ok: bool, reason: str, message: str) -> dict[str, Any]:
        return {"ok": ok, "reason": reason, "message": message, "model_label": label}

    if not state.key_saved:
        return outcome(False, NO_KEY, "Save your Gemini key first, then check it.")
    try:
        with httpx.Client(transport=transport) as client:
            send_with_retries(
                lambda timeout: client.get(
                    GEMINI_MODEL_URL.format(model=model),
                    headers={"x-goog-api-key": state.key},
                    timeout=timeout,
                ),
                timeout_s=15.0,
            )
    except AIError as exc:
        if exc.reason == FAILED:
            return outcome(False, FAILED, f"Google did not offer {label} to this key.")
        return outcome(False, exc.reason, exc.message_for("help"))
    return outcome(True, "", f"Your key works with {label}.")
