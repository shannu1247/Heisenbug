"""Phase 9 live demo: real Groq LLM + real sandbox + real statistics.

Supervisor (LLM) -> Designer (LLM) -> testlab engine (Docker) -> stats.decide -> Supervisor ...

The starting hypotheses are written by hand here, because the Forensics agent needs the
codeintel MCP tools that arrive in Phase 11. Everything after that is real.

Usage: python scripts/demo_agents.py [order|tz]
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

from heisenbug.agents import designer, supervisor
from heisenbug.domain import ExperimentOutcome, Hypothesis
from heisenbug.llm import LLMCallRecord, LLMGateway
from heisenbug.stats import Rate, decide

from mcp_servers.testlab.engine import ExperimentSpec, run_experiment
from mcp_servers.testlab.perturbations import Perturbation, describe_kinds

ZOO = ROOT / "flaky_zoo"
RUNS_PER_EXPERIMENT = 10  # keep the demo quick
SCENARIOS = {
    "order": {
        "target": "tests/order/test_cache_a_view.py::test_user_absent",
        "hypotheses": [
            Hypothesis(id="H1", category="ORDER_POLLUTION", prior=0.6,
                       statement="Another test leaves a user in the global CACHE."),
            Hypothesis(id="H2", category="TIME", prior=0.2,
                       statement="The cache content depends on the current time."),
        ],
        "known_tests": ["tests/order/test_cache_a_view.py::test_user_absent",
                        "tests/order/test_cache_b_login.py::test_login_sets_user",
                        "tests/order/test_config.py::test_default_not_debug",
                        "tests/order/test_config.py::test_enable_debug",
                        "tests/controls/test_stable.py::test_cache_with_cleanup"],
    },
    "tz": {
        "target": "tests/tz/test_timezone.py::test_format_epoch_zero",
        "hypotheses": [
            Hypothesis(id="H1", category="TIME", prior=0.4,
                       statement="The formatted time depends on the current clock."),
            Hypothesis(id="H2", category="TIMEZONE_LOCALE", prior=0.4,
                       statement="format_epoch uses local time, so the machine timezone matters."),
            Hypothesis(id="H3", category="RANDOMNESS", prior=0.1,
                       statement="Something random changes the output."),
        ],
        "known_tests": ["tests/tz/test_timezone.py::test_format_epoch_zero"],
    },
}


def show_call(r: LLMCallRecord) -> None:
    status = "ok" if r.ok else f"FAILED ({r.error})"
    print(f"      [llm] {r.agent:<10} {r.model:<22} {r.latency_ms:>5} ms  "
          f"in={r.prompt_tokens:<5} out={r.completion_tokens:<4} {status}"
          f"{'  (fallback model)' if r.fallback else ''}")


def run(target: str, preceding: list[str], perturbations: list[Perturbation], runs: int) -> Rate:
    r = run_experiment(ZOO, ExperimentSpec(target=target, preceding=preceding,
                                           perturbations=perturbations, runs=runs))
    return Rate(r.failures, r.passes + r.failures)


async def main(name: str) -> None:
    sc = SCENARIOS[name]
    target, hyps = sc["target"], {h.id: h for h in sc["hypotheses"]}
    llm = LLMGateway.from_settings(on_call=show_call)
    catalog = describe_kinds()  # Phase 11: discovered at runtime via MCP testlab.list_perturbations
    budget, outcomes = 120, []

    print(f"TARGET  {target}")
    base = run(target, [], [], RUNS_PER_EXPERIMENT)
    budget -= base.runs
    print(f"BASELINE  fails {base.failures}/{base.runs} normally\n")

    for iteration in range(1, 5):
        view = supervisor.SupervisorView(
            target=target, baseline=f"{base.failures}/{base.runs} fail normally",
            hypotheses=list(hyps.values()), outcomes=outcomes, runs_left=budget,
            iteration=iteration, max_iterations=4)
        res = await supervisor.decide_next(llm, view)
        d = res.decision
        print(f"[{iteration}] SUPERVISOR -> {d.action} {d.hypothesis_ids}  "
              f"({'LLM' if res.used_llm else 'rule'}): {d.rationale}")
        if res.overridden:
            print(f"      guardrail changed the decision: {res.override_reason}")
        if d.action in ("report", "propose_fix"):
            break

        plan = await designer.design(llm, designer.DesignerInput(
            target=target, hypotheses=[hyps[i] for i in d.hypothesis_ids], catalog=catalog,
            known_tests=sc["known_tests"], runs_left=budget, past=outcomes))
        for k, e in enumerate(plan.experiments, 1):
            runs = min(e.runs, RUNS_PER_EXPERIMENT)
            pert = [Perturbation(kind=p.kind, params=p.params) for p in e.perturbations]
            print(f"      DESIGNER  {e.hypothesis_id}: {[p.model_dump() for p in e.perturbations]}"
                  f"{' preceding=' + str(e.preceding) if e.preceding else ''}  ({e.why})")
            rate = run(target, e.preceding, pert, runs)
            budget -= rate.runs
            dec = decide(base, rate)
            print(f"      SANDBOX   fails {rate.failures}/{rate.runs}  ->  STATS: {dec.status} "
                  f"(p={dec.p_value:.1e})")
            outcomes.append(ExperimentOutcome(
                experiment_id=f"X{iteration}{k}", hypothesis_id=e.hypothesis_id,
                perturbations=e.perturbations, preceding=e.preceding, failures=rate.failures,
                runs=rate.runs, errors=0, verdict=dec.status, deterministic=dec.deterministic,
                reason=dec.reason))
            h = hyps[e.hypothesis_id]
            hyps[h.id] = h.model_copy(update={"status": dec.status})
        print()

    print("FINAL BOARD")
    for h in hyps.values():
        print(f"  {h.id} {h.category:<16} {h.status:<12} {h.statement}")
    print(f"LLM calls: {llm.calls}   sandbox runs used: {120 - budget}")


if __name__ == "__main__":
    # Windows consoles default to cp1252; LLM text can contain characters it cannot print.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "order"))
