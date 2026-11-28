"""Fix Proposer agent: writes a SMALL patch for a CONFIRMED root cause.

The patch is never trusted: the Fix Verifier node runs it in the sandbox under the exact
trigger (50 runs) and normally (20 runs). Only then a human is asked to approve it.

Tools (via MCP, see config/permissions.yaml): codeintel.read_source, codeintel.get_test_context.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable

from pydantic import BaseModel, Field

from ..domain import CodeEvidence, FixProposal, Hypothesis, PerturbationSpec
from ..llm import LLMGateway
from .base import AgentRun, AgentStep, ToolBox, run_tool_agent

SYSTEM = """You fix flaky tests. The root cause below is CONFIRMED by experiments.
Read the relevant code with the tools, then submit a minimal unified diff
(paths relative to the repository root, like "--- a/tests/x.py" / "+++ b/tests/x.py").
Good fixes remove the cause, for example: reset shared state in a fixture, inject or freeze
the clock, use timezone-aware datetimes, seed or inject randomness, sort before comparing,
wait for the real event instead of sleeping, use tmp_path / free ports, release resources.
Never just retry, skip, or loosen the assertion so it always passes.
If you cannot write a safe fix, set status "needs_evidence" and say what you need.
The diff must be a plain unified diff (NOT "*** Begin Patch"). Keep the change small: prefer
editing an existing file. Example:
--- a/tests/test_x.py
+++ b/tests/test_x.py
@@ -1,3 +1,4 @@
 from app import state
+state.CACHE.clear()
 
 def test_x():
To add a new file use "--- /dev/null" and "+++ b/path/new_file.py"."""

_DIFF_PATH = re.compile(r"^(?:---|\+\+\+) (?:[ab]/)?(\S+)", re.MULTILINE)


class FixInput(BaseModel):
    target: str
    hypothesis: Hypothesis
    evidence: list[CodeEvidence]
    trigger_preceding: list[str] = Field(default_factory=list)
    trigger_perturbations: list[PerturbationSpec] = Field(default_factory=list)
    failure_message: str = ""
    previous_attempts: list[str] = Field(default_factory=list, description="why earlier fixes failed")


def diff_problems(diff: str) -> list[str]:
    problems = []
    for path in _DIFF_PATH.findall(diff):
        if path == "/dev/null":
            continue
        if path.startswith("/") or ".." in path.split("/") or ":" in path:
            problems.append(f"unsafe path in diff: {path}")
    if re.search(r"pytest\.mark\.(skip|flaky)|@pytest\.mark\.xfail|reruns", diff):
        problems.append("the diff skips or retries the test instead of fixing it")
    return problems


async def propose(llm: LLMGateway, toolbox: ToolBox, inp: FixInput,
                  on_step: Callable[[str, AgentStep], None] | None = None,
                  max_steps: int = 5) -> AgentRun[FixProposal]:
    run = await run_tool_agent(agent="fixer", llm=llm, system=SYSTEM,
                               user=json.dumps(inp.model_dump(mode="json")), toolbox=toolbox,
                               output_model=FixProposal, max_steps=max_steps, on_step=on_step)
    if run.output is not None and run.output.status == "proposed":
        problems = diff_problems(run.output.diff)
        if problems:  # guardrail: an unsafe or cheating patch becomes "needs_evidence"
            run.output = FixProposal(status="needs_evidence", diff="",
                                     explanation="Rejected by guardrail: " + "; ".join(problems),
                                     evidence_request="a fix that removes the cause")
    return run
