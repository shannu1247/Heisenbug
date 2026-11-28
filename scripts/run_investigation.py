"""Phase 10: run a REAL investigation through the LangGraph workflow, in the terminal.

Real Groq LLM, real Docker sandbox, real statistics, SQLite checkpoints, live event stream,
human approval in the terminal.

The workflow is NOT told the answer: it starts from 5 generic hypotheses with equal priors.
(Phase 11 replaces them with the Forensics agent reading the code through MCP.)

Usage:
  python scripts/run_investigation.py --case order_cache
  python scripts/run_investigation.py --case tz_epoch_format --yes        # auto-approve gates
  python scripts/run_investigation.py --resume <thread_id>                # continue after a crash
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

from heisenbug.domain import Hypothesis
from heisenbug.graph import InvestigationRequest, Services, ThreadedLab, build_graph, initial_state
from heisenbug.llm import LLMCallRecord, LLMGateway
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


def show_event(ev: dict) -> None:
    t = ev.get("type")
    if t == "decision":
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
    elif t == "polluter_search":
        print(f"  POLLUTER   {ev['polluters']} after {len(ev['probes'])} probes")


async def drive(graph, first_input, cfg, svc, auto: str | None) -> dict:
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
        print(f"     -> {answer}\n")
        payload = Command(resume={"decision": "approve" if answer.startswith("a") else "reject"})


async def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", default="order_cache")
    ap.add_argument("--resume", default=None)
    ap.add_argument("--budget", type=int, default=300)
    ap.add_argument("--yes", action="store_true", help="auto-approve every gate")
    args = ap.parse_args()

    svc = Services(llm=LLMGateway.from_settings(on_call=on_llm), lab=ThreadedLab(EngineLab(ZOO)))
    (ROOT / "data").mkdir(exist_ok=True)
    async with AsyncSqliteSaver.from_conn_string(str(ROOT / "data" / "checkpoints.db")) as saver:
        graph = build_graph(saver)
        if args.resume:
            thread, first = args.resume, None
            print(f"RESUMING {thread} from its last checkpoint")
        else:
            cases = {c["id"]: c for c in yaml.safe_load((ZOO / "cases.yaml").read_text())["cases"]}
            case = cases[args.case]
            thread = f"inv_{uuid.uuid4().hex[:8]}"
            req = InvestigationRequest(
                repo_path=str(ZOO), target=case["nodeid"], budget_runs=args.budget,
                initial_hypotheses=[Hypothesis(id=f"H{i}", category=c, statement=s, prior=0.2)
                                    for i, (c, s) in enumerate(GENERIC, 1)])
            first = initial_state(thread, req)
            print(f"INVESTIGATION {thread}\nTARGET {case['nodeid']}   "
                  f"(answer key: {case['category']} — hidden from the agents)\n")
        cfg = {"configurable": {"thread_id": thread}}
        final = await drive(graph, first, cfg, svc, "approve" if args.yes else None)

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


if __name__ == "__main__":
    asyncio.run(main())
