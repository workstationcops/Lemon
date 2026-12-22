"""Shared outcome type for feature acceptance scenarios."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ScenarioOutcome:
    feature_id: str
    scenario_id: str
    title: str
    passed: bool
    safe_end_state: str
    books_balanced: bool
    metrics: dict[str, Any]
    alerts: tuple[str, ...]
    detail: str
