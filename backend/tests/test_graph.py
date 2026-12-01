"""Workflow tests: the real LangGraph graph, a fake Lab, a scripted LLM.

They prove the orchestration: parallel steps, Send fan-out, routing, interrupts (human
approval), resume, retries, and recovery from a crash using a SQLite checkpoint.
"""

import json

import pytest
from heisenbug.domain import Hypothesis
from heisenbug.graph import InvestigationRequest, LabError, Services, build_graph, initial_state
from heisenbug.llm import LLMGateway
from helpers import FakeTools, Scripted, calls
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from mcp_servers.testlab.perturbations import describe_kinds

TARGET = "tests/a.py::target"
POLLUTER = "tests/b.py::polluter"
KNOWN = [TARGET, POLLUTER, "tests/c.py::other"]
DIFF = "--- a/tests/a.py\n+++ b/tests/a.py\n@@ -1 +1,2 @@\n+import x\n def target(): pass\n"


class FakeLab:
    def __init__(self, *, broken=False, known=KNOWN, crash_once_on=None, lab_error_once=False,
                 fix_passes=True):
        self.broken, self.known, self.fix_passes = broken, known, fix_passes
        self.crash_once_on, self.lab_error_once = crash_once_on, lab_error_once
        self.experiments, self.applied = [], []

    async def list_perturbations(self):
        return describe_kinds()

    async def collect_tests(self):
        return list(self.known)

    async def run_experiment(self, target, preceding, perturbations, runs, *, approved=False):
        self.approvals = [*getattr(self, 'approvals', []), approved]
        self.experiments.append({"preceding": preceding, "perturbations": perturbations})
        if self.lab_error_once:
            self.lab_error_once = False
            raise LabError("docker hiccup")
        kinds = [p["kind"] for p in perturbations]
        if self.crash_once_on and self.crash_once_on in kinds:
            self.crash_once_on = None
            raise KeyError("simulated crash")
        fails = self.broken or POLLUTER in preceding
        if "network" in kinds or any(p["kind"] == "env" for p in perturbations) and not preceding and not self.broken:
            fails = False
        return {"passes": 0 if fails else runs, "failures": runs if fails else 0, "errors": 0,
                "first_failure": "AssertionError: assert 'user' not in CACHE" if fails else None,
                "fingerprints": {}}

    async def find_polluter(self, target, candidates):
        return {"polluters": [POLLUTER], "all_candidates_fail": True, "probes": [{}] * 3,
                "runs_used": 9}

    async def verify_patch(self, target, diff, preceding, perturbations, runs, baseline_runs, *,
                           approved=False):
        f = 0 if self.fix_passes else 5
        return {"applied": True, "runs_used": runs + baseline_runs,
                "trigger": {"passes": runs - f, "failures": f, "errors": 0},
                "baseline": {"passes": baseline_runs, "failures": 0, "errors": 0}}

    async def apply_patch(self, diff, *, approved=False):
        assert approved, "the graph must only apply a patch after approval"
        self.applied.append(diff)
        return {"applied": True, "already_applied": False, "changed_files": ["tests/a.py"]}


def J(obj):
    return json.dumps(obj)


def request(**kw):
    hyps = kw.pop("hyps", [
        Hypothesis(id="H1", category="ORDER_POLLUTION", statement="b pollutes CACHE", prior=0.7),
        Hypothesis(id="H2", category="TIME", statement="depends on the clock", prior=0.2)])
    return InvestigationRequest(repo_path="/repo", target=TARGET, initial_hypotheses=hyps, **kw)


SUP_EXPERIMENT = J({"action": "experiment", "hypothesis_ids": ["H1", "H2"], "rationale": "test"})
DESIGN_TWO = J({"experiments": [
    {"hypothesis_id": "H1", "preceding": [POLLUTER], "runs": 20, "why": "polluter first"},
    {"hypothesis_id": "H2", "runs": 20, "why": "month end",
     "perturbations": [{"kind": "freeze_clock", "params": {"at": "2026-01-31T23:59:00"}}]}]})
SUP_FIX = J({"action": "propose_fix", "hypothesis_ids": ["H1"], "rationale": "confirmed"})
FIXER = [calls(("codeintel.read_source", {"path": "tests/a.py"})),
         calls(("submit_result", {"status": "proposed", "diff": DIFF, "explanation": "reset"}))]


async def start(graph, req, services, thread="t1"):
    cfg = {"configurable": {"thread_id": thread}}
    out = await graph.ainvoke(initial_state(thread, req), cfg, context=services)
    return cfg, out


def services(lab, answers, tools=True):
    return Services(llm=LLMGateway(Scripted(answers), ["m"]), lab=lab,
                    toolboxes={"fixer": FakeTools()} if tools else {})


# ------------------------------------------------------------------ happy path

