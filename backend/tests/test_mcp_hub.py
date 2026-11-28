"""The MCP host: discovery, the three permission layers, tracing, reconnect, degradation,
McpLab, and the whole investigation graph running through MCP.

Servers run IN-PROCESS here (mcp.Client accepts an MCPServer object) except the reconnect
and unavailable-server tests, which use real subprocesses over stdio. No Docker needed.
"""

import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from heisenbug.agents import forensics
from heisenbug.graph import InvestigationRequest, LabError, Services, build_graph, initial_state
from heisenbug.llm import LLMGateway
from heisenbug.mcp import (
    ApprovalRequired,
    InvalidArguments,
    MCPHub,
    McpLab,
    PermissionDenied,
    Policy,
    ServerConfig,
    ToolNotFound,
)
from helpers import Scripted, calls
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from mcp import StdioServerParameters
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from mcp_servers.codeintel.server import build_server as codeintel_server
from mcp_servers.testlab.perturbations import Perturbation, build_plan, describe_kinds
from mcp_servers.testlab.server import build_server as make_testlab

ZOO = Path(__file__).resolve().parents[2] / "flaky_zoo"
HERE = Path(__file__).resolve().parent
TARGET = "tests/order/test_cache_a_view.py::test_user_absent"
POLLUTER = "tests/order/test_cache_b_login.py::test_login_sets_user"


def J(obj):
    return json.dumps(obj)


# ---------------------------------------------------------------- a toy server

def toy_server(seen: list) -> MCPServer:
    s = MCPServer("toy")

    @s.tool()
    def echo(text: str) -> dict[str, Any]:
        """Echo."""
        seen.append(("echo", text))
        return {"text": text}

    @s.tool()
    def danger(level: int, approved: bool = False) -> dict[str, Any]:
        """Needs approval."""
        seen.append(("danger", approved))
        return {"approved": approved}

    @s.tool()
    def where(repo_path: str, n: int = 1) -> dict[str, Any]:
        """Uses a bound argument."""
        return {"repo_path": repo_path, "n": n}

    @s.tool()
    def broken() -> dict[str, Any]:
        """Always fails."""
        raise ToolError("[lab_error] boom")

    @s.tool()
    def login(user: str, api_token: str, note: str = "") -> dict[str, Any]:
        """Has a secret argument."""
        return {"ok": True}

    return s


POLICY = Policy.from_dict({
    "default": "deny",
    "agents": {"reader": ["toy.echo", "toy.where", "toy.broken", "toy.login"],
               "admin": ["toy.*"]},
    "require_approval": [{"tool": "toy.danger"}],
    "host_only_args": ["approved"],
})


@pytest.fixture
async def toy():
    seen: list = []
    records: list = []
    hub = MCPHub([ServerConfig("toy", toy_server(seen), bind_args={"repo_path": "/bound"})],
                 POLICY, on_call=records.append)
    async with hub:
        yield hub, seen, records


# ---------------------------------------------------------------- discovery and permissions

async def test_discovery_and_role_views(toy):
    hub, _, _ = toy
    assert hub.status()["toy"] == {"connected": True, "tools": 5, "error": None}
    assert [t.qualname for t in hub.tools_for("reader")] == [
        "toy.broken", "toy.echo", "toy.login", "toy.where"]
    assert len(hub.tools_for("admin")) == 5 and hub.tools_for("nobody") == []
    assert hub.toolbox("nobody") is None

    danger = hub.tools["toy.danger"].visible_schema
    where = hub.tools["toy.where"].visible_schema
    assert "approved" not in danger["properties"]                 # host-only: hidden
    assert "repo_path" not in where["properties"]                 # bound: hidden
    assert where.get("required", []) == []
    assert "title" not in json.dumps(where)                       # fewer tokens for the LLM


