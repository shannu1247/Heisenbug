"""The investigation state: LangGraph's shared "whiteboard".

Everything here is plain JSON (dicts, lists, numbers). That keeps checkpoints simple and safe
to save and load. Nodes turn dicts into Pydantic models when they read them.

REDUCERS decide how parallel writes are merged:
  outcomes   : lists are joined   (3 parallel experiments -> 3 outcomes, none lost)
  runs_used  : numbers are added  (each experiment adds its runs)
  hypotheses : dicts are merged by id (the verifier updates H3 without touching H1)
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict

from pydantic import BaseModel, Field

from ..domain import Hypothesis


def merge_by_id(left: dict[str, dict] | None, right: dict[str, dict] | None) -> dict[str, dict]:
    merged = dict(left or {})
    for key, value in (right or {}).items():
        merged[key] = {**merged.get(key, {}), **value}
    return merged


class InvestigationRequest(BaseModel):
    repo_path: str
    target: str
    budget_runs: int = Field(400, ge=50, le=5000)
    # 30, not 20: with 0/20 vs 0/20 a 16% effect is still possible, so nothing could ever be
    # "refuted" (limit 15%). 0/30 vs 0/30 -> at most 11% -> refuted. (Found in Phase 10.)
    baseline_runs: int = Field(30, ge=5, le=200)
    runs_per_experiment: int = Field(30, ge=5, le=100)
    max_iterations: int = Field(6, ge=1, le=12)
    budget_extension_runs: int = Field(200, ge=0, le=2000)
    # Optional: the user's own suspicions (also used when no code tools are connected).
    initial_hypotheses: list[Hypothesis] = Field(default_factory=list, max_length=5)
    ci_failure_messages: list[str] = Field(default_factory=list, max_length=3)
    # False = stop once the root cause is confirmed (no fix proposal/verification). The
    # evaluation uses this to fit the LLM's daily request limit.
    propose_fix: bool = True


class InvestigationState(TypedDict, total=False):
    investigation_id: str
    request: dict
    status: str                    # running | paused | done | failed
    known_tests: list[str]
    baseline: dict | None          # {"failures", "runs", "first_failure", "fingerprints"}
    is_broken: bool
    history: dict | None
    evidence: list[dict]
    hypotheses: Annotated[dict[str, dict], merge_by_id]
    decision: dict | None
    pending: list[dict]            # planned experiments waiting to run
    outcomes: Annotated[list[dict], operator.add]
    runs_used: Annotated[int, operator.add]
    llm_calls: Annotated[int, operator.add]
    iteration: int
    budget_extensions: int
    reproduction: dict | None      # the best confirmed recipe
    polluters: list[str]
    fix: dict | None
    fix_failures: list[str]        # why earlier fixes were rejected
    fix_verification: dict | None
    approvals: Annotated[list[dict], operator.add]
    applied: dict | None
    notes: Annotated[list[str], operator.add]
    report: dict | None


def initial_state(investigation_id: str, request: InvestigationRequest) -> dict[str, Any]:
    return {"investigation_id": investigation_id, "request": request.model_dump(mode="json"),
            "status": "running", "hypotheses": {}, "outcomes": [], "runs_used": 0,
            "llm_calls": 0, "iteration": 0, "budget_extensions": 0, "pending": [],
            "evidence": [], "fix_failures": [], "approvals": [], "notes": [], "polluters": []}
