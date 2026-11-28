"""codeintel MCP server (stdio): reads and analyses ONE repository, statically.

Tools      get_test_context, scan_nondeterminism, find_shared_state, read_source, search_code,
           log_for_path, apply_patch (destructive: the hub only allows it after human approval)
Resources  repo://tree, repo://file/{+path}
Prompts    hypothesis_from_findings, fix_for_category

Run:  python -m mcp_servers.codeintel.server --repo flaky_zoo
The repository's code is never imported or executed here (that only happens in the sandbox).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from ..testlab import patching
from . import files
from .context import Index, find_shared_state, get_test_context
from .repo import Repo, RepoError
from .scan import scan_nondeterminism

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                            openWorldHint=False)

CATEGORY_FIXES = {  # keys = heisenbug.domain.RootCause
    "ORDER_POLLUTION": "Reset the shared state in a fixture (yield, then restore), or stop "
                       "sharing it. Do not reorder tests.",
    "TIME": "Inject or freeze the clock (pass `now` in, or patch it in the test).",
    "TIMEZONE_LOCALE": "Use timezone-aware datetimes / UTC explicitly instead of local time.",
    "RANDOMNESS": "Seed or inject the random source; for uuid/os.urandom, inject the generator.",
    "HASH_ORDER": "Sort before comparing or joining; compare sets as sets.",
    "ASYNC_TIMING": "Wait for the real event (join, Event.wait, await the future), not a fixed "
                    "sleep; do not assert on wall-clock durations.",
    "PARALLEL_CONFLICT": "Use tmp_path, free ports (bind to 0) and per-test databases.",
    "RESOURCE_LEAK": "Release what you acquire (with-blocks, fixtures with teardown).",
    "ENVIRONMENT": "Resolve paths from __file__, set env vars with monkeypatch.",
    "EXTERNAL_DEPENDENCY": "Replace the network call with a fake or a recorded response.",
}


def build_server(repo_root: Path) -> MCPServer:
    repo = Repo(repo_root)
    index_box: dict[str, Index] = {}

    def index() -> Index:  # rebuilt after apply_patch, cached otherwise
        if "i" not in index_box:
            index_box["i"] = Index(repo)
        return index_box["i"]

    def guard(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (RepoError, ValueError, FileNotFoundError) as e:
            raise ToolError(str(e)) from e

    mcp = MCPServer("codeintel", version="0.1.0",
                    instructions=f"Static code intelligence for the repository at {repo.root.name}. "
                                 "All paths are relative to the repository root.")

    @mcp.tool(annotations=READ_ONLY, structured_output=True)
    def get_test_context(nodeid: str) -> dict[str, Any]:
        """The test's source, its fixtures (conftest chain), the repo functions it calls
        (with source), the shared state it reads/writes, and nondeterminism clues."""
        return guard(lambda: _get_ctx(repo, nodeid, index()))

    @mcp.tool(annotations=READ_ONLY, structured_output=True)
    def scan_nondeterminism(paths: list[str]) -> dict[str, Any]:
        """AST scan of files/folders for clock, timezone, randomness, set order, env reads,
        sleeps, timing, threads, network, fixed ports/paths, global mutation and leaks."""
        return guard(lambda: _scan(repo, paths))

    @mcp.tool(annotations=READ_ONLY, structured_output=True)
    def find_shared_state(nodeid: str) -> dict[str, Any]:
        """Module-level state and env vars this test reads that OTHER tests write
        (candidate polluters), and whether those tests restore it."""
        return guard(lambda: _shared(repo, nodeid, index()))

    @mcp.tool(annotations=READ_ONLY, structured_output=True)
    def read_source(path: str, start: int = 1, end: int | None = None) -> dict[str, Any]:
        """Read lines start..end (max 200) of a file, with line numbers."""
        return guard(files.read_source, repo, path, start, end)

    @mcp.tool(annotations=READ_ONLY, structured_output=True)
    def search_code(pattern: str, glob: str | None = None) -> dict[str, Any]:
        """Regex search over the repository (max 50 matches). glob filters paths, e.g. 'src/*'."""
        return guard(files.search_code, repo, pattern, glob)

    @mcp.tool(annotations=READ_ONLY, structured_output=True)
    def log_for_path(path: str, limit: int = 10) -> dict[str, Any]:
        """Recent git commits that touched one file (newest first)."""
        return guard(files.log_for_path, repo, path, limit)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                                          idempotentHint=True, openWorldHint=False),
              structured_output=True)
    def apply_patch(diff: str, approved: bool = False) -> dict[str, Any]:
        """Apply a VERIFIED unified diff to the working tree. All-or-nothing, idempotent.
        Destructive: the host must get human approval and pass approved=true."""
        if not approved:  # server-side check: never trust the client alone
            raise ToolError("apply_patch changes the repository: it needs human approval "
                            "(the host passes approved=true after asking)")

        def run() -> dict[str, Any]:
            if patching.is_applied(repo.root, diff):
                return {"applied": True, "already_applied": True, "changed_files": []}
            try:
                changed = patching.apply(repo.root, diff)
            except patching.PatchError as e:
                return {"applied": False, "error": str(e)}
            index_box.clear()
            return {"applied": True, "already_applied": False, "changed_files": changed}
        return guard(run)

    @mcp.resource("repo://tree", mime_type="application/json")
    def repo_tree() -> str:
        """Every file in the repository (ignored folders skipped)."""
        return json.dumps(files.tree(repo))

    @mcp.resource("repo://file/{+path}", mime_type="text/plain")
    def repo_file(path: str) -> str:
        """The full text of one file."""
        return guard(repo.read, path)

    @mcp.prompt()
    def hypothesis_from_findings(nodeid: str, findings: str) -> str:
        """Turn scanner findings into ranked, testable root-cause hypotheses."""
        return (f"Target test: {nodeid}\nFindings:\n{findings}\n\n"
                "Write 1-5 hypotheses, one per root-cause category. For each: the category, "
                "one sentence naming the exact code involved, the finding lines that support it, "
                "and a prior (0-1). Prefer causes the test actually reaches.")

    @mcp.prompt()
    def fix_for_category(category: str) -> str:
        """The house rules for fixing one category of flakiness."""
        rule = CATEGORY_FIXES.get(category.upper(), "Remove the cause; never retry or skip.")
        return (f"Category {category}: {rule}\nWrite a minimal unified diff. Never retry, skip, "
                "or weaken the assertion.")

    return mcp


def _get_ctx(repo: Repo, nodeid: str, index: Index) -> dict[str, Any]:
    return get_test_context(repo, nodeid, index)


def _scan(repo: Repo, paths: list[str]) -> dict[str, Any]:
    return scan_nondeterminism(repo, paths)


def _shared(repo: Repo, nodeid: str, index: Index) -> dict[str, Any]:
    return find_shared_state(repo, nodeid, index)


def main() -> None:
    ap = argparse.ArgumentParser(description="codeintel MCP server (stdio)")
    ap.add_argument("--repo", required=True, type=Path)
    build_server(ap.parse_args().repo).run("stdio")


if __name__ == "__main__":
    main()
