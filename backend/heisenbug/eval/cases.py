"""The answer key (flaky_zoo/cases.yaml) as typed cases.

The answer key is used ONLY to score results. Nothing from it is given to the agents.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class EvalCase:
    id: str
    nodeid: str
    category: str                 # a RootCause value, or "NONE" for a stable control test
    reproducible: bool = True     # False: no perturbation can force it (honest answer: inconclusive)
    direction: str = "increase"   # "decrease": the trigger makes it PASS (network)
    polluter: str | None = None
    trigger: dict[str, Any] = field(default_factory=dict)

    @property
    def is_control(self) -> bool:
        return self.category == "NONE"


def load_cases(path: Path) -> list[EvalCase]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))["cases"]
    return [EvalCase(id=c["id"], nodeid=c["nodeid"], category=c["category"],
                     reproducible=c.get("reproducible", True),
                     direction=c.get("direction", "increase"), polluter=c.get("polluter"),
                     trigger=c.get("trigger") or {}) for c in raw]


def select(cases: list[EvalCase], wanted: list[str] | None) -> list[EvalCase]:
    """Pick cases by id, by category (e.g. TIME), or "controls". None = all."""
    if not wanted:
        return list(cases)
    keys = {w.strip() for w in wanted if w.strip()}
    out = [c for c in cases if c.id in keys or c.category in keys
           or ("controls" in keys and c.is_control)]
    unknown = keys - {c.id for c in cases} - {c.category for c in cases} - {"controls"}
    if unknown:
        raise ValueError(f"unknown case ids/categories: {sorted(unknown)}")
    return out
