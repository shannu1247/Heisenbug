"""Wire the nodes into the LangGraph StateGraph (ARCHITECTURE Diagram 3)."""

from __future__ import annotations

from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy

from . import nodes as n
from .services import LabError, Services
from .state import InvestigationState

# Sandbox hiccups (Docker busy, container crash) are retried; bad input is not.
LAB_RETRY = RetryPolicy(max_attempts=3, initial_interval=2.0, backoff_factor=2.0,
                        retry_on=LabError)


def build_graph(checkpointer=None):
    b = StateGraph(InvestigationState, context_schema=Services)

    b.add_node("intake", n.intake, retry_policy=LAB_RETRY)
    b.add_node("triage", n.triage, retry_policy=LAB_RETRY)
    b.add_node("history", n.history_node)
    b.add_node("forensics", n.forensics_node)
    b.add_node("join", n.join)
    b.add_node("supervisor", n.supervisor_node)
    b.add_node("designer", n.designer_node)
    b.add_node("network_gate", n.network_gate)
    b.add_node("runner", n.runner, retry_policy=LAB_RETRY)
    b.add_node("polluter", n.polluter_node, retry_policy=LAB_RETRY)
    b.add_node("verifier", n.verifier)
    b.add_node("fixer", n.fixer_node)
    b.add_node("fix_verify", n.fix_verify, retry_policy=LAB_RETRY)
    b.add_node("approval", n.approval)
    b.add_node("apply", n.apply, retry_policy=LAB_RETRY)
    b.add_node("budget_gate", n.budget_gate)
    b.add_node("report", n.report)

    b.add_edge(START, "intake")
    b.add_conditional_edges("intake", n.route_intake, ["triage", "history", "forensics", "report"])
    b.add_edge(["triage", "history", "forensics"], "join")  # waits for ALL three
    b.add_conditional_edges("join", n.route_join, ["supervisor", "report"])
    b.add_conditional_edges("supervisor", n.route_supervisor,
                            ["designer", "polluter", "fixer", "budget_gate", "report"])
    b.add_conditional_edges("designer", n.route_designer, ["network_gate", "runner", "supervisor"])
    b.add_conditional_edges("network_gate", n._dispatch, ["runner", "supervisor"])
    b.add_edge("runner", "verifier")
    b.add_edge("polluter", "verifier")
    b.add_edge("verifier", "supervisor")
    b.add_conditional_edges("fixer", n.route_fixer, ["fix_verify", "supervisor", "report"])
    b.add_conditional_edges("fix_verify", n.route_fix_verify, ["approval", "fixer", "report"])
    b.add_conditional_edges("approval", n.route_approval, ["apply", "report"])
    b.add_edge("apply", "report")
    b.add_conditional_edges("budget_gate", n.route_budget, ["supervisor", "report"])
    b.add_edge("report", END)

    return b.compile(checkpointer=checkpointer)
