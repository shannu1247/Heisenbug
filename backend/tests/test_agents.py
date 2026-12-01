"""Agent logic tests with a SCRIPTED provider (pre-written LLM answers). No network, no cost.

These test OUR code: retries, validation, guardrails, step limits. Real-LLM behaviour is
checked separately by scripts/demo_agents.py.
"""

import json

import pytest
from heisenbug.agents import designer, fixer, forensics, supervisor
from heisenbug.agents.base import run_tool_agent
from heisenbug.domain import (
    CodeEvidence,
    ExperimentOutcome,
    FixProposal,
    ForensicsReport,
    Hypothesis,
    PerturbationSpec,
    PlannedExperiment,
)
from heisenbug.llm import LLMError, LLMGateway, RateLimited
from helpers import FakeTools, Scripted, calls

from mcp_servers.testlab.perturbations import describe_kinds


def H(id_, cat="TIME", status="open", prior=0.5):
    return Hypothesis(id=id_, category=cat, statement=f"{cat} problem", prior=prior, status=status)


# ---------------- gateway ----------------

async def test_structured_retries_with_error_feedback():
    p = Scripted(["not json", '{"action": "report", "rationale": "done"}'])
    gw = LLMGateway(p, ["m1"])
    out = await gw.structured(agent="t", system="s", user="u", schema=supervisor.SupervisorDecision)
    assert out.action == "report"
    assert "invalid" in p.sent[1]["messages"][-1]["content"]


async def test_structured_check_hook_rejects_then_accepts():
    p = Scripted(['{"action": "experiment", "rationale": "a"}',
                  '{"action": "report", "rationale": "b"}'])
    gw = LLMGateway(p, ["m1"])
    out = await gw.structured(agent="t", system="s", user="u", schema=supervisor.SupervisorDecision,
                              check=lambda d: ["no experiments allowed"] if d.action == "experiment" else [])
    assert out.action == "report"
    assert "no experiments allowed" in p.sent[1]["messages"][-1]["content"]


async def test_fallback_model_on_rate_limit():
    records = []
    p = Scripted([RateLimited("429"), '{"action": "report", "rationale": "ok"}'])
    gw = LLMGateway(p, ["main", "backup"], on_call=records.append)
    await gw.structured(agent="t", system="s", user="u", schema=supervisor.SupervisorDecision)
    assert [s["model"] for s in p.sent] == ["main", "backup"]
    assert [(r.ok, r.fallback) for r in records] == [(False, False), (True, True)]


async def test_all_models_rate_limited_raises():
    gw = LLMGateway(Scripted([RateLimited("a"), RateLimited("b")]), ["main", "backup"])
    with pytest.raises(LLMError, match="rate limited"):
        await gw.chat(agent="t", messages=[])


# ---------------- tool loop ----------------

async def test_tool_loop_validates_args_and_result():
    tools = FakeTools()
    p = Scripted([
        calls(("codeintel.read_source", {"file": "x.py"})),            # wrong argument name
        calls(("codeintel.read_source", {"path": "x.py"})),            # valid -> runs
        calls(("submit_result", {"summary": 5})),                      # invalid result
        calls(("submit_result", {"summary": "fine", "suspect_commits": []})),
    ])
    from heisenbug.domain import HistoryReport
    run = await run_tool_agent(agent="a", llm=LLMGateway(p, ["m"]), system="s", user="u",
                               toolbox=tools, output_model=HistoryReport)
    assert run.status == "done" and run.output.summary == "fine"
    assert tools.ran == [("codeintel.read_source", {"path": "x.py"})]  # bad call never ran
    assert run.invalid_tool_calls == 2
    assert [s.ok for s in run.steps] == [False, True, False, True]


