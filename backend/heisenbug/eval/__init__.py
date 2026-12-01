"""Evaluation on the Flaky Zoo: run every case, score it against the answer key, report."""

from .cases import EvalCase, load_cases, select
from .report import markdown, summarize
from .runner import AUTO_DECISIONS, LLMTracker, QuotaExhausted, RunOptions, run_case
from .score import CaseScore, score

__all__ = ["AUTO_DECISIONS", "CaseScore", "EvalCase", "LLMTracker", "QuotaExhausted",
           "RunOptions", "load_cases", "markdown", "run_case", "score", "select", "summarize"]
