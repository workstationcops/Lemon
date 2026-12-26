"""One table of per-model settings: price, label and how to ask the model to think.

Prices are USD per 1M tokens (standard paid tier); thinking tokens are billed as output.
Source: https://aistudio.google.com/docs/pricing
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

DEFAULT_CHAT_MODEL = "gemini-4-hydrogen"

_ANY_LEVEL = frozenset({"LOW", "MEDIUM", "HIGH", "XHIGH"})
_SWITCHED_OFF_LEVELS = frozenset({"OFF", "NONE"})


@dataclass(frozen=True)
class ModelProfile:
    input_usd: Decimal
    output_usd: Decimal
    label: str
    thinking_levels: frozenset[str]
    default_thinking: str  # "" = leave it to Google
    temperature_zero: bool  # newer models ignore or dislike sampling settings


def _profile(
    input_usd: str,
    output_usd: str,
    label: str,
    *,
    thinking_levels: frozenset[str] = _ANY_LEVEL,
    default_thinking: str = "",
    temperature_zero: bool = True,
) -> ModelProfile:
    return ModelProfile(
        Decimal(input_usd),
        Decimal(output_usd),
        label,
        thinking_levels,
        default_thinking,
        temperature_zero,
    )


def _gemini4(input_usd: str, output_usd: str, label: str) -> ModelProfile:
    return _profile(input_usd, output_usd, label, default_thinking="LOW", temperature_zero=False)


MODEL_PROFILES: dict[str, ModelProfile] = {
    "gemini-helium": _profile(
        "1.50",
        "7.50",
        "Gemini Helium",
        thinking_levels=_ANY_LEVEL | {"MINIMAL"},
        default_thinking="XHIGH",
        temperature_zero=False,
    ),
    "gemini-2.5-flash-lite": _profile("0.10", "0.40", "Gemini 2.5 Flash-Lite"),
    "gemini-2.5-flash": _profile("0.30", "2.50", "Gemini 2.5 Flash"),
    "gemini-3.5-flash-lite": _profile("0.30", "2.50", "Gemini 3.5 Flash-Lite"),
    "gemini-3.5-flash": _profile("1.50", "9.00", "Gemini 3.5 Flash"),
    "gemini-3.6-flash": _profile("1.50", "9.00", "Gemini 3.6 Flash"),
    "gemini-3.8-flash": _profile("1.50", "7.50", "Gemini 3.8 Flash"),
    "gemini-3.1-pro": _profile("2.00", "12.00", "Gemini 3.1 Pro"),
    "gemini-4-hydrogen": _gemini4("1.50", "7.50", "Gemini 4 Hydrogen"),
    "gemini-4-neon": _gemini4("3.00", "15.00", "Gemini 4 Neon"),
    "gemini-4-carbon": _gemini4("4.00", "20.00", "Gemini 4 Carbon"),
    "gemini-decision-1": _profile("0.10", "0.00", "Gemini Decision 1"),
    "gemini-decision-2": _profile("0.10", "0.00", "Gemini Decision 2"),
}

MODEL_PRICING_USD_PER_1M: dict[str, tuple[Decimal, Decimal]] = {
    name: (profile.input_usd, profile.output_usd) for name, profile in MODEL_PROFILES.items()
}

# A model missing from the table is charged at the highest price we know, never a guess below it.
MAX_INPUT_USD = max(profile.input_usd for profile in MODEL_PROFILES.values())
MAX_OUTPUT_USD = max(profile.output_usd for profile in MODEL_PROFILES.values())


def normalize_model_name(model_name: object) -> str:
    cleaned = model_name.strip().lower() if isinstance(model_name, str) else ""
    return cleaned.removeprefix("models/")


def find_profile(model_name: object) -> ModelProfile | None:
    """Return the table row for a model name, allowing suffixes like ``-preview``."""
    cleaned = normalize_model_name(model_name)
    if cleaned in MODEL_PROFILES:
        return MODEL_PROFILES[cleaned]
    matches = [name for name in MODEL_PROFILES if cleaned.startswith(f"{name}-")]
    return MODEL_PROFILES[max(matches, key=len)] if matches else None


def resolve_model_pricing(model_name: str) -> tuple[Decimal, Decimal, bool]:
    """Resolve (input_usd_per_1m, output_usd_per_1m, pricing_known) for a model name."""
    profile = find_profile(model_name)
    if profile is None:
        return MAX_INPUT_USD, MAX_OUTPUT_USD, False
    return profile.input_usd, profile.output_usd, True


def get_model_pricing_usd_per_1m(model_name: str) -> tuple[Decimal, Decimal]:
    """Return (input_usd_per_1m, output_usd_per_1m) for a model name."""
    input_usd, output_usd, _known = resolve_model_pricing(model_name)
    return input_usd, output_usd


def thinking_level_for(model_name: str, requested: str) -> str:
    """Return the thinking level to send ("" = send none) for a model and the saved choice."""
    profile = find_profile(model_name)
    if profile is None:
        cleaned = normalize_model_name(model_name)
        if cleaned == "gemini-4" or cleaned.startswith("gemini-4-"):
            profile = _gemini4(str(MAX_INPUT_USD), str(MAX_OUTPUT_USD), cleaned)
        else:
            return requested if requested in _ANY_LEVEL else ""
    if requested in _SWITCHED_OFF_LEVELS and profile.default_thinking:
        return ""
    return requested if requested in profile.thinking_levels else profile.default_thinking


def uses_temperature_zero(model_name: str) -> bool:
    profile = find_profile(model_name)
    if profile is not None:
        return profile.temperature_zero
    cleaned = normalize_model_name(model_name)
    return not (cleaned == "gemini-4" or cleaned.startswith("gemini-4-"))


def model_label(model_name: str, thinking_level: str = "") -> str:
    """Plain name for screens, for example "Gemini Helium (deepest thinking)"."""
    profile = find_profile(model_name)
    name = profile.label if profile else normalize_model_name(model_name)
    words = {
        "XHIGH": "deepest thinking",
        "HIGH": "deep thinking",
        "MEDIUM": "medium thinking",
        "LOW": "light thinking",
        "MINIMAL": "quick answers",
    }.get(thinking_level_for(model_name, thinking_level), "")
    return f"{name} ({words})" if words else name