@pytest.mark.parametrize(("role", "tool", "args", "error", "outcome"), [
    ("reader", "toy.danger", {"level": 1}, PermissionDenied, "denied"),
    ("reader", "toy.nope", {}, ToolNotFound, "unknown_tool"),
    ("reader", "toy.echo", {"text": 5}, InvalidArguments, "invalid"),
    ("reader", "toy.echo", {}, InvalidArguments, "invalid"),
    ("admin", "toy.danger", {"level": 1, "approved": True}, InvalidArguments, "invalid"),
    ("reader", "toy.where", {"repo_path": "/etc"}, InvalidArguments, "invalid"),
    ("admin", "toy.danger", {"level": 1}, ApprovalRequired, "needs_approval"),
])
async def test_refused_calls_never_reach_the_server(toy, role, tool, args, error, outcome):
    hub, seen, records = toy
    with pytest.raises(error):
        await hub.call(role, tool, args)
    assert seen == []
    assert records[-1].outcome == outcome and records[-1].role == role


async def test_approved_call_passes_the_host_only_flag(toy):
    hub, seen, records = toy
    res = await hub.call("admin", "toy.danger", {"level": 2}, approved=True)
    assert res.data == {"approved": True} and seen == [("danger", True)]
    assert records[-1].outcome == "ok" and records[-1].arguments == {"level": 2}


async def test_bound_arguments_are_injected(toy):
    hub, _, _ = toy
    res = await hub.call("reader", "toy.where", {"n": 3})
    assert res.data == {"repo_path": "/bound", "n": 3}


async def test_tool_errors_are_results_not_exceptions(toy):
    hub, _, records = toy
    res = await hub.call("reader", "toy.broken", {})
    assert res.is_error and res.text == "[lab_error] boom"
    assert records[-1].outcome == "tool_error"


async def test_records_are_redacted(toy):
    hub, _, records = toy
    await hub.call("reader", "toy.login", {"user": "a", "api_token": "s3cret", "note": "x" * 999})
    rec = records[-1]
    assert rec.arguments["api_token"] == "***"
    assert len(rec.arguments["note"]) < 260 and rec.arguments["note"].endswith("[999 chars]")


# ---------------------------------------------------------------- agents through MCP

async def test_forensics_agent_uses_real_codeintel_through_the_hub():
    report = {"evidence": [{"id": "E1", "file": "src/zoo/state.py", "line": 10,
                            "snippet": 'CACHE["user"] = user', "why": "login writes CACHE"}],
              "hypotheses": [{"id": "H1", "category": "ORDER_POLLUTION", "prior": 0.8,
                              "statement": "test_login_sets_user leaves a user in CACHE",
                              "evidence_ids": ["E1"]}]}
    llm = Scripted([
        calls(("codeintel.find_shared_state", {"nodeid": TARGET}),
              ("codeintel.apply_patch", {"diff": "x"})),        # not allowed: not even visible
        calls(("submit_result", report)),
    ])
    async with MCPHub([ServerConfig("codeintel", codeintel_server(ZOO))]) as hub:
        tb = hub.toolbox("forensics")
        names = {s.name for s in tb.specs()}
        assert "codeintel.find_shared_state" in names and "codeintel.apply_patch" not in names
        run = await forensics.investigate(LLMGateway(llm, ["m"]), tb,
                                          forensics.ForensicsInput(target=TARGET))
    assert run.status == "done" and run.output.hypotheses[0].category == "ORDER_POLLUTION"
    assert [s.ok for s in run.steps] == [True, False, True]
    assert run.invalid_tool_calls == 1
    tool_reply = next(m for m in llm.sent[1]["messages"] if m["role"] == "tool")["content"]
    assert POLLUTER in tool_reply  # the LLM saw the real analysis result


# ---------------------------------------------------------------- transport failures

async def test_reconnects_after_the_server_process_dies(tmp_path):
    marker = tmp_path / "crashed"
    cfg = ServerConfig("crashy", StdioServerParameters(
        command=sys.executable, args=[str(HERE / "mcp_crashy_server.py"), str(marker)]),
        call_timeout_s=30, errlog=tmp_path / "crashy.log")
    policy = Policy.from_dict({"agents": {"t": ["crashy.*"]}})
    records = []
    async with MCPHub([cfg], policy, on_call=records.append, backoff_s=0.05,
                      connect_timeout_s=60) as hub:
        assert (await hub.call("t", "crashy.ping", {})).data == {"result": "pong"}
        res = await hub.call("t", "crashy.crash_once", {})  # process dies; hub reconnects
        assert res.data == {"result": "survived"} and marker.exists()
        assert records[-1].attempts >= 2 and records[-1].outcome == "ok"
        assert hub._conns["crashy"].generation >= 2
        assert (await hub.call("t", "crashy.ping", {})).data == {"result": "pong"}


