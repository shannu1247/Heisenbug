"""Code Forensics agent: reads the test and the code it uses, finds clues, writes hypotheses.

Tools (via MCP, see config/permissions.yaml): codeintel.get_test_context, codeintel.scan_nondeterminism,
codeintel.find_shared_state, codeintel.read_source, codeintel.search_code.
"""

from __future__ import annotations

import json
from collections.abc import Callable

from pydantic import BaseModel, Field

from ..domain import ForensicsReport, RootCause
from ..llm import LLMGateway
from .base import AgentRun, AgentStep, ToolBox, run_tool_agent

SYSTEM = f"""You are a code forensics expert for flaky tests (tests that sometimes fail).
Goal: find WHY the target test could fail only sometimes.
Use the tools to read the test, its fixtures and the code it calls. Look for:
shared global state changed by other tests, current time, timezone, unseeded randomness,
set/dict iteration order, fixed sleeps or timing assertions, shared files/ports/databases,
resources never released, environment variables or the current folder, network calls.
Then call submit_result with:
- evidence: concrete lines (file, line, snippet, why). Ids E1, E2, ...
- hypotheses: 1-5 possible root causes. Ids H1, H2, ... Each has a category from
  {[c.value for c in RootCause]}. Meaning of each category:
  ORDER_POLLUTION = another test leaves shared state (globals, class attributes, env vars) behind;
  TIME = depends on the calendar date or clock VALUE (now(), today(), weekday, month end);
  TIMEZONE_LOCALE = depends on the machine's timezone or locale (local vs UTC);
  RANDOMNESS = unseeded random values (random, uuid4, os.urandom);
  HASH_ORDER = depends on set/dict iteration order (PYTHONHASHSEED);
  ASYNC_TIMING = depends on SPEED: elapsed-time checks, TTLs, fixed sleeps, races, threads;
  PARALLEL_CONFLICT = collides with tests running at the same time (fixed files, ports, dbs);
  RESOURCE_LEAK = takes resources (pool slots, handles, listeners) and never gives them back;
  ENVIRONMENT = depends on env vars, the current folder or the terminal;
  EXTERNAL_DEPENDENCY = needs the network or another outside service.
  Each hypothesis has a one-sentence statement, the evidence ids that support it,
  and a prior (0-1, how likely you think it is). Different hypotheses = different categories.
Be efficient: usually 2-4 tool calls are enough. Start with codeintel__get_test_context (test
source, fixtures, called code and clues). If the test reads shared/global state or env vars,
call codeintel__find_shared_state: it names the other tests that write that state."""


class ForensicsInput(BaseModel):
    target: str
    failure_messages: list[str] = Field(default_factory=list, max_length=3)
    similar_cases: list[str] = Field(default_factory=list, max_length=3)


def clean_report(r: ForensicsReport) -> ForensicsReport:
    """Guardrails: unique ids, only evidence that exists, one hypothesis per category."""
    evidence = {}
    for i, e in enumerate(r.evidence, 1):
        evidence[e.id] = e.model_copy(update={"id": f"E{i}"})
    seen, hyps = set(), []
    for h in sorted(r.hypotheses, key=lambda h: -h.prior):
        if h.category in seen:
            continue
        seen.add(h.category)
        refs = [evidence[x].id for x in h.evidence_ids if x in evidence]
        hyps.append(h.model_copy(update={"id": f"H{len(hyps) + 1}", "evidence_ids": refs,
                                         "status": "open", "experiment_ids": []}))
    return ForensicsReport(evidence=list(evidence.values()), hypotheses=hyps)


async def investigate(llm: LLMGateway, toolbox: ToolBox, inp: ForensicsInput,
                      on_step: Callable[[str, AgentStep], None] | None = None,
                      max_steps: int = 6) -> AgentRun[ForensicsReport]:
    run = await run_tool_agent(agent="forensics", llm=llm, system=SYSTEM,
                               user=json.dumps(inp.model_dump()), toolbox=toolbox,
                               output_model=ForensicsReport, max_steps=max_steps, on_step=on_step)
    if run.output is not None:
        run.output = clean_report(run.output)
    return run
