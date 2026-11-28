"""The real server stack as separate processes: codeintel, cihistory and git over stdio,
testlab over Streamable HTTP. No Docker needed (only tools that do not start containers).
"""

from pathlib import Path

import pytest
from heisenbug.mcp import (
    ApprovalRequired,
    MCPHub,
    McpLab,
    PermissionDenied,
    local_servers,
    serve_testlab_http,
)

ZOO = Path(__file__).resolve().parents[2] / "flaky_zoo"


async def test_the_real_stack_over_stdio_and_http(tmp_path):
    with serve_testlab_http(ZOO) as url:
        servers = local_servers(ZOO, testlab_url=url, ci_db=tmp_path / "app.db",
                                ci_inbox=tmp_path / "ci")
        async with MCPHub(servers, connect_timeout_s=90) as hub:
            status = hub.status()
            assert all(s["connected"] for s in status.values()), status
            assert set(status) == {"codeintel", "cihistory", "git", "testlab"}

            # third-party git server: write tools are discovered but denied
            assert "git.git_commit" in hub.tools
            with pytest.raises(PermissionDenied):
                await hub.call("history", "git.git_commit", {"message": "nope"})
            # repo_path is bound by the host and hidden from the LLM
            assert "repo_path" not in hub.tools["git.git_log"].visible_schema["properties"]
            log = await hub.call("history", "git.git_log", {"max_count": 1})
            assert not log.is_error and "Commit" in log.text

            ctx = await hub.call("forensics", "codeintel.get_test_context",
                                 {"nodeid": "tests/order/test_cache_a_view.py::test_user_absent"})
            assert ctx.data["state_read"] == ["zoo.state.CACHE"]
            stats = await hub.call("forensics", "cihistory.flake_stats", {"nodeid": "x.py::t"})
            assert stats.data["known"] is False

            # testlab over HTTP: discovery works without Docker; approval is enforced
            assert len(await McpLab(hub).list_perturbations()) >= 5
            with pytest.raises(ApprovalRequired):
                await hub.call("runner", "testlab.run_experiment",
                               {"target": "tests/x.py::t",
                                "perturbations": [{"kind": "network", "params": {"enabled": True}}]})