async def test_a_server_that_cannot_start_degrades_honestly(tmp_path):
    bad = ServerConfig("ghost", StdioServerParameters(command=sys.executable,
                                                      args=["-c", "import sys; sys.exit(3)"]),
                       errlog=tmp_path / "ghost.log")
    seen: list = []
    policy = Policy.from_dict({"agents": {"r": ["ghost.*", "toy.echo"]}})
    async with MCPHub([bad, ServerConfig("toy", toy_server(seen))], policy, retries=2,
                      backoff_s=0.01, connect_timeout_s=20) as hub:
        st = hub.status()
        assert st["toy"]["connected"] and not st["ghost"]["connected"] and st["ghost"]["error"]
        assert [t.qualname for t in hub.tools_for("r")] == ["toy.echo"]
        with pytest.raises(ToolNotFound, match="unavailable"):
            await hub.call("r", "ghost.anything", {})
        assert (await hub.call("r", "toy.echo", {"text": "still works"})).data["text"]


async def test_a_server_that_connects_late_is_picked_up():
    import anyio
    async with MCPHub([ServerConfig("toy", toy_server([]))], POLICY,
                      connect_timeout_s=0) as hub:  # do not wait at start-up
        for _ in range(100):
            if "toy.echo" in hub.tools:
                break
            await anyio.sleep(0.05)
        assert (await hub.call("reader", "toy.echo", {"text": "hi"})).data == {"text": "hi"}


# ---------------------------------------------------------------- McpLab over testlab

class FakeEngineLab:
    """Stands in for EngineLab behind the REAL testlab MCP server (no Docker)."""

    def __init__(self, repo: Path, *, fail_with: Exception | None = None):
        self.repo, self.on_report, self.fail_with = repo, None, fail_with
        self.calls: list = []

    def list_perturbations(self):
        return describe_kinds()

    def collect_tests(self, paths=None):
        return [TARGET, POLLUTER, "tests/order/test_config.py::test_default_not_debug"]

    def run_experiment(self, target, preceding, perturbations, runs, on_progress=None):
        build_plan([Perturbation(**p) for p in perturbations])  # same validation as EngineLab
        self.calls.append(("run", target, preceding, perturbations, runs))
        if self.fail_with:
            raise self.fail_with
        fails = POLLUTER in preceding
        for i in range(1, runs + 1):
            if on_progress:
                on_progress(i, runs, "failed" if fails else "passed")
        return {"run_id": "run_x", "passes": 0 if fails else runs, "failures": runs if fails else 0,
                "errors": 0, "skipped": 0, "fingerprints": {},
                "first_failure": "AssertionError: user in CACHE" if fails else None,
                "first_error": None, "duration_s": 0.1}

    def find_polluter(self, target, candidates, runs_per_probe=3, on_progress=None):
        return {"polluters": [POLLUTER], "all_candidates_fail": True, "probes": [{}, {}],
                "runs_used": 6}

    def verify_patch(self, target, diff, preceding, perturbations, runs, baseline_runs,
                     on_progress=None):
        self.calls.append(("verify", diff))
        ok = {"passes": runs, "failures": 0, "errors": 0}
        return {"applied": True, "changed_files": ["x"], "trigger": ok,
                "baseline": {**ok, "passes": baseline_runs}, "runs_used": runs + baseline_runs}


async def test_mcp_lab_relays_progress_and_maps_errors():
    progress = []
    engine = FakeEngineLab(ZOO)
    async with MCPHub([ServerConfig("testlab", make_testlab(engine))]) as hub:
        lab = McpLab(hub, on_progress=lambda *a: progress.append(a))
        assert len(await lab.list_perturbations()) == len(describe_kinds())
        assert TARGET in await lab.collect_tests()
        res = await lab.run_experiment(TARGET, [POLLUTER], [], 4)
        assert res["failures"] == 4
        assert [p[1] for p in progress] == [1, 2, 3, 4] and progress[-1][2] == 4

        net = [{"kind": "network", "params": {"enabled": True}}]
        with pytest.raises(PermissionError, match="approval"):
            await lab.run_experiment(TARGET, [], net, 2)
        assert len(engine.calls) == 1  # refused by the hub: never reached the server
        assert (await lab.run_experiment(TARGET, [], net, 2, approved=True))["passes"] == 2

        with pytest.raises(ValueError, match="unknown perturbation kind"):
            await lab.run_experiment(TARGET, [], [{"kind": "nope", "params": {}}], 2)

    broken = FakeEngineLab(ZOO, fail_with=RuntimeError("docker is down"))
    async with MCPHub([ServerConfig("testlab", make_testlab(broken))]) as hub:
        with pytest.raises(LabError, match="docker is down"):
            await McpLab(hub).run_experiment(TARGET, [], [], 2)


