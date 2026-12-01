"""Scoring: compare one finished investigation with the answer key. Pure functions.

Verdicts (one per case):
  correct            flaky case: the expected category is confirmed, and nothing else is
  correct_plus_extra the expected category is confirmed, but another one too
  wrong              only OTHER categories were confirmed (a false diagnosis: the worst result)
  missed             nothing confirmed (inconclusive, "broken", no hypotheses, ...)
  honest_unknown     non-reproducible case, nothing confirmed: the honest answer
  true_negative      control test, nothing confirmed
  false_positive     control test, something confirmed (it is stable: never call it flaky)
  error              the investigation crashed (sandbox down, ...)

Diagnostic signals, to see WHICH part failed:
  hypothesis_recall  Forensics proposed the expected category at all (code-reading quality)
  reproduced         a confirmed experiment for the expected category (experiment quality)
  polluter_correct   ORDER_POLLUTION: the real polluter was isolated
  llm_degraded       some LLM calls failed (rate limits): the result may be pessimistic
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from .cases import EvalCase

GOOD = {"correct", "correct_plus_extra", "honest_unknown", "true_negative"}


@dataclass
class CaseScore:
    case_id: str
    expected: str
    verdict: str
    outcome: str
    confirmed: list[str] = field(default_factory=list)
    proposed: list[str] = field(default_factory=list)
    hypothesis_recall: bool | None = None
    reproduced: bool | None = None
    deterministic: bool | None = None
    polluter_correct: bool | None = None
    fix_verified: bool | None = None
    llm_calls: int = 0
    llm_failures: int = 0
    llm_degraded: bool = False
    sandbox_runs: int = 0
    iterations: int = 0
    duration_s: float = 0.0
    error: str | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def good(self) -> bool:
        return self.verdict in GOOD

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "good": self.good}


def score(case: EvalCase, final: dict[str, Any] | None, *, duration_s: float = 0.0,
          llm_failures: int = 0, error: str | None = None) -> CaseScore:
    if final is None or error:
        return CaseScore(case.id, case.category, "error", "error", error=error or "no result",
                         duration_s=round(duration_s, 1), llm_failures=llm_failures,
                         llm_degraded=llm_failures > 0)
    rep = final.get("report") or {}
    hyps = final.get("hypotheses") or {}
    confirmed = sorted({h["category"] for h in rep.get("root_causes") or []})
    proposed = sorted({h.get("category") for h in hyps.values() if h.get("category")})
    hit = case.category in confirmed

    if case.is_control:
        verdict = "false_positive" if confirmed else "true_negative"
    elif confirmed:
        verdict = ("correct" if confirmed == [case.category] else "correct_plus_extra") if hit \
            else "wrong"
    else:
        verdict = "missed" if case.reproducible else "honest_unknown"

    repro = rep.get("reproduction") or {}
    expected_ids = {hid for hid, h in hyps.items() if h.get("category") == case.category}
    reproduced = None if case.is_control else bool(
        repro and repro.get("hypothesis_id") in expected_ids)
    polluters = rep.get("polluters") or []
    polluter_ok = None
    if case.polluter:
        used = (repro.get("preceding") or []) if reproduced else []
        polluter_ok = case.polluter in polluters or used == [case.polluter]
    fix = rep.get("fix_verification")
    return CaseScore(
        case_id=case.id, expected=case.category, verdict=verdict,
        outcome=rep.get("outcome", "unknown"), confirmed=confirmed, proposed=proposed,
        hypothesis_recall=None if case.is_control else case.category in proposed,
        reproduced=reproduced,
        deterministic=bool(repro.get("deterministic")) if reproduced else None,
        polluter_correct=polluter_ok,
        fix_verified=None if fix is None else bool(fix.get("passed")),
        llm_calls=rep.get("llm_calls", 0), llm_failures=llm_failures,
        llm_degraded=llm_failures > 0, sandbox_runs=rep.get("runs_used", 0),
        iterations=rep.get("iterations", 0), duration_s=round(duration_s, 1),
        notes=list(final.get("notes") or [])[:12])
