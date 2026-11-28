"""Run a REAL investigation through the LangGraph workflow, in the terminal.

Phase 11 (default): everything goes through MCP.
  codeintel / cihistory / git  -> stdio subprocesses      (Forensics, History, Fixer agents)
  testlab                      -> Streamable HTTP server   (the Docker sandbox)
  MCPHub                       -> allowlist, schema check, approval rule, tracing, reconnect
The Forensics agent reads the code and writes the hypotheses; nobody tells it the answer.

--offline: the Phase 10 path (EngineLab in-process, 5 generic hypotheses, no code tools).

Usage:
  python scripts/run_investigation.py --case order_cache
  python scripts/run_investigation.py --case tz_epoch_format --yes        # auto-approve gates
                                                                          # (but NOT apply_patch)
  python scripts/run_investigation.py --case order_cache --yes --apply   # also write the fix
  python scripts/run_investigation.py --resume <thread_id>                # continue after a crash
  python scripts/run_investigation.py --case order_cache --offline
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from contextlib import AsyncExitStack
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

from heisenbug.domain import Hypothesis
from heisenbug.graph import (
    InvestigationRequest,
    LabError,
    Services,
    ThreadedLab,
    build_graph,
    initial_state,
)
from heisenbug.llm import LLMCallRecord, LLMGateway
from heisenbug.mcp import MCPCallRecord, MCPHub, McpLab, local_servers, serve_testlab_http
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from mcp_servers.testlab.lab import EngineLab

ZOO = ROOT / "flaky_zoo"
GENERIC = [
    ("ORDER_POLLUTION", "Another test leaves shared state behind that this test depends on."),
    ("TIME", "The test depends on the current date or time."),
    ("TIMEZONE_LOCALE", "The test depends on the machine's timezone or locale."),
    ("RANDOMNESS", "The test uses unseeded random values."),
    ("HASH_ORDER", "The test depends on the iteration order of a set or dict."),
]


def on_llm(r: LLMCallRecord) -> None:
    print(f"    · llm {r.agent:<10} {r.model:<22} {r.latency_ms:>5} ms "
          f"in={r.prompt_tokens} out={r.completion_tokens}{'' if r.ok else '  FAILED ' + str(r.error)}")


def on_mcp(r: MCPCallRecord) -> None:
    if r.server == "testlab":
        return  # sandbox calls are already shown as SANDBOX / TRIAGE lines
    flag = "" if r.outcome == "ok" else f"  <- {r.outcome.upper()}: {(r.error or '')[:90]}"
    print(f"    · mcp {r.role:<10} {r.tool:<32} {r.duration_ms:>5} ms {r.result_bytes:>6} B{flag}")


def on_progress(tool: str, done: float, total: float | None, message: str | None) -> None:
    if total and (done == total or int(done) % 10 == 0):
        print(f"      … {tool.split('.')[-1]} {int(done)}/{int(total)}", flush=True)


def show_event(ev: dict) -> None:
    t = ev.get("type")
    if t == "agent_step":
        status = "ok" if ev["ok"] else "ERROR"
        print(f"  {ev['agent'].upper():<10} step {ev['step']}: {ev['tool']} "
              f"{json.dumps(ev['arguments'])[:90]} -> {status}")
    elif t == "decision":
        print(f"  SUPERVISOR [{ev['iteration']}] {ev['action']} {ev['hypothesis_ids']} — {ev['rationale']}"
              + (f"  (guardrail: {ev['override_reason']})" if ev.get("overridden") else ""))
    elif t == "plan":
        for e in ev["experiments"]:
            changes = [f"{p['kind']}{p['params']}" for p in e["perturbations"]]
            if e["preceding"]:
                changes.append(f"preceding={len(e['preceding'])} test(s)")
            print(f"  DESIGNER   {e['id']} for {e['hypothesis_id']}: {', '.join(changes)} x{e['runs']}")
    elif t == "experiment_finished":
        print(f"  SANDBOX    {ev['experiment_id']} ({ev['hypothesis_id']}): "
              f"{ev['failures']}/{ev['runs']} fail -> {ev['verdict'].upper()}  [{ev['reason']}]")
    elif t == "baseline":
        print(f"  TRIAGE     baseline {ev['failures']}/{ev['runs']} fail")
    elif t == "tests_collected":
        print(f"  INTAKE     {ev['count']} tests collected in the sandbox")
    elif t == "fix_verified":
        verdict = "PASSED" if ev["passed"] else "FAILED"
        print(f"  FIX CHECK  {verdict}: {ev['reason']}")
    elif t == "polluter_search":
        print(f"  POLLUTER   {ev['polluters']} after {len(ev['probes'])} probes")


async def drive(graph, first_input, cfg, svc, auto: str | None, allow_apply: bool) -> dict:
    payload = first_input
    while True:
        async for mode, chunk in graph.astream(payload, cfg, context=svc,
                                               stream_mode=["updates", "custom"]):
            if mode == "custom":
                show_event(chunk)
        state = await graph.aget_state(cfg)
        if not state.interrupts:
            return state.values
        ask = state.interrupts[0].value
        print(f"\n  ⏸  HUMAN APPROVAL NEEDED: {ask['kind']}")
        print("     " + json.dumps({k: v for k, v in ask.items() if k != "kind"})[:600])
        answer = auto or input("     approve or reject? ").strip().lower()
        if auto and ask["kind"] == "apply_patch" and not allow_apply:
            answer = "reject"  # --yes never edits the repository (the zoo is the benchmark)
            print("     (auto mode without --apply: the verified fix is NOT written)")
        print(f"     -> {answer}\n")
        payload = Command(resume={"decision": "approve" if answer.startswith("a") else "reject"})


async def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", default="order_cache")
    ap.add_argument("--resume", default=None)
    ap.add_argument("--budget", type=int, default=300)
    ap.add_argument("--yes", action="store_true",
                    help="auto-approve the network and budget gates")
    ap.add_argument("--apply", action="store_true",
                    help="with --yes: also approve writing the verified fix into the repository")
    ap.add_argument("--offline", action="store_true",
                    help="no MCP: in-process sandbox and generic hypotheses (Phase 10 path)")
    args = ap.parse_args()

    llm = LLMGateway.from_settings(on_call=on_llm)
    (ROOT / "data").mkdir(exist_ok=True)
    async with AsyncExitStack() as stack:
        if args.offline:
            svc = Services(llm=llm, lab=ThreadedLab(EngineLab(ZOO)))
        else:
            print("Starting MCP servers ...")
            url = stack.enter_context(serve_testlab_http(ZOO))
            hub = await stack.enter_async_context(
                MCPHub(local_servers(ZOO, testlab_url=url), on_call=on_mcp))
            for name, st in hub.status().items():
                print(f"  {name:<10} {'connected' if st['connected'] else 'UNAVAILABLE'}"
                      f"  {st['tools']} tools{'  ' + st['error'] if st['error'] else ''}")
            svc = Services(llm=llm, lab=McpLab(hub, on_progress=on_progress),
                           toolboxes={r: tb for r in ("forensics", "history", "fixer")
                                      if (tb := hub.toolbox(r)) is not None})
            print()
        await run(args, svc)


async def run(args, svc: Services) -> None:
    async with AsyncSqliteSaver.from_conn_string(str(ROOT / "data" / "checkpoints.db")) as saver:
        graph = build_graph(saver)
        if args.resume:
            thread, first = args.resume, None
            print(f"RESUMING {thread} from its last checkpoint")
        else:
            cases = {c["id"]: c for c in yaml.safe_load((ZOO / "cases.yaml").read_text())["cases"]}
            case = cases[args.case]
            thread = f"inv_{uuid.uuid4().hex[:8]}"
            generic = [Hypothesis(id=f"H{i}", category=c, statement=s, prior=0.2)
                       for i, (c, s) in enumerate(GENERIC, 1)]
            req = InvestigationRequest(
                repo_path=str(ZOO), target=case["nodeid"], budget_runs=args.budget,
                initial_hypotheses=generic if args.offline else [])
            first = initial_state(thread, req)
            print(f"INVESTIGATION {thread}\nTARGET {case['nodeid']}   "
                  f"(answer key: {case['category']} — hidden from the agents)\n")
        cfg = {"configurable": {"thread_id": thread}}
        try:
            final = await drive(graph, first, cfg, svc, "approve" if args.yes else None,
                                args.apply)
        except LabError as e:
            print(f"\nSANDBOX UNAVAILABLE after retries: {e}\n"
                  "Is Docker running? The investigation was checkpointed; fix the sandbox and "
                  f"continue with:  python scripts/run_investigation.py --resume {thread}")
            return

    rep = final["report"]
    print(f"\nRESULT  {rep['outcome']}: {rep['summary']}")
    for h in rep["root_causes"]:
        print(f"  root cause {h['id']} {h['category']}: {h['statement']}")
    if rep["reproduction"]:
        r = rep["reproduction"]
        print(f"  reproduce: preceding={r['preceding'][:3]} perturbations={r['perturbations']} "
              f"-> {r['failures']}/{r['runs']} fail{' (deterministic)' if r['deterministic'] else ''}")
    print(f"  refuted: {rep['refuted']}   still open: {rep['inconclusive']}")
    print(f"  sandbox runs: {rep['runs_used']}   LLM calls: {rep['llm_calls']}   "
          f"iterations: {rep['iterations']}")
    for note in final.get("notes", []):
        print(f"  note: {note}")
    for i, why in enumerate(final.get("fix_failures") or [], 1):
        print(f"  fix attempt {i} failed: {why[:300]}")


if __name__ == "__main__":
    asyncio.run(main())
