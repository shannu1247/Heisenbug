"""McpLab: the graph's Lab, implemented with MCP tool calls through the hub.

Same interface as ThreadedLab (graph/services.py), so the graph does not change. Each method
calls under the ROLE that the permission policy expects (intake, runner, ...).

Error mapping (what the graph's RetryPolicy sees):
  "[lab_error] ..." tool error or transport failure  ->  LabError   (retried by the node)
  "[bad_input] ..." tool error, invalid arguments      ->  ValueError (not retried)
  approval missing                                     ->  PermissionError
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..graph.services import LabError
from .hub import (
    ApprovalRequired,
    CallResult,
    InvalidArguments,
    MCPHub,
    PermissionDenied,
    ToolNotFound,
    TransportError,
)

ProgressHook = Callable[[str, float, float | None, str | None], None]


class McpLab:
    def __init__(self, hub: MCPHub, on_progress: ProgressHook | None = None) -> None:
        self.hub = hub
        self.on_progress = on_progress

    async def _call(self, role: str, tool: str, args: dict[str, Any], *,
                    approved: bool = False) -> dict:
        async def progress(p: float, total: float | None, message: str | None) -> None:
            if self.on_progress:
                self.on_progress(tool, p, total, message)

        try:
            res: CallResult = await self.hub.call(role, tool, args, approved=approved,
                                                  progress=progress)
        except (ApprovalRequired, PermissionDenied) as e:
            raise PermissionError(str(e)) from e
        except (InvalidArguments, ToolNotFound) as e:
            raise ValueError(str(e)) from e
        except TransportError as e:
            raise LabError(str(e)) from e
        if res.is_error:
            if "[bad_input]" in res.text:
                raise ValueError(res.text.split("[bad_input]", 1)[1].strip())
            raise LabError(res.text.replace("[lab_error]", "").strip()[:500])
        if res.data is None:
            raise LabError(f"{tool} returned no structured result")
        return res.data

    async def list_perturbations(self) -> list[dict]:
        return (await self._call("designer", "testlab.list_perturbations", {}))["kinds"]

    async def collect_tests(self) -> list[str]:
        return (await self._call("intake", "testlab.collect_tests", {}))["tests"]

    async def run_experiment(self, target: str, preceding: list[str], perturbations: list[dict],
                             runs: int, *, approved: bool = False) -> dict:
        return await self._call("runner", "testlab.run_experiment",
                                {"target": target, "preceding": preceding,
                                 "perturbations": perturbations, "runs": runs},
                                approved=approved)

    async def find_polluter(self, target: str, candidates: list[str]) -> dict:
        return await self._call("runner", "testlab.find_polluter",
                                {"target": target, "candidates": candidates})

    async def verify_patch(self, target: str, diff: str, preceding: list[str],
                           perturbations: list[dict], runs: int, baseline_runs: int, *,
                           approved: bool = False) -> dict:
        return await self._call("fix_verifier", "testlab.verify_patch",
                                {"target": target, "diff": diff, "preceding": preceding,
                                 "perturbations": perturbations, "runs": runs,
                                 "baseline_runs": baseline_runs}, approved=approved)

    async def apply_patch(self, diff: str, *, approved: bool = False) -> dict:
        # The change to the working tree goes through codeintel (it owns the repo files).
        return await self._call("applier", "codeintel.apply_patch", {"diff": diff},
                                approved=approved)
