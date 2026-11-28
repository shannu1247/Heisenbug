"""testlab MCP server (Streamable HTTP): the Docker sandbox, for ONE repository.

Tools      list_perturbations, collect_tests, run_experiment, find_polluter, verify_patch
Resources  testlab://runs/{run_id}       full JSON report of one sandbox run
           testlab://runs/{run_id}/log   the log tails of that run (truncated)

Long tools send MCP PROGRESS notifications (one per repetition), so the client can tell a
slow experiment from a dead one.

Errors are tool results with isError=true and a tagged message:
  "[bad_input] ..."  the request is wrong; retrying the same request will not help
  "[lab_error] ..."  the sandbox failed (Docker down, ...); the host may retry

Run:  python -m mcp_servers.testlab.server --repo flaky_zoo --port 8765
"""

from __future__ import annotations

import argparse
import logging
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import anyio.from_thread
import anyio.to_thread
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .engine import ExperimentReport
from .lab import EngineLab
from .perturbations import KINDS, PerturbationError

log = logging.getLogger(__name__)
MAX_KEPT_REPORTS = 200
LAB_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=False,
                                openWorldHint=False)  # read-only w.r.t. the repository
NEEDS_APPROVAL = sorted(k for k, v in KINDS.items() if v.needs_approval)


def build_server(lab: EngineLab) -> MCPServer:
    reports: OrderedDict[str, ExperimentReport] = OrderedDict()

    def keep(r: ExperimentReport) -> None:
        reports[r.run_id] = r
        while len(reports) > MAX_KEPT_REPORTS:
            reports.popitem(last=False)

    lab.on_report = keep

    async def in_thread(ctx: Context | None, fn: Callable[..., Any], *args: Any,
                        **kwargs: Any) -> Any:
        """Run a blocking lab call in a worker thread; relay its progress as MCP notifications."""
        def progress(i: int, n: int, msg: str) -> None:
            if ctx is None:
                return
            try:
                anyio.from_thread.run(ctx.report_progress, i, n or None, msg)
            except Exception:  # progress is best-effort; never fail the run for it
                log.debug("progress notification failed", exc_info=True)

        if "on_progress" in kwargs:
            kwargs["on_progress"] = progress
        try:
            return await anyio.to_thread.run_sync(lambda: fn(*args, **kwargs))
        except (ValueError, PerturbationError, FileNotFoundError) as e:
            raise ToolError(f"[bad_input] {e}") from e
        except Exception as e:  # Docker down, container crash, ...
            raise ToolError(f"[lab_error] {type(e).__name__}: {str(e)[:400]}") from e

    def check_approval(perturbations: list[dict], approved: bool) -> None:
        wanted = [p["kind"] for p in perturbations if p.get("kind") in NEEDS_APPROVAL
                  and (p.get("params") or {}).get("enabled", True)]
        if wanted and not approved:
            raise ToolError(f"[bad_input] perturbation(s) {wanted} need human approval; "
                            "the host must pass approved=true after asking")

    mcp = MCPServer("testlab", version="0.1.0",
                    instructions=f"Docker sandbox for the repository {lab.repo.name}. Every run is "
                                 "isolated: read-only source mount, no network unless approved.")

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True,
                                          openWorldHint=False), structured_output=True)
    def list_perturbations() -> dict[str, Any]:
        """Every perturbation kind with the JSON schema of its params."""
        return {"kinds": lab.list_perturbations()}

    @mcp.tool(annotations=LAB_READ_ONLY, structured_output=True)
    async def collect_tests(paths: list[str] | None = None) -> dict[str, Any]:
        """`pytest --collect-only` INSIDE the sandbox (collection imports the repo's code)."""
        tests = await in_thread(None, lab.collect_tests, paths)
        return {"count": len(tests), "tests": tests}

    @mcp.tool(annotations=LAB_READ_ONLY, structured_output=True)
    async def run_experiment(target: str, ctx: Context, preceding: list[str] | None = None,
                             perturbations: list[dict[str, Any]] | None = None, runs: int = 20,
                             approved: bool = False) -> dict[str, Any]:
        """Run the target test `runs` times in fresh containers, after `preceding` tests and
        under `perturbations`. Returns pass/fail counts, fingerprints and a run_id."""
        check_approval(perturbations or [], approved)
        return await in_thread(ctx, lab.run_experiment, target, preceding or [],
                               perturbations or [], runs, on_progress=None)

    @mcp.tool(annotations=LAB_READ_ONLY, structured_output=True)
    async def find_polluter(target: str, candidates: list[str], ctx: Context,
                            runs_per_probe: int = 3) -> dict[str, Any]:
        """Bisect `candidates` to find the test(s) that make `target` fail when run first."""
        return await in_thread(ctx, lab.find_polluter, target, candidates, runs_per_probe,
                               on_progress=None)

    @mcp.tool(annotations=LAB_READ_ONLY, structured_output=True)
    async def verify_patch(target: str, diff: str, ctx: Context,
                           preceding: list[str] | None = None,
                           perturbations: list[dict[str, Any]] | None = None, runs: int = 50,
                           baseline_runs: int = 20, approved: bool = False) -> dict[str, Any]:
        """Apply `diff` to a COPY of the repo, then run under the trigger and normally.
        The real repository is never changed."""
        check_approval(perturbations or [], approved)
        return await in_thread(ctx, lab.verify_patch, target, diff, preceding or [],
                               perturbations or [], runs, baseline_runs, on_progress=None)

    @mcp.resource("testlab://runs/{run_id}", mime_type="application/json")
    def run_report(run_id: str) -> str:
        """The full report of one sandbox run (every repetition)."""
        r = reports.get(run_id)
        if r is None:
            raise ToolError(f"unknown or expired run_id {run_id!r}")
        return r.model_dump_json()

    @mcp.resource("testlab://runs/{run_id}/log", mime_type="text/plain")
    def run_log(run_id: str) -> str:
        """The failure messages / log tails of a run's failed and errored repetitions."""
        r = reports.get(run_id)
        if r is None:
            raise ToolError(f"unknown or expired run_id {run_id!r}")
        # failed runs carry the assertion `message`; errored runs (crash/timeout) a `log_tail`
        parts = [f"--- repetition {x.run} ({x.outcome})\n{x.log_tail or x.message}"
                 for x in r.runs if x.outcome in ("failed", "error") and (x.log_tail or x.message)]
        return ("\n".join(parts) or "no failures logged")[-20_000:]

    return mcp


def main() -> None:
    ap = argparse.ArgumentParser(description="testlab MCP server (Streamable HTTP)")
    ap.add_argument("--repo", required=True, type=Path)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    server = build_server(EngineLab(a.repo))
    server.run("streamable-http", host=a.host, port=a.port)


if __name__ == "__main__":
    main()

