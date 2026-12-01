"""Phase 12: evaluate the whole system on the Flaky Zoo.

Every case goes through the REAL workflow: MCP servers, Groq LLM, Docker sandbox. The answer
key is used only for scoring. Results are written after EVERY case, so the run can be stopped
and resumed (finished cases are skipped). If every model hits its DAILY limit, the run stops
cleanly; run the same command again later.

Usage:
  python scripts/run_eval.py                                  # all 42 cases, diagnosis only
  python scripts/run_eval.py --cases order_cache,TIME,controls
  python scripts/run_eval.py --fix                            # also propose + verify fixes
  python scripts/run_eval.py --no-history                     # skip the History agent (cheaper)
  python scripts/run_eval.py --offline --name ablation        # no MCP code tools, generic hypotheses
  python scripts/run_eval.py --report-only                    # rebuild the report from results

Output: eval/results/<name>/cases/<id>.json, summary.json, REPORT.md
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from contextlib import AsyncExitStack
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

from heisenbug.eval import (
    LLMTracker,
    RunOptions,
    load_cases,
    markdown,
    run_case,
    score,
    select,
    summarize,
)
from heisenbug.eval.score import CaseScore
from heisenbug.graph import Services, ThreadedLab, build_graph
from heisenbug.llm import LLMGateway
from heisenbug.mcp import MCPHub, McpLab, local_servers, serve_testlab_http
from langgraph.checkpoint.memory import InMemorySaver

from mcp_servers.testlab.lab import EngineLab

ZOO = ROOT / "flaky_zoo"


def load_scores(cases_dir: Path) -> list[CaseScore]:
    out = []
    for f in sorted(cases_dir.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))["score"]
        d.pop("good", None)
        out.append(CaseScore(**d))
    return out


def write_report(out: Path, order: list[str], title: str) -> dict:
    by_id = {s.case_id: s for s in load_scores(out / "cases")}
    scores = [by_id[i] for i in order if i in by_id]
    summary = summarize(scores)
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (out / "REPORT.md").write_text(markdown(summary, scores, title), encoding="utf-8")
    return summary


def show(ev: dict) -> None:
    t = ev.get("type")
    if t == "decision":
        print(f"      supervisor: {ev['action']} {ev['hypothesis_ids']}")
    elif t == "experiment_finished":
        print(f"      {ev['experiment_id']} {ev['hypothesis_id']}: {ev['failures']}/{ev['runs']} "
              f"-> {ev['verdict']}")
    elif t == "baseline":
        print(f"      baseline {ev['failures']}/{ev['runs']}")
    elif t == "fix_verified":
        print(f"      fix check: {'passed' if ev['passed'] else 'failed'}")


async def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", default="", help="comma list of ids, categories or 'controls'")
    ap.add_argument("--name", default="main", help="results folder under eval/results/")
    ap.add_argument("--fix", action="store_true", help="also propose and verify fixes")
    ap.add_argument("--no-history", action="store_true", help="skip the History agent")
    ap.add_argument("--offline", action="store_true",
                    help="ablation: no MCP code tools, 5 generic hypotheses")
    ap.add_argument("--budget", type=int, default=300, help="sandbox runs per case")
    ap.add_argument("--rerun", action="store_true", help="run finished cases again")
    ap.add_argument("--rerun-degraded", action="store_true",
                    help="run again the finished cases that had LLM failures (rate limits)")
    ap.add_argument("--report-only", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    all_cases = load_cases(ZOO / "cases.yaml")
    cases = select(all_cases, [c for c in args.cases.split(",") if c])
    out = ROOT / "eval" / "results" / args.name
    (out / "cases").mkdir(parents=True, exist_ok=True)
    title = f"Flaky Zoo evaluation: {args.name}"
    order = [c.id for c in all_cases]
    if args.report_only:
        print(json.dumps(write_report(out, order, title)["diagnosis_accuracy"]))
        return

    degraded = {s.case_id for s in load_scores(out / "cases") if s.llm_degraded}
    todo = [c for c in cases if args.rerun or not (out / "cases" / f"{c.id}.json").exists()
            or (args.rerun_degraded and c.id in degraded)]
    print(f"{len(cases)} cases selected, {len(cases) - len(todo)} already done, "
          f"{len(todo)} to run -> {out}")
    if not todo:
        write_report(out, order, title)
        return

    tracker = LLMTracker()
    llm = LLMGateway.from_settings(on_call=tracker)
    opts = RunOptions(budget_runs=args.budget, propose_fix=args.fix,
                      generic_hypotheses=args.offline)
    async with AsyncExitStack() as stack:
        if args.offline:
            svc = Services(llm=llm, lab=ThreadedLab(EngineLab(ZOO)))
        else:
            print("Starting MCP servers ...")
            url = stack.enter_context(serve_testlab_http(ZOO))
            hub = await stack.enter_async_context(MCPHub(local_servers(ZOO, testlab_url=url)))
            down = [n for n, st in hub.status().items() if not st["connected"]]
            if down:
                raise SystemExit(f"MCP servers not connected: {down}")
            roles = ("forensics", "fixer") if args.no_history else ("forensics", "history", "fixer")
            svc = Services(llm=llm, lab=McpLab(hub),
                           toolboxes={r: tb for r in roles if (tb := hub.toolbox(r))})
        graph = build_graph(InMemorySaver())

        for n, case in enumerate(todo, 1):
            print(f"\n[{n}/{len(todo)}] {case.id}  ({case.category})  {case.nodeid}")
            tracker.reset()
            final, events, secs, error = await run_case(
                graph, svc, case, str(ZOO), opts, on_event=None if args.quiet else show)
            s = score(case, final, duration_s=secs, llm_failures=tracker.failures, error=error)
            print(f"   => {'GOOD' if s.good else 'BAD '} {s.verdict}  outcome={s.outcome} "
                  f"confirmed={s.confirmed} proposed={s.proposed}  llm={s.llm_calls} "
                  f"runs={s.sandbox_runs}  {secs:.0f}s{'  LLM FAILURES' if s.llm_degraded else ''}")
            record = {"score": s.to_dict(), "options": vars(args),
                      "report": (final or {}).get("report"), "events": events[-200:]}
            if tracker.quota_exhausted(llm.models):
                print("\nDAILY LLM LIMIT reached on every model. This case is NOT saved; "
                      "run the same command later to continue.")
                break
            (out / "cases" / f"{case.id}.json").write_text(
                json.dumps(record, indent=1, default=str), encoding="utf-8")
            write_report(out, order, title)

    summary = write_report(out, order, title)
    acc = summary["diagnosis_accuracy"]
    print(f"\nDIAGNOSIS ACCURACY {acc['k']}/{acc['n']}   wrong={summary['wrong_diagnoses']}   "
          f"controls ok={summary['control_true_negative']['k']}/"
          f"{summary['control_true_negative']['n']}   report: {out / 'REPORT.md'}")


if __name__ == "__main__":
    asyncio.run(main())