# ---------------------------------------------------------------- the whole graph over MCP

FIX = ("--- a/tests/order/test_cache_a_view.py\n+++ b/tests/order/test_cache_a_view.py\n"
       "@@ -1,5 +1,6 @@\n from zoo import state\n \n \n def test_user_absent():\n"
       "+    state.CACHE.clear()\n     assert \"user\" not in state.CACHE\n")


async def test_investigation_runs_end_to_end_through_mcp(tmp_path):
    repo = tmp_path / "zoo"
    shutil.copytree(ZOO, repo, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    engine = FakeEngineLab(repo)
    report = {"evidence": [{"id": "E1", "file": "src/zoo/state.py", "line": 10,
                            "snippet": 'CACHE["user"] = user', "why": "writes CACHE"}],
              "hypotheses": [
                  {"id": "H1", "category": "ORDER_POLLUTION", "prior": 0.8, "evidence_ids": ["E1"],
                   "statement": "test_login_sets_user leaves a user in CACHE"},
                  {"id": "H2", "category": "TIME", "prior": 0.1, "statement": "clock"}]}
    answers = [
        calls(("codeintel.find_shared_state", {"nodeid": TARGET})),          # forensics
        calls(("submit_result", report)),
        J({"action": "experiment", "hypothesis_ids": ["H1"], "rationale": "test it"}),
        J({"experiments": [{"hypothesis_id": "H1", "preceding": [POLLUTER], "runs": 20,
                            "why": "polluter first"}]}),
        J({"action": "propose_fix", "hypothesis_ids": ["H1"], "rationale": "confirmed"}),
        calls(("codeintel.read_source", {"path": "tests/order/test_cache_a_view.py"})),  # fixer
        calls(("submit_result", {"status": "proposed", "diff": FIX, "explanation": "clear"})),
    ]
    servers = [ServerConfig("codeintel", codeintel_server(repo)),
               ServerConfig("testlab", make_testlab(engine))]
    records = []
    async with MCPHub(servers, on_call=records.append) as hub:
        svc = Services(llm=LLMGateway(Scripted(answers), ["m"]), lab=McpLab(hub),
                       toolboxes={r: hub.toolbox(r) for r in ("forensics", "fixer")})
        graph = build_graph(InMemorySaver())
        cfg = {"configurable": {"thread_id": "mcp1"}}
        req = InvestigationRequest(repo_path=str(repo), target=TARGET)
        out = await graph.ainvoke(initial_state("mcp1", req), cfg, context=svc)
        assert out["__interrupt__"][0].value["kind"] == "apply_patch"
        assert "CACHE.clear" not in (repo / "tests/order/test_cache_a_view.py").read_text()

        final = await graph.ainvoke(Command(resume={"decision": "approve"}), cfg, context=svc)

    assert final["report"]["outcome"] == "fixed"
    assert final["report"]["root_causes"][0]["category"] == "ORDER_POLLUTION"
    assert "state.CACHE.clear()" in (repo / "tests/order/test_cache_a_view.py").read_text()
    assert "History agent skipped" in " ".join(final["notes"])  # no git server: honest note
    used = [(r.role, r.tool, r.outcome) for r in records]
    assert ("forensics", "codeintel.find_shared_state", "ok") in used
    assert ("intake", "testlab.collect_tests", "ok") in used
    assert ("fix_verifier", "testlab.verify_patch", "ok") in used
    assert used[-1] == ("applier", "codeintel.apply_patch", "ok")
    assert all(o == "ok" for _, _, o in used)
