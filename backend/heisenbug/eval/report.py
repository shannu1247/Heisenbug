"""Aggregate case scores into metrics and a readable Markdown report."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from ..stats.decisions import wilson_interval
from .score import CaseScore


def _rate(k: int, n: int) -> dict[str, Any]:
    lo, hi = wilson_interval(k, n)
    return {"k": k, "n": n, "rate": round(k / n, 3) if n else None,
            "wilson_95": [round(lo, 3), round(hi, 3)]}


def _frac(values: list[bool | None]) -> dict[str, Any]:
    vals = [v for v in values if v is not None]
    return _rate(sum(vals), len(vals))


def summarize(scores: list[CaseScore]) -> dict[str, Any]:
    done = [s for s in scores if s.verdict != "error"]
    flaky = [s for s in done if s.expected != "NONE"]
    reproducible = [s for s in flaky if s.verdict != "honest_unknown"]
    controls = [s for s in done if s.expected == "NONE"]
    by_cat: dict[str, list[CaseScore]] = defaultdict(list)
    for s in done:
        by_cat[s.expected].append(s)
    verdicts: dict[str, int] = defaultdict(int)
    for s in scores:
        verdicts[s.verdict] += 1
    return {
        "cases": len(scores), "errors": len(scores) - len(done),
        "verdicts": dict(sorted(verdicts.items())),
        # the headline: right diagnosis on the flaky cases (non-reproducible counts if honest)
        "diagnosis_accuracy": _rate(sum(s.good for s in flaky), len(flaky)),
        # the same, only on cases where every LLM call worked (rate limits distort results)
        "diagnosis_accuracy_clean": _rate(sum(s.good for s in flaky if not s.llm_degraded),
                                          sum(not s.llm_degraded for s in flaky)),
        "wrong_diagnoses": sum(s.verdict == "wrong" for s in done),
        "control_true_negative": _rate(sum(s.good for s in controls), len(controls)),
        "hypothesis_recall": _frac([s.hypothesis_recall for s in flaky]),
        "reproduced": _frac([s.reproduced for s in reproducible]),
        "deterministic_repro": _frac([s.deterministic for s in reproducible if s.reproduced]),
        "polluter_correct": _frac([s.polluter_correct for s in done]),
        "fix_verified": _frac([s.fix_verified for s in done]),
        "llm_degraded_cases": sum(s.llm_degraded for s in scores),
        "cost": {"llm_calls": sum(s.llm_calls for s in done),
                 "sandbox_runs": sum(s.sandbox_runs for s in done),
                 "minutes": round(sum(s.duration_s for s in scores) / 60, 1),
                 "llm_calls_per_case": round(sum(s.llm_calls for s in done) / len(done), 1)
                 if done else 0},
        "by_category": {c: {"n": len(v), "good": sum(s.good for s in v),
                            "recall": sum(bool(s.hypothesis_recall) for s in v),
                            "reproduced": sum(bool(s.reproduced) for s in v)}
                        for c, v in sorted(by_cat.items())},
    }


def _pct(r: dict[str, Any]) -> str:
    if not r["n"]:
        return "n/a"
    lo, hi = r["wilson_95"]
    return f"{r['k']}/{r['n']} = {100 * r['rate']:.0f}% (95% CI {100 * lo:.0f}–{100 * hi:.0f}%)"


def markdown(summary: dict[str, Any], scores: list[CaseScore], title: str) -> str:
    s = summary
    lines = [f"# {title}", "",
             "| Metric | Result |", "|---|---|",
             f"| **Diagnosis accuracy** (flaky cases) | {_pct(s['diagnosis_accuracy'])} |",
             f"| ... on cases without LLM failures | {_pct(s['diagnosis_accuracy_clean'])} |",
             f"| Wrong diagnoses (confirmed a false cause) | {s['wrong_diagnoses']} |",
             f"| Controls left alone (true negatives) | {_pct(s['control_true_negative'])} |",
             f"| Forensics proposed the right category | {_pct(s['hypothesis_recall'])} |",
             f"| Reproduced (reproducible cases) | {_pct(s['reproduced'])} |",
             f"| ... of which deterministic | {_pct(s['deterministic_repro'])} |",
             f"| Polluter isolated (order cases) | {_pct(s['polluter_correct'])} |",
             f"| Fix verified | {_pct(s['fix_verified'])} |",
             f"| Cases with LLM failures (rate limits) | {s['llm_degraded_cases']} |",
             f"| Errors | {s['errors']} |",
             (f"| Cost | {s['cost']['llm_calls']} LLM calls "
              f"({s['cost']['llm_calls_per_case']}/case), "
              f"{s['cost']['sandbox_runs']} sandbox runs, {s['cost']['minutes']} min |"),
             "", "## By category", "",
             "| Category | Cases | Good | Right hypothesis proposed | Reproduced |",
             "|---|---|---|---|---|"]
    for cat, v in s["by_category"].items():
        lines.append(f"| {cat} | {v['n']} | {v['good']} | {v['recall']} | {v['reproduced']} |")
    lines += ["", "## Every case", "",
              "| Case | Expected | Verdict | Outcome | Confirmed | Proposed | LLM | Runs |",
              "|---|---|---|---|---|---|---|---|"]
    for c in scores:
        mark = "✅" if c.good else "❌"
        lines.append(f"| {c.case_id} | {c.expected} | {mark} {c.verdict} | {c.outcome} | "
                     f"{', '.join(c.confirmed) or '–'} | {', '.join(c.proposed) or '–'} | "
                     f"{c.llm_calls}{' ⚠' if c.llm_degraded else ''} | {c.sandbox_runs} |")
    bad = [c for c in scores if not c.good]
    if bad:
        lines += ["", "## What went wrong", ""]
        for c in bad:
            why = c.error or "; ".join(c.notes[-3:]) or "-"
            lines.append(f"- **{c.case_id}** ({c.verdict}): {why[:400]}")
    return "\n".join(lines) + "\n"
