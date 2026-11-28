"""What the graph nodes are GIVEN (LangGraph "context"). Not saved in checkpoints.

  llm       : the LLM gateway
  lab       : runs things in the sandbox (Phase 10: EngineLab in-process; Phase 11: MCP client)
  toolboxes : tools per agent, e.g. {"forensics": ..., "history": ..., "fixer": ...}.
              A missing toolbox means "this agent has no tools": the graph skips it honestly.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..agents.base import ToolBox
from ..llm import LLMGateway


class Lab(Protocol):
    async def list_perturbations(self) -> list[dict]: ...
    async def collect_tests(self) -> list[str]: ...
    async def run_experiment(self, target: str, preceding: list[str], perturbations: list[dict],
                             runs: int) -> dict: ...
    async def find_polluter(self, target: str, candidates: list[str]) -> dict: ...
    async def verify_patch(self, target: str, diff: str, preceding: list[str],
                           perturbations: list[dict], runs: int, baseline_runs: int) -> dict: ...
    async def apply_patch(self, diff: str) -> dict: ...


class LabError(RuntimeError):
    """The sandbox could not do its job (Docker down, ...). Nodes retry these."""


class ThreadedLab:
    """Wraps the blocking EngineLab so it can be awaited (runs in a worker thread)."""

    def __init__(self, engine_lab: Any) -> None:
        self._lab = engine_lab

    async def _call(self, fn: Callable, *args: Any, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except (ValueError, FileNotFoundError):
            raise  # bad input: retrying will not help
        except Exception as e:
            raise LabError(f"{type(e).__name__}: {str(e)[:300]}") from e

    async def list_perturbations(self) -> list[dict]:
        return self._lab.list_perturbations()

    async def collect_tests(self) -> list[str]:
        return await self._call(self._lab.collect_tests)

    async def run_experiment(self, target, preceding, perturbations, runs):
        return await self._call(self._lab.run_experiment, target, preceding, perturbations, runs)

    async def find_polluter(self, target, candidates):
        return await self._call(self._lab.find_polluter, target, candidates)

    async def verify_patch(self, target, diff, preceding, perturbations, runs, baseline_runs):
        return await self._call(self._lab.verify_patch, target, diff, preceding, perturbations,
                                runs, baseline_runs)

    async def apply_patch(self, diff):
        return await self._call(self._lab.apply_patch, diff)


@dataclass
class Services:
    llm: LLMGateway
    lab: Lab
    toolboxes: dict[str, ToolBox] = field(default_factory=dict)
