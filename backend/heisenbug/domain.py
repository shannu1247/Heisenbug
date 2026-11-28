"""The shared "note formats" every agent reads and writes (the whiteboard, ARCHITECTURE §2.3).

Agents never pass free text to each other. They pass these typed objects, so code can check them.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class RootCause(StrEnum):
    ORDER_POLLUTION = "ORDER_POLLUTION"
    TIME = "TIME"
    TIMEZONE_LOCALE = "TIMEZONE_LOCALE"
    RANDOMNESS = "RANDOMNESS"
    HASH_ORDER = "HASH_ORDER"
    ASYNC_TIMING = "ASYNC_TIMING"
    PARALLEL_CONFLICT = "PARALLEL_CONFLICT"
    RESOURCE_LEAK = "RESOURCE_LEAK"
    ENVIRONMENT = "ENVIRONMENT"
    EXTERNAL_DEPENDENCY = "EXTERNAL_DEPENDENCY"
    UNKNOWN = "UNKNOWN"


HypothesisStatus = Literal["open", "testing", "confirmed", "refuted", "inconclusive"]


class CodeEvidence(BaseModel):
    """A clue found in the code. Referenced by id (E1, E2, ...) instead of copying the code around."""

    id: str
    file: str
    line: int = Field(ge=0)
    snippet: str = Field(max_length=400)
    why: str = Field(max_length=300, description="Why this line is suspicious")


class Hypothesis(BaseModel):
    id: str
    category: RootCause
    statement: str = Field(max_length=300)
    evidence_ids: list[str] = Field(default_factory=list)
    prior: float = Field(ge=0, le=1)
    status: HypothesisStatus = "open"
    experiment_ids: list[str] = Field(default_factory=list)


class PerturbationSpec(BaseModel):
    kind: str
    params: dict[str, Any] = Field(default_factory=dict)


class PlannedExperiment(BaseModel):
    """One experiment, as designed by the Experiment Designer (not yet run)."""

    hypothesis_id: str
    perturbations: list[PerturbationSpec] = Field(default_factory=list, max_length=4)
    preceding: list[str] = Field(default_factory=list, max_length=50)
    runs: int = Field(20, ge=5, le=100)
    why: str = Field(max_length=300)


class ExperimentOutcome(BaseModel):
    """A finished experiment + the deterministic verdict about its hypothesis."""

    experiment_id: str
    hypothesis_id: str
    perturbations: list[PerturbationSpec]
    preceding: list[str] = Field(default_factory=list)
    failures: int
    runs: int  # passes + failures (errors excluded)
    errors: int
    verdict: Literal["confirmed", "refuted", "inconclusive"]
    deterministic: bool
    reason: str


class SupervisorDecision(BaseModel):
    action: Literal["experiment", "find_polluter", "propose_fix", "report"]
    hypothesis_ids: list[str] = Field(default_factory=list, max_length=4)
    rationale: str = Field(max_length=400, description="Short, user-facing reason")


class HistoryReport(BaseModel):
    summary: str = Field(max_length=600)
    suspect_commits: list[str] = Field(default_factory=list, max_length=5)


class ForensicsReport(BaseModel):
    evidence: list[CodeEvidence] = Field(default_factory=list, max_length=12)
    hypotheses: list[Hypothesis] = Field(min_length=1, max_length=5)


class FixProposal(BaseModel):
    status: Literal["proposed", "needs_evidence"]
    diff: str = Field("", max_length=6000, description="unified diff, empty if needs_evidence")
    explanation: str = Field(max_length=600)
    evidence_request: str = Field("", max_length=300)

    @field_validator("diff")
    @classmethod
    def _looks_like_unified_diff(cls, v: str) -> str:
        if v and not ("--- " in v and "+++ " in v and "@@" in v):
            raise ValueError("diff must be a unified diff with ---, +++ and @@ lines")
        return v
