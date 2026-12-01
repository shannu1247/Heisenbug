"""The evaluation harness: answer key, scoring, report, and unattended runs of the graph."""

from pathlib import Path

import pytest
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
from heisenbug.eval.cases import EvalCase
from heisenbug.graph import Services, build_graph
from heisenbug.llm import LLMCallRecord, LLMGateway
from helpers import FakeTools, Scripted
from langgraph.checkpoint.memory import InMemorySaver
from test_graph import DESIGN_TWO, FIXER, POLLUTER, SUP_EXPERIMENT, SUP_FIX, TARGET, FakeLab

ZOO = Path(__file__).resolve().parents[2] / "flaky_zoo"
CASES = load_cases(ZOO / "cases.yaml")


def test_the_answer_key_loads():
    assert len(CASES) == 42
    assert sum(c.is_control for c in CASES) == 8
    by_id = {c.id: c for c in CASES}
    assert by_id["random_uuid"].reproducible is False
    assert by_id["external_http"].direction == "decrease"
    assert by_id["order_cache"].polluter.endswith("test_login_sets_user")


def test_select_by_id_category_and_controls():
    assert [c.id for c in select(CASES, ["order_cache"])] == ["order_cache"]
    assert len(select(CASES, ["TIME"])) == 4
    assert len(select(CASES, ["controls", "HASH_ORDER"])) == 11
    assert len(select(CASES, None)) == 42
    with pytest.raises(ValueError, match="nope"):
        select(CASES, ["nope"])


# ---------------------------------------------------------------- scoring

ORDER = EvalCase("order_x", TARGET, "ORDER_POLLUTION", polluter=POLLUTER)
CONTROL = EvalCase("control_x", TARGET, "NONE")
UNREPRODUCIBLE = EvalCase("uuid_x", TARGET, "RANDOMNESS", reproducible=False)


def final(confirmed=(), proposed=("ORDER_POLLUTION", "TIME"), repro_for=None, polluters=(),
          outcome=None):
    hyps = {f"H{i}": {"category": c, "status": "confirmed" if c in confirmed else "refuted"}
            for i, c in enumerate(proposed, 1)}
    hid = next((k for k, v in hyps.items() if v["category"] == repro_for), None)
    return {"hypotheses": hyps, "notes": ["n"], "report": {
        "outcome": outcome or ("root_cause_found" if confirmed else "inconclusive"),
        "root_causes": [{"category": c} for c in confirmed],
        "reproduction": {"hypothesis_id": hid, "preceding": [POLLUTER], "deterministic": True}
        if hid else None,
        "polluters": list(polluters), "llm_calls": 4, "runs_used": 90, "iterations": 2}}


@pytest.mark.parametrize(("case", "state", "verdict"), [
    (ORDER, final(["ORDER_POLLUTION"], repro_for="ORDER_POLLUTION"), "correct"),
    (ORDER, final(["ORDER_POLLUTION", "TIME"], repro_for="ORDER_POLLUTION"), "correct_plus_extra"),
    (ORDER, final(["TIME"], repro_for="TIME"), "wrong"),
    (ORDER, final(), "missed"),
    (ORDER, final(outcome="broken_not_flaky", proposed=()), "missed"),
    (UNREPRODUCIBLE, final(proposed=("RANDOMNESS",)), "honest_unknown"),
    (UNREPRODUCIBLE, final(["TIME"], proposed=("TIME",)), "wrong"),
    (CONTROL, final(), "true_negative"),
    (CONTROL, final(["TIME"]), "false_positive"),
])
def test_verdicts(case, state, verdict):
    assert score(case, state).verdict == verdict


def test_diagnostic_signals():
    s = score(ORDER, final(["ORDER_POLLUTION"], repro_for="ORDER_POLLUTION",
                           polluters=[POLLUTER]), llm_failures=2)
    assert s.good and s.hypothesis_recall and s.reproduced and s.deterministic
    assert s.polluter_correct and s.llm_degraded and s.sandbox_runs == 90
    miss = score(ORDER, final(proposed=("TIME",)))
    assert miss.hypothesis_recall is False and miss.reproduced is False
    assert score(ORDER, None, error="LabError: docker").verdict == "error"