async def test_unknown_tool_is_refused():
    tools = FakeTools()
    p = Scripted([calls(("shell.exec", {"cmd": "rm -rf /"})),
                  calls(("submit_result", {"summary": "s"}))])
    from heisenbug.domain import HistoryReport
    run = await run_tool_agent(agent="a", llm=LLMGateway(p, ["m"]), system="s", user="u",
                               toolbox=tools, output_model=HistoryReport)
    assert tools.ran == [] and run.invalid_tool_calls == 1 and run.status == "done"


async def test_step_limit_stops_endless_agent():
    """Tool steps 1..max-1, then ONE final answer in JSON mode; garbage there -> incomplete."""
    tools = FakeTools()
    p = Scripted([calls(("codeintel.read_source", {"path": "x.py"}))] * 2 + ["not json"] * 3)
    from heisenbug.domain import HistoryReport
    run = await run_tool_agent(agent="a", llm=LLMGateway(p, ["m"]), system="s", user="u",
                               toolbox=tools, output_model=HistoryReport, max_steps=3)
    assert run.status == "incomplete" and run.output is None and len(tools.ran) == 2
    assert run.steps[-1].tool == "(final answer, JSON mode)" and not run.steps[-1].ok


async def test_final_answer_in_json_mode_sees_the_tool_results():
    tools = FakeTools()
    p = Scripted([calls(("codeintel.read_source", {"path": "x.py"})),
                  json.dumps({"summary": "nothing suspicious"})])
    from heisenbug.domain import HistoryReport
    run = await run_tool_agent(agent="a", llm=LLMGateway(p, ["m"]), system="s", user="u",
                               toolbox=tools, output_model=HistoryReport, max_steps=2)
    assert run.status == "done" and run.output.summary == "nothing suspicious"
    assert "def test(): ..." in p.sent[-1]["messages"][-1]["content"]  # the tool result


async def test_big_tool_results_are_truncated():
    tools = FakeTools()
    p = Scripted([calls(("codeintel.read_source", {"path": "big.py"})),
                  calls(("submit_result", {"summary": "s"}))])
    from heisenbug.domain import HistoryReport
    await run_tool_agent(agent="a", llm=LLMGateway(p, ["m"]), system="s", user="u",
                         toolbox=tools, output_model=HistoryReport)
    tool_msg = next(m for m in p.sent[1]["messages"] if m["role"] == "tool")["content"]
    assert len(tool_msg) < 3200 and "truncated" in tool_msg


# ---------------- supervisor ----------------

def view(hyps, runs_left=100, iteration=1):
    return supervisor.SupervisorView(target="t.py::x", baseline="0/20", hypotheses=hyps,
                                     runs_left=runs_left, iteration=iteration, max_iterations=8)


async def test_supervisor_cannot_fix_without_confirmation():
    p = Scripted(['{"action": "propose_fix", "hypothesis_ids": ["H1"], "rationale": "go"}'])
    res = await supervisor.decide_next(LLMGateway(p, ["m"]), view([H("H1"), H("H2", "RANDOMNESS")]))
    assert res.decision.action == "experiment" and res.overridden


async def test_supervisor_budget_exhausted_needs_no_llm():
    p = Scripted([])  # any LLM call would fail: there are no answers
    res = await supervisor.decide_next(LLMGateway(p, ["m"]), view([H("H1")], runs_left=2))
    assert res.decision.action == "report" and not res.used_llm and p.sent == []


async def test_supervisor_all_refuted_reports():
    res = await supervisor.decide_next(LLMGateway(Scripted([]), ["m"]),
                                       view([H("H1", status="refuted")]))
    assert res.decision.action == "report"


async def test_supervisor_find_polluter_only_for_order():
    p = Scripted(['{"action": "find_polluter", "hypothesis_ids": ["H1"], "rationale": "x"}'])
    res = await supervisor.decide_next(LLMGateway(p, ["m"]), view([H("H1", "TIME")]))
    assert res.decision.action == "experiment"


# ---------------- designer ----------------

