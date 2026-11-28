"""Supervisor agent: the team leader. Decides the NEXT action. Uses no tools.

It sees only the hypothesis board and experiment results (no code, no logs): small context.
After the LLM answers, deterministic GUARDRAILS check the decision and correct it if it
breaks a rule. The UI shows when a guardrail changed the decision, and why.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from pydantic import BaseModel, Field

from ..domain import ExperimentOutcome, Hypothesis, RootCause, SupervisorDecision
from ..llm import LLMGateway

SYSTEM = """You lead an investigation of ONE flaky test (a test that sometimes fails).
You see the hypothesis board and the results of experiments already run.
Verdicts come from statistics code; trust them, do not re-judge them.

Choose ONE next action:
- "experiment": test open or inconclusive hypotheses (list their ids; most promising first).
- "find_polluter": for an ORDER_POLLUTION hypothesis, search which earlier test causes it.
- "propose_fix": a hypothesis is confirmed; give its id.
- "report": stop. Use when nothing useful is left to test, or the budget is too small.
Prefer the cheapest action that can change the conclusion. Keep the rationale to 1-2 sentences."""


class SupervisorView(BaseModel):
    """Exactly what the Supervisor is allowed to see."""

    target: str
    baseline: str = Field(description="e.g. '0/20 fail normally'")
    hypotheses: list[Hypothesis]
    outcomes: list[ExperimentOutcome] = Field(default_factory=list)
    runs_left: int
    iteration: int
    max_iterations: int
    fix_attempts: int = 0


@dataclass
class SupervisorResult:
    decision: SupervisorDecision
    used_llm: bool
    overridden: bool = False
    override_reason: str = ""


def _compact(view: SupervisorView) -> str:
    board = [{"id": h.id, "category": h.category, "statement": h.statement,
              "prior": round(h.prior, 2), "status": h.status} for h in view.hypotheses]
    results = [{"hypothesis": o.hypothesis_id, "changes": [p.kind for p in o.perturbations]
                + (["preceding"] if o.preceding else []), "failed": f"{o.failures}/{o.runs}",
                "verdict": o.verdict, "reason": o.reason} for o in view.outcomes[-8:]]
    return json.dumps({"target": view.target, "baseline": view.baseline, "board": board,
                       "results": results, "runs_left": view.runs_left,
                       "iteration": f"{view.iteration}/{view.max_iterations}",
                       "fix_attempts": view.fix_attempts}, indent=1)


def _guardrails(view: SupervisorView, d: SupervisorDecision) -> tuple[SupervisorDecision, str]:
    by_id = {h.id: h for h in view.hypotheses}
    confirmed = [h.id for h in view.hypotheses if h.status == "confirmed"]
    testable = [h.id for h in sorted(view.hypotheses, key=lambda h: -h.prior)
                if h.status in ("open", "inconclusive")]

    if d.action == "propose_fix":
        ids = [i for i in d.hypothesis_ids if i in confirmed] or confirmed[:1]
        if ids:
            return d.model_copy(update={"hypothesis_ids": ids[:1]}), ""
        d = SupervisorDecision(action="experiment", hypothesis_ids=testable[:2],
                               rationale="No hypothesis is confirmed yet, so keep testing.")
        reason = "propose_fix needs a confirmed hypothesis"
        return (d, reason) if testable else (_report("Nothing confirmed and nothing left to test."),
                                             reason)

    if d.action == "find_polluter":
        ids = [i for i in d.hypothesis_ids
               if i in by_id and by_id[i].category == RootCause.ORDER_POLLUTION
               and by_id[i].status != "refuted"]
        if ids:
            return d.model_copy(update={"hypothesis_ids": ids[:1]}), ""
        d = d.model_copy(update={"action": "experiment"})

    if d.action == "experiment":
        ids = [i for i in d.hypothesis_ids if i in testable] or testable[:2]
        if ids:
            changed = "" if set(ids) == set(d.hypothesis_ids) else "kept only testable hypotheses"
            return d.model_copy(update={"hypothesis_ids": ids[:3]}), changed
        if confirmed:
            return SupervisorDecision(action="propose_fix", hypothesis_ids=confirmed[:1],
                                      rationale="A hypothesis is confirmed; move to a fix."), \
                "nothing left to test but a hypothesis is confirmed"
        return _report("Every hypothesis has been tested."), "nothing left to test"

    return d, ""  # report is always allowed


def _report(why: str) -> SupervisorDecision:
    return SupervisorDecision(action="report", hypothesis_ids=[], rationale=why)


def _forced(view: SupervisorView) -> SupervisorDecision | None:
    """Cases with only one sensible answer: decided by code, no LLM call (saves tokens)."""
    if view.iteration >= view.max_iterations:
        return _report(f"Iteration limit reached ({view.max_iterations}).")
    if view.runs_left < 5:
        return _report("The experiment budget is used up.")
    if not any(h.status in ("open", "inconclusive", "confirmed") for h in view.hypotheses):
        return _report("All hypotheses were refuted; no root cause found.")
    return None


async def decide_next(llm: LLMGateway, view: SupervisorView) -> SupervisorResult:
    forced = _forced(view)
    if forced:
        return SupervisorResult(forced, used_llm=False)
    raw = await llm.structured(agent="supervisor", system=SYSTEM, user=_compact(view),
                               schema=SupervisorDecision)
    fixed, reason = _guardrails(view, raw)
    return SupervisorResult(fixed, used_llm=True, overridden=bool(reason), override_reason=reason)
