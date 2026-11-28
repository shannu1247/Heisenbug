"""cihistory MCP server (stdio): CI results (JUnit XML) -> flake statistics.

Tools      ingest_junit, flake_stats, rank_flaky_tests, get_test_history
Resource   ci://tests/{+nodeid}

Run:  python -m mcp_servers.cihistory.server --db data/app.db --inbox data/ci
`ingest_junit` only reads files inside --inbox (server-side confinement).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .store import CIError, CIStore

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                            openWorldHint=False)


def build_server(db_path: Path, inbox: Path) -> MCPServer:
    store = CIStore(db_path)
    inbox = inbox.resolve()

    def guard(fn, *args):
        try:
            return fn(*args)
        except (CIError, ValueError) as e:
            raise ToolError(str(e)) from e

    def inbox_file(path: str) -> Path:
        p = (inbox / path).resolve()
        try:
            p.relative_to(inbox)
        except ValueError:
            raise CIError(f"path must be inside the CI inbox: {path!r}") from None
        return p

    mcp = MCPServer("cihistory", version="0.1.0",
                    instructions="Historical CI results per test: pass/fail counts with 95% "
                                 "Wilson intervals and failure fingerprints.")

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                          idempotentHint=True, openWorldHint=False),
              structured_output=True)
    def ingest_junit(path: str, commit: str | None = None) -> dict[str, Any]:
        """Parse one JUnit XML file (relative to the CI inbox) into history rows.
        Ingesting the same file twice is a no-op."""
        return guard(lambda: store.ingest_junit(inbox_file(path), commit))

    @mcp.tool(annotations=READ_ONLY, structured_output=True)
    def flake_stats(nodeid: str) -> dict[str, Any]:
        """Pass/fail counts, failure rate with 95% Wilson interval, top failure fingerprints
        (with an example message), first time it was seen flaky."""
        return guard(store.flake_stats, nodeid)

    @mcp.tool(annotations=READ_ONLY, structured_output=True)
    def rank_flaky_tests(limit: int = 10) -> dict[str, Any]:
        """Tests that both passed and failed in CI, ranked by flake rate x mean duration."""
        return {"tests": guard(store.rank_flaky, limit)}

    @mcp.tool(annotations=READ_ONLY, structured_output=True)
    def get_test_history(nodeid: str, limit: int = 20) -> dict[str, Any]:
        """Raw CI results for one test, newest first."""
        return {"nodeid": nodeid, "runs": guard(store.history, nodeid, limit)}

    @mcp.resource("ci://tests/{+nodeid}", mime_type="application/json")
    def ci_test(nodeid: str) -> str:
        """Flake statistics for one test, as a readable resource."""
        return json.dumps(guard(store.flake_stats, nodeid))

    return mcp


def main() -> None:
    ap = argparse.ArgumentParser(description="cihistory MCP server (stdio)")
    ap.add_argument("--db", type=Path, default=Path("data/app.db"))
    ap.add_argument("--inbox", type=Path, default=Path("data/ci"))
    a = ap.parse_args()
    a.inbox.mkdir(parents=True, exist_ok=True)
    build_server(a.db, a.inbox).run("stdio")


if __name__ == "__main__":
    main()