async def test_full_investigation_pauses_for_approval_then_applies_fix():
    lab = FakeLab()
    graph = build_graph(InMemorySaver())
    svc = services(lab, [SUP_EXPERIMENT, DESIGN_TWO, SUP_FIX, *FIXER])
    cfg, out = await start(graph, request(), svc)

    # paused at the human approval step
    pause = out["__interrupt__"][0].value
    assert pause["kind"] == "apply_patch" and pause["verification"]["passed"]
    assert out["hypotheses"]["H1"]["status"] == "confirmed"
    assert out["hypotheses"]["H2"]["status"] in ("refuted", "inconclusive")
    assert out["reproduction"]["preceding"] == [POLLUTER]
    assert len(lab.experiments) == 3  # baseline + 2 experiments run in parallel (Send)
    assert lab.applied == []  # nothing changes before approval

    final = await graph.ainvoke(Command(resume={"decision": "approve"}), cfg, context=svc)
    assert lab.applied == [DIFF]
    assert final["report"]["outcome"] == "fixed"
    assert final["report"]["llm_calls"] == 5
    assert final["runs_used"] == 30 + 30 + 30 + 50 + 20  # baseline, 2 experiments, fix check


async def test_rejected_fix_is_not_applied():
    lab = FakeLab()
    graph = build_graph(InMemorySaver())
    svc = services(lab, [SUP_EXPERIMENT, DESIGN_TWO, SUP_FIX, *FIXER])
    cfg, _ = await start(graph, request(), svc)
    final = await graph.ainvoke(Command(resume={"decision": "reject", "comment": "later"}), cfg,
                                context=svc)
    assert lab.applied == []
    assert final["report"]["outcome"] == "fix_verified_not_applied"
    assert final["approvals"][-1]["decision"] == "reject"


# ------------------------------------------------------------------ early exits

SUP_REPORT = J({"action": "report", "hypothesis_ids": [], "rationale": "nothing left"})


async def test_always_failing_test_where_nothing_helps_is_broken():
    """Fails every run; the experiment looks for a change that makes it PASS; none does."""
    graph = build_graph(InMemorySaver())
    design = J({"experiments": [{"hypothesis_id": "H2", "runs": 30, "why": "weekday clock",
                                 "perturbations": [{"kind": "freeze_clock",
                                                    "params": {"at": "2026-03-10T12:00:00"}}]}]})
    sup = J({"action": "experiment", "hypothesis_ids": ["H2"], "rationale": "try"})
    _, out = await start(graph, request(), services(FakeLab(broken=True), [sup, design,
                                                                           SUP_REPORT]))
    assert out["report"]["outcome"] == "broken_not_flaky"
    assert out["outcomes"][0]["direction"] == "decrease"


async def test_always_failing_test_that_passes_with_network_has_a_root_cause():
    """The sandbox has no network, so a network test fails EVERY run: that is not 'broken'."""
    graph = build_graph(InMemorySaver())
    hyps = [Hypothesis(id="H1", category="EXTERNAL_DEPENDENCY", statement="needs network",
                       prior=0.8)]
    design = J({"experiments": [{"hypothesis_id": "H1", "runs": 30, "why": "network on",
                                 "perturbations": [{"kind": "network",
                                                    "params": {"enabled": True}}]}]})
    sup = J({"action": "experiment", "hypothesis_ids": ["H1"], "rationale": "try"})
    svc = services(FakeLab(broken=True), [sup, design, SUP_REPORT])
    cfg, out = await start(graph, request(hyps=hyps), svc)
    assert out["__interrupt__"][0].value["kind"] == "enable_network"
    final = await graph.ainvoke(Command(resume={"decision": "approve"}), cfg, context=svc)
    assert final["report"]["outcome"] == "root_cause_found"
    assert final["reproduction"]["perturbations"][0]["kind"] == "network"


async def test_a_wrong_polluter_guess_does_not_refute_order_pollution():
    graph = build_graph(InMemorySaver())
    design = J({"experiments": [{"hypothesis_id": "H1", "preceding": ["tests/c.py::other"],
                                 "runs": 30, "why": "guess"}]})
    sup = J({"action": "experiment", "hypothesis_ids": ["H1"], "rationale": "try"})
    _, out = await start(graph, request(), services(FakeLab(), [sup, design, SUP_REPORT]))
    assert out["outcomes"][0]["verdict"] == "inconclusive"
    assert "find_polluter" in out["outcomes"][0]["reason"]
    assert out["hypotheses"]["H1"]["status"] == "inconclusive"


async def test_unknown_target_fails_cleanly():
    graph = build_graph(InMemorySaver())
    _, out = await start(graph, request(), services(FakeLab(known=["tests/x.py::other"]), []))
    assert out["report"]["outcome"] == "failed" and out["status"] == "failed"


async def test_without_code_tools_the_fix_step_is_skipped_honestly():
    graph = build_graph(InMemorySaver())
    _, out = await start(graph, request(), services(FakeLab(), [SUP_EXPERIMENT, DESIGN_TWO, SUP_FIX],
                                                    tools=False))
    assert out["report"]["outcome"] == "root_cause_found"
    assert any("no code tools" in n for n in out["notes"])


