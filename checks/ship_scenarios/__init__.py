"""Ship-readiness acceptance scenarios, one module per area.

Every module in this package exposes ``SCENARIOS``: a list of
``(feature_id, callable)`` pairs, where each callable takes no arguments and returns a
``checks.scenario_types.ScenarioOutcome``. ``checks.feature_acceptance`` discovers and
runs them automatically, so a new area only needs a new file here.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable

from checks.scenario_types import ScenarioOutcome

ScenarioRunner = Callable[[], ScenarioOutcome]


def discover_ship_scenarios() -> list[tuple[str, ScenarioRunner]]:
    """Return every registered ship-readiness scenario in a stable module order."""
    found: list[tuple[str, ScenarioRunner]] = []
    for info in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
        module = importlib.import_module(f"{__name__}.{info.name}")
        found.extend(getattr(module, "SCENARIOS", []))
    return found
