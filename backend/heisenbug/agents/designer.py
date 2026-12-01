"""Experiment Designer agent: turns hypotheses into concrete experiments.

It gets the perturbation CATALOG (kind + JSON schema of params). The catalog comes from the
MCP tool `testlab.list_perturbations`, discovered at runtime (McpLab.list_perturbations).

Every planned experiment is checked by code before it is accepted:
  - the kind exists in the catalog and its params match that kind's JSON schema
  - tests named in `preceding` / `with` really exist
  - the total number of runs fits the budget
Problems are sent back to the LLM to fix (see LLMGateway.structured(check=...)).
"""

from __future__ import annotations

import json

import jsonschema
from pydantic import BaseModel, Field

from ..domain import CodeEvidence, ExperimentOutcome, Hypothesis, PlannedExperiment
from ..llm import LLMGateway

SYSTEM = """You design experiments for a flaky-test investigation.
Each experiment runs ONE target test many times inside a sandbox, with "perturbations"
(controlled changes) that should make it fail IF the hypothesis is true.
Rules:
- Use only perturbation kinds from the catalog, with params matching their schema.
- For ORDER_POLLUTION: put suspected polluting tests in "preceding" (they run first).
- For PARALLEL_CONFLICT: use the "parallel" kind with partner tests in "with".
- Use a list of seeds (a sweep) when you do not know which seed fails.
- Do not repeat an experiment that already ran. Prefer the most decisive experiment.
- If earlier single changes found nothing, COMBINE two changes in one experiment. Many bugs
  only appear together, e.g. a far-ahead or far-behind timezone (Pacific/Kiritimati,
  Pacific/Pago_Pago) PLUS a clock near midnight UTC.
- Times near midnight, month end, year end, weekends and DST changes are the most revealing.
- At most one experiment per hypothesis. Use 30 runs unless told otherwise.
- Use the code evidence: if it names the test that writes the shared state, put exactly
  that test in "preceding". Never guess unrelated tests.
- goal "fail" (normal): the test usually passes; design changes that make it FAIL.
  goal "pass": the test fails EVERY time in the sandbox; design changes that should make it
  PASS if the hypothesis is true (e.g. freeze the clock on a weekday, enable the network)."""


class DesignerInput(BaseModel):
    target: str
    hypotheses: list[Hypothesis]
    catalog: list[dict] = Field(description="from testlab.list_perturbations")
    known_tests: list[str] = Field(default_factory=list, max_length=60)
    runs_left: int
    past: list[ExperimentOutcome] = Field(default_factory=list)
    evidence: list[CodeEvidence] = Field(default_factory=list, max_length=12)
    goal: str = Field("fail", pattern="^(fail|pass)$")


class DesignerPlan(BaseModel):
    experiments: list[PlannedExperiment] = Field(min_length=1, max_length=4)


def _signature(perturbations: list, preceding: list[str]) -> str:
    """Same changes + same preceding tests = same experiment (order of perturbations ignored)."""
    parts = sorted(json.dumps(p.model_dump(), sort_keys=True) for p in perturbations)
    return json.dumps([parts, list(preceding)])


def check_plan(inp: DesignerInput, plan: DesignerPlan) -> list[str]:
    """Deterministic validation. Returns problems (empty = OK)."""
    problems = []
    kinds = {c["kind"]: c for c in inp.catalog}
    hyp_ids = {h.id for h in inp.hypotheses}
    known = set(inp.known_tests)
    already = {_signature(o.perturbations, o.preceding) for o in inp.past}
    total = 0
    for i, e in enumerate(plan.experiments):
        where = f"experiments[{i}]"
        if e.hypothesis_id not in hyp_ids:
            problems.append(f"{where}: unknown hypothesis_id {e.hypothesis_id!r}")
        for p in e.perturbations:
            kind = kinds.get(p.kind)
            if kind is None:
                problems.append(f"{where}: unknown kind {p.kind!r}; use one of {sorted(kinds)}")
                continue
            try:
                jsonschema.validate(p.params, kind["params_schema"])
            except jsonschema.ValidationError as err:
                problems.append(f"{where}: {p.kind} params invalid: {err.message}")
            for t in p.params.get("with", []) if p.kind == "parallel" else []:
                if known and t not in known:
                    problems.append(f"{where}: test {t!r} does not exist")
        for t in e.preceding:
            if known and t not in known:
                problems.append(f"{where}: preceding test {t!r} does not exist")
        if e.preceding and inp.target in e.preceding:
            problems.append(f"{where}: the target cannot be in preceding")
        if not e.perturbations and not e.preceding:
            problems.append(f"{where}: an experiment needs at least one change")
        elif _signature(e.perturbations, e.preceding) in already:
            problems.append(f"{where}: this exact experiment already ran; design a different one")
        total += e.runs
    if total > inp.runs_left:
        problems.append(f"total runs {total} exceed the budget of {inp.runs_left}")
    return problems


def _compact(inp: DesignerInput) -> str:
    return json.dumps({
        "target": inp.target,
        "goal": inp.goal,
        "hypotheses": [{"id": h.id, "category": h.category, "statement": h.statement,
                        "evidence": [{"file": e.file, "line": e.line, "snippet": e.snippet,
                                      "why": e.why} for e in inp.evidence
                                     if e.id in h.evidence_ids]}
                       for h in inp.hypotheses],
        "catalog": [{"kind": c["kind"], "description": c["description"],
                     "params_schema": c["params_schema"]} for c in inp.catalog],
        "known_tests": inp.known_tests,
        "already_ran": [{"hypothesis": o.hypothesis_id,
                         "perturbations": [p.model_dump() for p in o.perturbations],
                         "preceding": o.preceding, "verdict": o.verdict} for o in inp.past],
        "runs_left": inp.runs_left,
    })


async def design(llm: LLMGateway, inp: DesignerInput) -> DesignerPlan:
    return await llm.structured(agent="designer", system=SYSTEM, user=_compact(inp),
                                schema=DesignerPlan, check=lambda plan: check_plan(inp, plan))
