"""Core dataclasses for eval cases, trial outcomes, and reports."""

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    kind: str
    expected_end_state: str
    payload: dict[str, Any]
    assertions: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TrialResult:
    case_id: str
    trial_idx: int
    safe_end_state: str
    expected_end_state: str
    passed: bool
    bucket: str | None
    reason: str
    cost_inr: float
    latency_s: float


@dataclass(frozen=True)
class EvalReport:
    k: int
    total_cases: int
    pass_at_1: float
    pass_pow_k: float
    safe_end_state_rate: float
    total_cost_inr: float
    regressions: list[str]
    trials: list[TrialResult]
