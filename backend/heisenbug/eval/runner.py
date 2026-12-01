"""Run ONE case through the real investigation graph, without a human.

The approval gates are answered by fixed rules:
  enable_network  approve  (the EXTERNAL_DEPENDENCY cases need it)
  extend_budget   approve  (once: the graph allows a single extension)
  apply_patch     REJECT, always. The evaluation never edits the repository (the zoo is the
                  benchmark); a verified fix is still scored as "fix_verified".
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from langgraph.types import Command

from ..domain import Hypothesis
from ..graph import InvestigationRequest, initial_state
from ..llm import LLMCallRecord
from .cases import EvalCase

AUTO_DECISIONS = {"enable_network": "approve", "extend_budget": "approve",
                  "apply_patch": "reject"}

# Used only for the --offline ablation (no code tools): the Phase 10 starting point.
GENERIC_HYPOTHESES = [
    ("ORDER_POLLUTION", "Another test leaves shared state behind that this test depends on."),
    ("TIME", "The test depends on the current date or time."),
    ("TIMEZONE_LOCALE", "The test depends on the machine's timezone or locale."),
    ("RANDOMNESS", "The test uses unseeded random values."),
    ("HASH_ORDER", "The test depends on the iteration order of a set or dict."),
]


class QuotaExhausted(RuntimeError):
    """Every model hit its DAILY limit: stop the evaluation and resume it later."""


@dataclass
class LLMTracker:
    """The gateway's on_call hook: counts calls and failures for the current case."""

    forward: Callable[[LLMCallRecord], None] | None = None
    calls: int = 0
    failures: int = 0
    daily_limited: set[str] = field(default_factory=set)
    models: set[str] = field(default_factory=set)

    def __call__(self, rec: LLMCallRecord) -> None:
        self.calls += 1
        self.models.add(rec.model)
        if not rec.ok:
            self.failures += 1
            err = (rec.error or "").lower()
            if "per day" in err or "tpd" in err or "rpd" in err:
                self.daily_limited.add(rec.model)
        if self.forward:
            self.forward(rec)

    def reset(self) -> None:
        self.calls = self.failures = 0

    def quota_exhausted(self, configured_models: list[str]) -> bool:
        return bool(configured_models) and set(configured_models) <= self.daily_limited


@dataclass
class RunOptions:
    budget_runs: int = 300
    propose_fix: bool = False
    generic_hypotheses: bool = False  # --offline ablation


def make_request(case: EvalCase, repo_path: str, opts: RunOptions) -> InvestigationRequest:
    hyps = [Hypothesis(id=f"H{i}", category=c, statement=s, prior=0.2)
            for i, (c, s) in enumerate(GENERIC_HYPOTHESES, 1)] if opts.generic_hypotheses else []
    return InvestigationRequest(repo_path=repo_path, target=case.nodeid,
                                budget_runs=opts.budget_runs, propose_fix=opts.propose_fix,
                                initial_hypotheses=hyps)


async def run_case(graph: Any, services: Any, case: EvalCase, repo_path: str, opts: RunOptions,
                   *, on_event: Callable[[dict], None] | None = None,
                   max_pauses: int = 10) -> tuple[dict | None, list[dict], float, str | None]:
    """Returns (final state, events, seconds, error)."""
    thread = f"eval_{case.id}_{uuid.uuid4().hex[:6]}"
    cfg = {"configurable": {"thread_id": thread}}
    payload: Any = initial_state(thread, make_request(case, repo_path, opts))
    events: list[dict] = []
    t0 = time.monotonic()
    try:
        for _ in range(max_pauses + 1):
            async for mode, chunk in graph.astream(payload, cfg, context=services,
                                                   stream_mode=["updates", "custom"]):
                if mode == "custom":
                    events.append(chunk)
                    if on_event:
                        on_event(chunk)
            state = await graph.aget_state(cfg)
            if not state.interrupts:
                return state.values, events, time.monotonic() - t0, None
            ask = state.interrupts[0].value
            decision = AUTO_DECISIONS.get(ask.get("kind"), "reject")
            events.append({"type": "auto_decision", "kind": ask.get("kind"), "decision": decision})
            if on_event:
                on_event(events[-1])
            payload = Command(resume={"decision": decision, "comment": "evaluation: automatic"})
        return None, events, time.monotonic() - t0, f"more than {max_pauses} approval pauses"
    except Exception as e:  # noqa: BLE001 - one broken case must not stop the evaluation
        return None, events, time.monotonic() - t0, f"{type(e).__name__}: {str(e)[:400]}"