def d_input(**kw):
    base = {"target": "tests/a.py::t", "hypotheses": [H("H1", "ORDER_POLLUTION"), H("H2", "TIME")],
                "catalog": describe_kinds(), "known_tests": ["tests/a.py::t", "tests/b.py::p"],
                "runs_left": 60}
    return designer.DesignerInput(**{**base, **kw})


def plan(*exps):
    return designer.DesignerPlan(experiments=[PlannedExperiment(**e) for e in exps])


def test_designer_accepts_valid_plan():
    good = plan({"hypothesis_id": "H1", "preceding": ["tests/b.py::p"], "runs": 20, "why": "w"},
                {"hypothesis_id": "H2", "runs": 20, "why": "w",
                 "perturbations": [{"kind": "freeze_clock", "params": {"at": "2026-01-31T23:59:00"}}]})
    assert designer.check_plan(d_input(), good) == []


def test_designer_rejects_bad_plans():
    bad = plan({"hypothesis_id": "H9", "runs": 50, "why": "w",
                "perturbations": [{"kind": "teleport", "params": {}}]},
               {"hypothesis_id": "H1", "preceding": ["tests/ghost.py::g"], "runs": 20, "why": "w"},
               {"hypothesis_id": "H2", "runs": 20, "why": "w",
                "perturbations": [{"kind": "cpu_limit", "params": {"cpus": 99}}]})
    problems = " | ".join(designer.check_plan(d_input(), bad))
    for expected in ("unknown hypothesis_id", "unknown kind", "does not exist", "cpu_limit params",
                     "exceed the budget"):
        assert expected in problems


async def test_designer_fixes_itself_after_feedback():
    first = {"experiments": [{"hypothesis_id": "H1", "preceding": ["tests/ghost.py::g"],
                              "runs": 20, "why": "w"}]}
    second = {"experiments": [{"hypothesis_id": "H1", "preceding": ["tests/b.py::p"],
                               "runs": 20, "why": "w"}]}
    p = Scripted([json.dumps(first), json.dumps(second)])
    out = await designer.design(LLMGateway(p, ["m"]), d_input())
    assert out.experiments[0].preceding == ["tests/b.py::p"]
    assert "does not exist" in p.sent[1]["messages"][-1]["content"]


# ---------------- forensics / fixer guardrails ----------------

def test_forensics_cleanup_dedupes_and_renumbers():
    r = ForensicsReport(
        evidence=[CodeEvidence(id="X7", file="a.py", line=3, snippet="CACHE[...]", why="global")],
        hypotheses=[H("A", "TIME", prior=0.2), H("B", "ORDER_POLLUTION", prior=0.9),
                    Hypothesis(id="C", category="ORDER_POLLUTION", statement="dup", prior=0.5,
                               evidence_ids=["X7", "missing"])])
    clean = forensics.clean_report(r)
    assert [h.id for h in clean.hypotheses] == ["H1", "H2"]
    assert [h.category for h in clean.hypotheses] == ["ORDER_POLLUTION", "TIME"]
    assert clean.evidence[0].id == "E1"


def test_fixer_guardrail_blocks_cheating_and_unsafe_paths():
    diff = "--- a/tests/x.py\n+++ b/tests/x.py\n@@ -1 +1,2 @@\n+@pytest.mark.skip\n def t(): pass\n"
    assert "skips or retries" in " ".join(fixer.diff_problems(diff))
    unsafe = "--- a/../../etc/passwd\n+++ b/../../etc/passwd\n@@ -1 +1 @@\n-a\n+b\n"
    assert "unsafe path" in " ".join(fixer.diff_problems(unsafe))


def test_fix_proposal_requires_unified_diff():
    with pytest.raises(ValueError):
        FixProposal(status="proposed", diff="just change line 3", explanation="x")


def test_outcome_model_roundtrip():
    o = ExperimentOutcome(experiment_id="X1", hypothesis_id="H1",
                          perturbations=[PerturbationSpec(kind="timezone", params={"tz": "UTC"})],
                          failures=3, runs=20, errors=0, verdict="inconclusive",
                          deterministic=False, reason="r")
    assert ExperimentOutcome.model_validate_json(o.model_dump_json()) == o


