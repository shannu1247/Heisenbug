"""History agent: uses git history to find when the flakiness may have started.

Tools (via MCP): git.git_log, git.git_show from the third-party mcp-server-git (repo_path is
bound by the host), and codeintel.log_for_path (git_log cannot filter by file).
"""

from __future__ import annotations

import json
from collections.abc import Callable

from pydantic import BaseModel

from ..domain import HistoryReport
from ..llm import LLMGateway
from .base import AgentRun, AgentStep, ToolBox, run_tool_agent

SYSTEM = """You read git history to help explain a flaky test.
Find recent commits that touched the test file or the code it uses, and say which ones
could have introduced the flakiness (short commit hashes in suspect_commits).
If the history shows nothing useful, say so plainly. Do not guess.
Use at most 3 tool calls, then call submit_result."""


class HistoryInput(BaseModel):
    repo_path: str
    target: str
    files_of_interest: list[str]


async def investigate(llm: LLMGateway, toolbox: ToolBox, inp: HistoryInput,
                      on_step: Callable[[str, AgentStep], None] | None = None,
                      max_steps: int = 4) -> AgentRun[HistoryReport]:
    return await run_tool_agent(agent="history", llm=llm, system=SYSTEM,
                                user=json.dumps(inp.model_dump()), toolbox=toolbox,
                                output_model=HistoryReport, max_steps=max_steps, on_step=on_step)
