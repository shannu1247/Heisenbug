"""The boxes of the investigation flowchart (ARCHITECTURE §3, Diagram 3).

Each node:  reads the state  ->  does ONE job  ->  returns only what it changed.
Each router: looks at the state and names the next node(s).

Nodes get services (LLM, lab, toolboxes) from `runtime.context`, never from globals.
Nodes with interrupt() do nothing with side effects BEFORE the interrupt, because LangGraph
runs the node again from the top when it resumes.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from langgraph.runtime import Runtime
from langgraph.types import Send, interrupt

from ..agents import designer, fixer, forensics, history, supervisor
from ..domain import (
    CodeEvidence,
    ExperimentOutcome,
    Hypothesis,
    PerturbationSpec,
    SupervisorDecision,
)
from ..llm import LLMError
from ..stats import Rate, decide, verify_fix
from .services import Services
from .state import InvestigationRequest, InvestigationState

log = logging.getLogger(__name__)
MAX_FIX_ATTEMPTS = 3
FIX_TRIGGER_RUNS = 50
FIX_BASELINE_RUNS = 20


# ---------------------------------------------------------------- helpers

def _req(state: InvestigationState) -> InvestigationRequest:
    return InvestigationRequest.model_validate(state["request"])


def _hyps(state: InvestigationState) -> dict[str, Hypothesis]:
    return {k: Hypothesis.model_validate(v) for k, v in (state.get("hypotheses") or {}).items()}


def _outcomes(state: InvestigationState) -> list[ExperimentOutcome]:
    return [ExperimentOutcome.model_validate(o) for o in state.get("outcomes") or []]


def runs_left(state: InvestigationState) -> int:
    r = _req(state)
    total = r.budget_runs + state.get("budget_extensions", 0) * r.budget_extension_runs
    return total - state.get("runs_used", 0)


def _testable(state: InvestigationState) -> list[str]:
    return [h.id for h in _hyps(state).values() if h.status in ("open", "inconclusive")]


def _emit(runtime: Runtime[Services], kind: str, **data: Any) -> None:
    """Fine-grained live event for the UI (stream_mode="custom"). No-op if nobody listens."""
    try:
        runtime.stream_writer({"type": kind, **data})
    except Exception:  # events must never break the investigation
        log.debug("could not emit %s event", kind, exc_info=True)


def _step_hook(runtime: Runtime[Services]):
    def hook(agent: str, step) -> None:
        _emit(runtime, "agent_step", agent=agent, step=step.step, tool=step.tool,
              arguments=step.arguments, ok=step.ok, preview=step.result_preview)
    return hook


def _rate(res: dict) -> Rate:
    return Rate(res["failures"], res["failures"] + res["passes"])


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ---------------------------------------------------------------- intake

async def intake(state: InvestigationState, runtime: Runtime[Services]) -> dict:
    r = _req(state)
    tests = await runtime.context.lab.collect_tests()
    _emit(runtime, "tests_collected", count=len(tests))
    if r.target not in tests:
        return {"status": "failed", "known_tests": [],
                "notes": [f"Target {r.target} was not found among {len(tests)} collected tests."]}
    return {"known_tests": tests}


def route_intake(state: InvestigationState) -> list[str] | str:
    if state.get("status") == "failed":
        return "report"
    return ["triage", "history", "forensics"]  # these three run IN PARALLEL


# ---------------------------------------------------------------- parallel first look

async def triage(state: InvestigationState, runtime: Runtime[Services]) -> dict:
    r = _req(state)
    res = await runtime.context.lab.run_experiment(r.target, [], [], r.baseline_runs)
    rate = _rate(res)
    broken = rate.runs >= 10 and rate.rate >= 0.95
    _emit(runtime, "baseline", failures=rate.failures, runs=rate.runs, errors=res["errors"])
    notes = [f"Baseline: {rate.failures}/{rate.runs} failures normally."]
    if res["errors"]:
        notes.append(f"Baseline had {res['errors']} sandbox errors (not counted).")
    return {"baseline": {"failures": rate.failures, "runs": rate.runs, "errors": res["errors"],
                         "first_failure": res.get("first_failure"),
                         "fingerprints": res.get("fingerprints", {})},
            "is_broken": broken, "runs_used": rate.runs + res["errors"], "notes": notes}


async def history_node(state: InvestigationState, runtime: Runtime[Services]) -> dict:
    ctx, r = runtime.context, _req(state)
    tb = ctx.toolboxes.get("history")
    if tb is None:
        return {"history": None, "notes": ["History agent skipped: no git tools connected."]}
    before = ctx.llm.calls
    try:
        run = await history.investigate(ctx.llm, tb, history.HistoryInput(
            repo_path=r.repo_path, target=r.target,
            files_of_interest=[r.target.split("::")[0]]), on_step=_step_hook(runtime))
    except LLMError as e:  # history is helpful, not essential: continue without it
        return {"history": None, "llm_calls": ctx.llm.calls - before,
                "notes": [f"History agent failed: {e}"]}
    notes = [] if run.output else ["History agent did not finish within its step limit."]
    return {"history": run.output.model_dump() if run.output else None,
            "llm_calls": ctx.llm.calls - before, "notes": notes}


async def forensics_node(state: InvestigationState, runtime: Runtime[Services]) -> dict:
    ctx, r = runtime.context, _req(state)
    if r.initial_hypotheses:
        hyps = [h.model_copy(update={"id": f"H{i}", "status": "open", "experiment_ids": []})
                for i, h in enumerate(r.initial_hypotheses, 1)]
        return {"hypotheses": {h.id: h.model_dump(mode="json") for h in hyps},
                "notes": [f"Using {len(hyps)} hypotheses given with the request."]}
    tb = ctx.toolboxes.get("forensics")
    if tb is None:
        return {"notes": ["No code tools connected and no hypotheses given."]}
    before = ctx.llm.calls
    try:
        run = await forensics.investigate(ctx.llm, tb, forensics.ForensicsInput(
            target=r.target, failure_messages=r.ci_failure_messages), on_step=_step_hook(runtime))
    except LLMError as e:
        return {"llm_calls": ctx.llm.calls - before, "notes": [f"Forensics agent failed: {e}"]}
    if run.output is None:
        return {"llm_calls": ctx.llm.calls - before,
                "notes": ["Forensics agent did not finish within its step limit."]}
    return {"hypotheses": {h.id: h.model_dump(mode="json") for h in run.output.hypotheses},
            "evidence": [e.model_dump(mode="json") for e in run.output.evidence],
            "llm_calls": ctx.llm.calls - before}


async def join(state: InvestigationState) -> dict:
    return {}  # waits until triage, history and forensics have ALL finished


def route_join(state: InvestigationState) -> str:
    # A test that fails EVERY run is not given up: maybe the sandbox's environment triggers it
    # (a Saturday clock, no network). The loop then looks for a change that makes it PASS.
    # Only if nothing does is it reported as broken.
    if not state.get("hypotheses"):
        return "report"
    return "supervisor"


# ---------------------------------------------------------------- supervisor loop

def _fallback_decision(state: InvestigationState) -> SupervisorDecision:
    """Used only if the LLM is unavailable: a simple, safe rule."""
    confirmed = [h.id for h in _hyps(state).values() if h.status == "confirmed"]
    if confirmed:
        return SupervisorDecision(action="propose_fix", hypothesis_ids=confirmed[:1],
                                  rationale="LLM unavailable; a hypothesis is confirmed.")
    testable = sorted(_testable(state), key=lambda i: -_hyps(state)[i].prior)
    if testable:
        return SupervisorDecision(action="experiment", hypothesis_ids=testable[:2],
                                  rationale="LLM unavailable; testing the most likely hypotheses.")
    return SupervisorDecision(action="report", rationale="LLM unavailable; nothing left to test.")


async def supervisor_node(state: InvestigationState, runtime: Runtime[Services]) -> dict:
    ctx, r = runtime.context, _req(state)
    base = state.get("baseline") or {}
    iteration = state.get("iteration", 0) + 1
    view = supervisor.SupervisorView(
        target=r.target,
        baseline=f"{base.get('failures', 0)}/{base.get('runs', 0)} fail normally"
                 + (" (it ALWAYS fails here: experiments look for a change that makes it PASS)"
                    if state.get("is_broken") else ""),
        hypotheses=list(_hyps(state).values()), outcomes=_outcomes(state),
        runs_left=runs_left(state), iteration=iteration, max_iterations=r.max_iterations,
        fix_attempts=len(state.get("fix_failures") or []))
    before = ctx.llm.calls
    notes = []
    try:
        res = await supervisor.decide_next(ctx.llm, view)
        decision, meta = res.decision, {"used_llm": res.used_llm, "overridden": res.overridden,
                                        "override_reason": res.override_reason}
        if res.overridden:
            notes.append(f"Guardrail changed the supervisor's decision: {res.override_reason}.")
    except LLMError as e:
        decision, meta = _fallback_decision(state), {"used_llm": False, "overridden": False,
                                                     "override_reason": ""}
        notes.append(f"Supervisor LLM failed ({e}); used the fallback rule.")
    _emit(runtime, "decision", iteration=iteration, **decision.model_dump(), **meta)
    return {"decision": {**decision.model_dump(), **meta}, "iteration": iteration,
            "llm_calls": ctx.llm.calls - before, "notes": notes}


def route_supervisor(state: InvestigationState) -> str:
    d = state["decision"]
    r = _req(state)
    action = d["action"]
    if action == "experiment":
        return "designer"
    if action == "find_polluter":
        return "polluter"
    if action == "propose_fix":
        if not r.propose_fix or len(state.get("fix_failures") or []) >= MAX_FIX_ATTEMPTS:
            return "report"
        return "fixer"
    # action == report: ask the human for more budget if that is the only thing stopping us
    if (runs_left(state) < 5 and _testable(state) and state.get("budget_extensions", 0) == 0
            and r.budget_extension_runs > 0):
        return "budget_gate"
    return "report"


async def designer_node(state: InvestigationState, runtime: Runtime[Services]) -> dict:
    ctx, r = runtime.context, _req(state)
    hyps = _hyps(state)
    chosen = [hyps[i] for i in state["decision"]["hypothesis_ids"] if i in hyps]
    catalog = await ctx.lab.list_perturbations()
    target_dir = r.target.split("::")[0].rsplit("/", 1)[0]
    known = sorted(state.get("known_tests") or [],
                   key=lambda t: (not t.startswith(target_dir), t))[:60]  # same folder first
    before = ctx.llm.calls
    try:
        plan = await designer.design(ctx.llm, designer.DesignerInput(
            target=r.target, hypotheses=chosen, catalog=catalog, known_tests=known,
            runs_left=runs_left(state), past=_outcomes(state),
            evidence=[CodeEvidence.model_validate(x) for x in state.get("evidence") or []][:12],
            goal="pass" if state.get("is_broken") else "fail"))
    except LLMError as e:
        return {"pending": [], "llm_calls": ctx.llm.calls - before,
                "notes": [f"Designer failed: {e}"]}
    approval_kinds = {c["kind"] for c in catalog if c.get("needs_approval")}
    pending, budget = [], runs_left(state)
    for k, e in enumerate(plan.experiments, 1):
        runs = min(max(r.runs_per_experiment, e.runs), 50, budget)  # enough runs to decide
        if runs < 10:
            break
        budget -= runs
        needs = any(p.kind in approval_kinds and p.params.get("enabled", True)
                    for p in e.perturbations)
        pending.append({"id": f"X{state.get('iteration', 0)}{k}", "hypothesis_id": e.hypothesis_id,
                        "category": hyps[e.hypothesis_id].category if e.hypothesis_id in hyps
                        else None,
                        "preceding": e.preceding, "runs": runs, "why": e.why,
                        "perturbations": [p.model_dump() for p in e.perturbations],
                        "needs_approval": needs})
    _emit(runtime, "plan", experiments=pending)
    return {"pending": pending, "llm_calls": ctx.llm.calls - before,
            "hypotheses": {p["hypothesis_id"]: {"status": "testing"} for p in pending}}


def _dispatch(state: InvestigationState) -> list[Send] | str:
    pending = state.get("pending") or []
    if not pending:
        return "supervisor"
    base = state.get("baseline") or {"failures": 0, "runs": 0}
    target = _req(state).target
    # One Send per experiment: LangGraph runs them IN PARALLEL (dynamic fan-out).
    return [Send("runner", {"experiment": p, "target": target, "baseline": base}) for p in pending]


def route_designer(state: InvestigationState) -> list[Send] | str:
    if any(p.get("needs_approval") for p in state.get("pending") or []):
        return "network_gate"
    return _dispatch(state)


async def network_gate(state: InvestigationState) -> dict:
    pending = state.get("pending") or []
    needing = [p for p in pending if p.get("needs_approval")]
    answer = interrupt({"kind": "enable_network", "experiments": needing,
                        "message": "These experiments need internet access in the sandbox."})
    decision = answer.get("decision") if isinstance(answer, dict) else str(answer)
    record = {"kind": "enable_network", "decision": decision, "at": _now(),
              "comment": answer.get("comment", "") if isinstance(answer, dict) else ""}
    if decision == "approve":
        keep = [{**p, "needs_approval": False, "approved": p.get("needs_approval", False)}
                for p in pending]
        return {"pending": keep, "approvals": [record]}
    keep = [p for p in pending if not p.get("needs_approval")]
    dropped = {p["hypothesis_id"] for p in needing}
    return {"pending": keep, "approvals": [record],
            "hypotheses": {h: {"status": "inconclusive"} for h in dropped},
            "notes": [f"Network experiments rejected by the user: {sorted(dropped)}."]}


async def runner(arg: dict, runtime: Runtime[Services]) -> dict:
    """Runs ONE experiment. Many runners run in parallel (one per Send)."""
    p, target = arg["experiment"], arg["target"]
    _emit(runtime, "experiment_started", id=p["id"], hypothesis_id=p["hypothesis_id"],
          runs=p["runs"])
    try:
        res = await runtime.context.lab.run_experiment(target, p["preceding"], p["perturbations"],
                                                       p["runs"], approved=p.get("approved", False))
    except ValueError as e:  # the sandbox refused this experiment (bad params): not a crash
        res = {"passes": 0, "failures": 0, "errors": 0, "first_failure": None,
               "rejected": str(e)[:300]}
    rate, base = _rate(res), Rate(arg["baseline"]["failures"], arg["baseline"]["runs"])
    network_on = any(x["kind"] == "network" and x["params"].get("enabled") for x in p["perturbations"])
    always_fails = base.runs >= 10 and base.rate >= 0.95
    direction = "decrease" if network_on or always_fails else "increase"
    if res.get("rejected"):
        verdict, deterministic, reason = "inconclusive", False, f"rejected: {res['rejected']}"
    elif rate.runs == 0:
        verdict, deterministic, reason = "inconclusive", False, "every run errored"
    else:
        dec = decide(base, rate, direction=direction)
        verdict, deterministic, reason = dec.status, dec.deterministic, dec.reason
        if verdict == "refuted" and p.get("category") == "ORDER_POLLUTION" and p["preceding"]:
            # Only the tests we GUESSED were tried. The exhaustive polluter search can still
            # find the real one, so the hypothesis stays open.
            verdict = "inconclusive"
            reason += "; only the chosen preceding tests were tried (use find_polluter)"
    outcome = ExperimentOutcome(
        experiment_id=p["id"], hypothesis_id=p["hypothesis_id"],
        perturbations=[PerturbationSpec(**x) for x in p["perturbations"]], preceding=p["preceding"],
        failures=rate.failures, runs=rate.runs, errors=res["errors"], verdict=verdict,
        deterministic=deterministic, reason=reason).model_dump(mode="json")
    outcome.update(message=res.get("first_failure"), direction=direction)
    _emit(runtime, "experiment_finished", **outcome)
    return {"outcomes": [outcome], "runs_used": rate.runs + res["errors"]}


async def polluter_node(state: InvestigationState, runtime: Runtime[Services]) -> dict:
    ctx, r = runtime.context, _req(state)
    hid = state["decision"]["hypothesis_ids"][0]
    candidates = [t for t in state.get("known_tests") or [] if t != r.target]
    search = await ctx.lab.find_polluter(r.target, candidates)
    _emit(runtime, "polluter_search", **search)
    preceding = search["polluters"] or candidates
    res = await ctx.lab.run_experiment(r.target, preceding, [], r.runs_per_experiment)
    base = state.get("baseline") or {"failures": 0, "runs": 0}
    rate = _rate(res)
    dec = decide(Rate(base["failures"], base["runs"]), rate) if rate.runs else None
    outcome = ExperimentOutcome(
        experiment_id=f"P{state.get('iteration', 0)}", hypothesis_id=hid, perturbations=[],
        preceding=preceding, failures=rate.failures, runs=rate.runs, errors=res["errors"],
        verdict=dec.status if dec else "inconclusive",
        deterministic=dec.deterministic if dec else False,
        reason=(dec.reason if dec else "every run errored")
        + (f"; polluter search used {len(search['probes'])} probes" if search["polluters"]
           else "; no single polluter isolated")).model_dump(mode="json")
    outcome.update(message=res.get("first_failure"), direction="increase")
    return {"outcomes": [outcome], "polluters": search["polluters"],
            "runs_used": search["runs_used"] + rate.runs + res["errors"]}


async def verifier(state: InvestigationState) -> dict:
    """Pure function of all outcomes -> hypothesis statuses + best reproduction recipe."""
    outcomes = state.get("outcomes") or []
    updates: dict[str, dict] = {}
    for hid, h in (state.get("hypotheses") or {}).items():
        mine = [o for o in outcomes if o["hypothesis_id"] == hid]
        if not mine:
            if h.get("status") == "testing":
                updates[hid] = {"status": "open"}
            continue
        status = "confirmed" if any(o["verdict"] == "confirmed" for o in mine) else mine[-1]["verdict"]
        updates[hid] = {"status": status, "experiment_ids": [o["experiment_id"] for o in mine]}
    confirmed = [o for o in outcomes if o["verdict"] == "confirmed"]
    best = max(confirmed, key=lambda o: (o["deterministic"], o["failures"] / max(o["runs"], 1)),
               default=None)
    notes = []
    confirmed_ids = sorted({o["hypothesis_id"] for o in confirmed})
    if len(confirmed_ids) > 1:
        notes.append(f"More than one cause confirmed: {confirmed_ids}.")
    return {"hypotheses": updates, "pending": [], "notes": notes,
            "reproduction": None if best is None else {
                "hypothesis_id": best["hypothesis_id"], "experiment_id": best["experiment_id"],
                "preceding": best["preceding"], "perturbations": best["perturbations"],
                "failures": best["failures"], "runs": best["runs"],
                "deterministic": best["deterministic"], "message": best.get("message")}}


# ---------------------------------------------------------------- fix path

async def fixer_node(state: InvestigationState, runtime: Runtime[Services]) -> dict:
    ctx, r = runtime.context, _req(state)
    tb = ctx.toolboxes.get("fixer")
    if tb is None:
        return {"fix": {"status": "unavailable"},
                "notes": ["Fix step skipped: no code tools connected."]}
    hyps = _hyps(state)
    hid = state["decision"]["hypothesis_ids"][0]
    h = hyps[hid]
    repro = state.get("reproduction") or {}
    evidence = [CodeEvidence.model_validate(e) for e in state.get("evidence") or []
                if e["id"] in h.evidence_ids]
    before = ctx.llm.calls
    try:
        run = await fixer.propose(ctx.llm, tb, fixer.FixInput(
            target=r.target, hypothesis=h, evidence=evidence,
            trigger_preceding=repro.get("preceding", []),
            trigger_perturbations=[PerturbationSpec(**p) for p in repro.get("perturbations", [])],
            failure_message=repro.get("message") or "",
            previous_attempts=state.get("fix_failures") or []), on_step=_step_hook(runtime))
    except LLMError as e:
        return {"fix": None, "llm_calls": ctx.llm.calls - before,
                "fix_failures": [*(state.get("fix_failures") or []), f"fixer LLM failed: {e}"]}
    if run.output is None:
        return {"fix": None, "llm_calls": ctx.llm.calls - before,
                "fix_failures": [*(state.get("fix_failures") or []), "fixer did not finish"]}
    out = run.output.model_dump()
    upd: dict[str, Any] = {"fix": {**out, "hypothesis_id": hid}, "llm_calls": ctx.llm.calls - before}
    if out["status"] == "needs_evidence":
        upd["fix_failures"] = [*(state.get("fix_failures") or []),
                               f"needs evidence: {out['evidence_request'] or out['explanation']}"]
    return upd


def route_fixer(state: InvestigationState) -> str:
    fix = state.get("fix")
    if fix and fix.get("status") == "unavailable":
        return "report"
    if fix and fix.get("status") == "proposed":
        return "fix_verify"
    return "report" if len(state.get("fix_failures") or []) >= MAX_FIX_ATTEMPTS else "supervisor"


async def fix_verify(state: InvestigationState, runtime: Runtime[Services]) -> dict:
    r, fix = _req(state), state["fix"]
    repro = state.get("reproduction") or {}
    network_ok = any(a["kind"] == "enable_network" and a["decision"] == "approve"
                     for a in state.get("approvals") or [])  # the trigger may need the network
    res = await runtime.context.lab.verify_patch(
        r.target, fix["diff"], repro.get("preceding", []), repro.get("perturbations", []),
        FIX_TRIGGER_RUNS, FIX_BASELINE_RUNS, approved=network_ok)
    if not res.get("applied"):
        check = {"passed": False, "reason": f"patch does not apply: {res.get('error')}"}
    else:
        c = verify_fix(_rate(res["trigger"]), _rate(res["baseline"]))
        check = {"passed": c.passed, "reason": c.reason,
                 "trigger_upper_bound": c.trigger_upper_bound,
                 "trigger": {"failures": res["trigger"]["failures"], "runs": _rate(res["trigger"]).runs},
                 "baseline": {"failures": res["baseline"]["failures"],
                              "runs": _rate(res["baseline"]).runs}}
    _emit(runtime, "fix_verified", **check)
    upd: dict[str, Any] = {"fix_verification": check, "runs_used": res.get("runs_used", 0)}
    if not check["passed"]:
        upd["fix_failures"] = [*(state.get("fix_failures") or []), check["reason"]]
    return upd


def route_fix_verify(state: InvestigationState) -> str:
    if (state.get("fix_verification") or {}).get("passed"):
        return "approval"
    return "fixer" if len(state.get("fix_failures") or []) < MAX_FIX_ATTEMPTS else "report"


async def approval(state: InvestigationState) -> dict:
    fix = state["fix"]
    answer = interrupt({"kind": "apply_patch", "diff": fix["diff"],
                        "explanation": fix["explanation"],
                        "verification": state.get("fix_verification")})
    decision = answer.get("decision") if isinstance(answer, dict) else str(answer)
    return {"approvals": [{"kind": "apply_patch", "decision": decision, "at": _now(),
                           "comment": answer.get("comment", "") if isinstance(answer, dict) else ""}]}


def route_approval(state: InvestigationState) -> str:
    last = (state.get("approvals") or [{}])[-1]
    return "apply" if last.get("decision") == "approve" else "report"


async def apply(state: InvestigationState, runtime: Runtime[Services]) -> dict:
    # Only reachable after the human said "approve" (route_approval). Idempotent.
    res = await runtime.context.lab.apply_patch(state["fix"]["diff"], approved=True)
    return {"applied": res}


async def budget_gate(state: InvestigationState) -> dict:
    r = _req(state)
    answer = interrupt({"kind": "extend_budget", "runs_used": state.get("runs_used", 0),
                        "budget": r.budget_runs, "extra_runs": r.budget_extension_runs,
                        "open_hypotheses": _testable(state)})
    decision = answer.get("decision") if isinstance(answer, dict) else str(answer)
    upd: dict[str, Any] = {"approvals": [{"kind": "extend_budget", "decision": decision,
                                          "at": _now(), "comment": ""}]}
    if decision == "approve":
        upd["budget_extensions"] = state.get("budget_extensions", 0) + 1
    return upd


def route_budget(state: InvestigationState) -> str:
    return "supervisor" if (state.get("approvals") or [{}])[-1].get("decision") == "approve" \
        else "report"


# ---------------------------------------------------------------- report

async def report(state: InvestigationState) -> dict:
    hyps = _hyps(state)
    confirmed = [h for h in hyps.values() if h.status == "confirmed"]
    verification = state.get("fix_verification") or {}
    applied = state.get("applied") or {}
    if state.get("status") == "failed":
        outcome = "failed"
    elif state.get("is_broken") and not confirmed:
        outcome = "broken_not_flaky"
    elif not hyps:
        outcome = "no_hypotheses"
    elif applied.get("applied"):
        outcome = "fixed"
    elif verification.get("passed"):
        outcome = "fix_verified_not_applied"
    elif confirmed:
        outcome = "root_cause_found"
    else:
        outcome = "inconclusive"
    repro = state.get("reproduction")
    summary = {
        "failed": "The investigation could not start.",
        "broken_not_flaky": "The test fails (almost) every time and no change made it pass: "
                            "it is broken, not flaky.",
        "no_hypotheses": "No hypotheses were available to test.",
        "fixed": "Root cause confirmed, fix verified and applied.",
        "fix_verified_not_applied": "Root cause confirmed and fix verified, but not applied.",
        "root_cause_found": "Root cause confirmed by experiment.",
        "inconclusive": "No hypothesis could be confirmed with the budget available.",
    }[outcome]
    rep = {
        "outcome": outcome, "summary": summary,
        "root_causes": [h.model_dump(mode="json") for h in confirmed],
        "refuted": [h.id for h in hyps.values() if h.status == "refuted"],
        "inconclusive": [h.id for h in hyps.values() if h.status in ("inconclusive", "open")],
        "reproduction": repro, "polluters": state.get("polluters") or [],
        "fix": state.get("fix"), "fix_verification": verification or None,
        "applied": applied or None, "approvals": state.get("approvals") or [],
        "history": state.get("history"), "runs_used": state.get("runs_used", 0),
        "llm_calls": state.get("llm_calls", 0), "iterations": state.get("iteration", 0),
    }
    return {"report": rep, "status": "failed" if outcome == "failed" else "done"}