def test_designer_rejects_repeating_a_past_experiment():
    past = [ExperimentOutcome(experiment_id="X1", hypothesis_id="H1", preceding=["tests/b.py::p"],
                              perturbations=[], failures=0, runs=30, errors=0,
                              verdict="refuted", deterministic=False, reason="r")]
    again = plan({"hypothesis_id": "H1", "preceding": ["tests/b.py::p"], "runs": 30, "why": "w"})
    assert "already ran" in " ".join(designer.check_plan(d_input(past=past), again))


async def test_a_malformed_tool_call_rejected_by_the_provider_is_retried():
    """Groq 400 'tool_use_failed' (the model wrote prose as arguments) must not kill the agent."""
    from heisenbug.agents.base import run_tool_agent
    from heisenbug.llm import ChatResult, LLMGateway
    from pydantic import BaseModel

    class Out(BaseModel):
        answer: str

    llm = Scripted([ChatResult(content="", malformed="tool_use_failed: **Evidence** | ID |"),
                    calls(("submit_result", {"answer": "ok"}))])
    run = await run_tool_agent(agent="t", llm=LLMGateway(llm, ["m"]), system="s", user="u",
                               toolbox=FakeTools(), output_model=Out)
    assert run.status == "done" and run.output.answer == "ok"
    assert run.invalid_tool_calls == 1 and run.steps[0].tool == "(malformed)"
    assert "Do NOT write the answer as text" in llm.sent[1]["messages"][-1]["content"]


@pytest.mark.parametrize("generation", [
    '{\n  "answer": "from text"\n}',
    'Here it is: {"name": "json", "arguments": {"answer": "from text"}} done',
    '{"name": "json", "arguments": "{\\"answer\\": \\"from text\\"}"}',
])
async def test_a_final_answer_written_as_text_is_salvaged_if_it_validates(generation):
    from heisenbug.agents.base import run_tool_agent
    from heisenbug.llm import ChatResult, LLMGateway
    from pydantic import BaseModel

    class Out(BaseModel):
        answer: str

    llm = Scripted([ChatResult(content="", malformed="model did not call a tool",
                               malformed_output=generation)])
    run = await run_tool_agent(agent="t", llm=LLMGateway(llm, ["m"]), system="s", user="u",
                               toolbox=FakeTools(), output_model=Out)
    assert run.status == "done" and run.output.answer == "from text"


async def test_text_that_does_not_validate_is_not_accepted():
    from heisenbug.agents.base import salvage_answer
    from pydantic import BaseModel

    class Out(BaseModel):
        answer: str

    assert salvage_answer('**Evidence** | {"wrong": 1}', Out) is None


def test_designer_check_rejects_protected_env_vars_before_the_sandbox():
    """Found in the Phase 12 evaluation: env TZ crashed a whole case inside the sandbox."""
    from heisenbug.domain import PerturbationSpec, PlannedExperiment

    inp = designer.DesignerInput(
        target="tests/a.py::t", runs_left=100, catalog=describe_kinds(),
        hypotheses=[Hypothesis(id="H1", category="TIMEZONE_LOCALE", statement="tz", prior=0.5)])
    bad = designer.DesignerPlan(experiments=[PlannedExperiment(
        hypothesis_id="H1", runs=30, why="tz",
        perturbations=[PerturbationSpec(kind="env", params={"set": {"TZ": "Asia/Tokyo"}})])])
    assert any("env params invalid" in p for p in designer.check_plan(inp, bad))
    ok = bad.model_copy(update={"experiments": [bad.experiments[0].model_copy(update={
        "perturbations": [PerturbationSpec(kind="env", params={"set": {"ZOO_ENV": "ci"}})]})]})
    assert designer.check_plan(inp, ok) == []