# ------------------------------------------------------------------ fix verification loop

async def test_failed_fix_goes_back_to_fixer_with_the_reason():
    lab = FakeLab(fix_passes=False)
    graph = build_graph(InMemorySaver())
    answers = [SUP_EXPERIMENT, DESIGN_TWO, SUP_FIX, *FIXER, *FIXER, *FIXER]
    _, out = await start(graph, request(), services(lab, answers))
    assert len(out["fix_failures"]) == 3 and "still fails" in out["fix_failures"][0]
    assert out["report"]["outcome"] == "root_cause_found"  # never applied an unverified fix
    assert lab.applied == []


# ------------------------------------------------------------------ approval gates

async def test_network_experiment_needs_approval_and_can_be_rejected():
    lab = FakeLab()
    graph = build_graph(InMemorySaver())
    hyps = [Hypothesis(id="H1", category="EXTERNAL_DEPENDENCY", statement="calls the internet",
                       prior=0.8)]
    design = J({"experiments": [{"hypothesis_id": "H1", "runs": 20, "why": "allow network",
                                 "perturbations": [{"kind": "network", "params": {"enabled": True}}]}]})
    sup_exp = J({"action": "experiment", "hypothesis_ids": ["H1"], "rationale": "r"})
    sup_report = J({"action": "report", "rationale": "cannot test"})
    svc = services(lab, [sup_exp, design, sup_report])
    cfg, out = await start(graph, request(hyps=hyps), svc)
    assert out["__interrupt__"][0].value["kind"] == "enable_network"
    ran_before = len(lab.experiments)
    final = await graph.ainvoke(Command(resume={"decision": "reject"}), cfg, context=svc)
    assert len(lab.experiments) == ran_before  # the network experiment never ran
    assert final["hypotheses"]["H1"]["status"] == "inconclusive"
    assert final["report"]["outcome"] == "inconclusive"


async def test_budget_gate_asks_before_spending_more():
    graph = build_graph(InMemorySaver())
    svc = services(FakeLab(), [SUP_EXPERIMENT, DESIGN_TWO])
    # 90 = 30 baseline + 2 x 30 experiments: the plan just fits, then the budget is empty,
    # while H3 is still untested -> ask the human for more budget.
    hyps = [Hypothesis(id="H1", category="ORDER_POLLUTION", statement="b pollutes", prior=0.7),
            Hypothesis(id="H2", category="TIME", statement="clock", prior=0.2),
            Hypothesis(id="H3", category="RANDOMNESS", statement="random", prior=0.1)]
    cfg, out = await start(graph, request(budget_runs=90, hyps=hyps), svc)
    pause = out["__interrupt__"][0].value
    assert pause["kind"] == "extend_budget" and pause["runs_used"] == 90
    assert pause["open_hypotheses"] == ["H3"]
    assert out["hypotheses"]["H2"]["status"] == "refuted"  # 0/30 vs 0/30 is enough to refute
    final = await graph.ainvoke(Command(resume={"decision": "reject"}), cfg, context=svc)
    assert final["report"]["outcome"] == "root_cause_found"


# ------------------------------------------------------------------ reliability

async def test_lab_hiccup_is_retried_automatically():
    graph = build_graph(InMemorySaver())
    lab = FakeLab(lab_error_once=True, broken=True)
    _, out = await start(graph, request(max_iterations=1), services(lab, [SUP_REPORT]))
    assert out["report"]["outcome"] == "broken_not_flaky"
    assert len(lab.experiments) == 2  # first try failed (LabError), retry succeeded


async def test_crash_recovery_from_sqlite_checkpoint(tmp_path):
    """The process 'dies' in a parallel experiment. A NEW graph object resumes from the file."""
    db = str(tmp_path / "checkpoints.db")
    lab = FakeLab(crash_once_on="freeze_clock")
    svc = services(lab, [SUP_EXPERIMENT, DESIGN_TWO, SUP_FIX, *FIXER])
    cfg = {"configurable": {"thread_id": "crashy"}}

    async with AsyncSqliteSaver.from_conn_string(db) as saver:
        with pytest.raises(KeyError, match="simulated crash"):
            await build_graph(saver).ainvoke(initial_state("crashy", request()), cfg, context=svc)
    baseline_runs = sum(1 for e in lab.experiments if not e["preceding"] and not e["perturbations"])

    async with AsyncSqliteSaver.from_conn_string(db) as saver:  # "after restart"
        out = await build_graph(saver).ainvoke(None, cfg, context=svc)

    assert out["__interrupt__"][0].value["kind"] == "apply_patch"
    # finished work was NOT redone: baseline ran once; the polluter experiment ran once
    assert sum(1 for e in lab.experiments if not e["preceding"] and not e["perturbations"]) \
        == baseline_runs == 1
    assert sum(1 for e in lab.experiments if e["preceding"] == [POLLUTER]) == 1