def test_summary_and_report():
    scores = [score(ORDER, final(["ORDER_POLLUTION"], repro_for="ORDER_POLLUTION")),
              score(ORDER, final(["TIME"], repro_for="TIME")),
              score(CONTROL, final()),
              score(ORDER, None, error="boom")]
    s = summarize(scores)
    assert s["diagnosis_accuracy"]["k"] == 1 and s["diagnosis_accuracy"]["n"] == 2
    assert s["wrong_diagnoses"] == 1 and s["errors"] == 1
    assert s["control_true_negative"]["rate"] == 1.0
    lo, hi = s["diagnosis_accuracy"]["wilson_95"]
    assert lo < 0.5 < hi  # 1/2 is weak evidence: the interval says so
    md = markdown(s, scores, "t")
    assert "| order_x | ORDER_POLLUTION | ❌ wrong |" in md and "## What went wrong" in md


def test_tracker_detects_the_daily_limit():
    t = LLMTracker()
    t(LLMCallRecord("a", "m1", False, 5, error="rate limited on m1: ... requests per day (RPD)"))
    assert not t.quota_exhausted(["m1", "m2"])
    t(LLMCallRecord("a", "m2", False, 5, error="Limit 200000 tokens per day (TPD)"))
    assert t.quota_exhausted(["m1", "m2"]) and t.failures == 2
    t(LLMCallRecord("a", "m1", False, 5, error="tokens per minute (TPM)"))
    assert t.failures == 3


# ---------------------------------------------------------------- unattended runs

def services(lab, answers):
    return Services(llm=LLMGateway(Scripted(answers), ["m"]), lab=lab,
                    toolboxes={"fixer": FakeTools()})


async def test_diagnosis_only_stops_at_the_root_cause():
    lab = FakeLab()
    case = EvalCase("c", TARGET, "ORDER_POLLUTION", polluter=POLLUTER)
    opts = RunOptions(propose_fix=False, generic_hypotheses=True)
    state, _, _, error = await run_case(build_graph(InMemorySaver()),
                                             services(lab, [SUP_EXPERIMENT, DESIGN_TWO, SUP_FIX]),
                                             case, "/repo", opts)
    assert error is None and state["report"]["outcome"] == "root_cause_found"
    assert state.get("fix") is None and lab.applied == []
    assert score(case, state).verdict == "correct"


async def test_fix_is_verified_but_never_applied():
    lab = FakeLab()
    case = EvalCase("c", TARGET, "ORDER_POLLUTION")
    opts = RunOptions(propose_fix=True, generic_hypotheses=True)
    state, events, _, error = await run_case(
        build_graph(InMemorySaver()),
        services(lab, [SUP_EXPERIMENT, DESIGN_TWO, SUP_FIX, *FIXER]), case, "/repo", opts)
    assert error is None and lab.applied == []
    assert state["report"]["outcome"] == "fix_verified_not_applied"
    assert {"type": "auto_decision", "kind": "apply_patch", "decision": "reject"} in events
    assert score(case, state).fix_verified is True


async def test_a_crashing_case_is_an_error_not_a_crash():
    lab = FakeLab(known=["tests/other.py::t"])  # target not collected -> fails cleanly
    case = EvalCase("c", TARGET, "TIME")
    state, _, _, error = await run_case(build_graph(InMemorySaver()), services(lab, []), case,
                                        "/repo", RunOptions(generic_hypotheses=True))
    assert error is None and score(case, state).verdict == "missed"

    class Exploding(FakeLab):
        async def collect_tests(self):
            raise RuntimeError("docker exploded")

    state, _, _, error = await run_case(build_graph(InMemorySaver()), services(Exploding(), []),
                                        case, "/repo", RunOptions(generic_hypotheses=True))
    assert state is None and "docker exploded" in error
    assert score(case, state, error=error).verdict == "error"
