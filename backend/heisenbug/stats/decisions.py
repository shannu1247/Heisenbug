"""Decision rules from PRD section 8, as plain, testable functions.

In simple words:
  - We compare how often a test fails normally (baseline) and with a change (perturbed).
  - Fisher's exact test answers: "could this difference be luck?" (small p-value = not luck).
  - The Wilson interval gives a safe range for a failure rate measured from few runs.
  - Errors (crashes, timeouts) are never counted: only passes and failures are.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from scipy.stats import fisher_exact

Z95 = 1.959963984540054
Status = Literal["confirmed", "refuted", "inconclusive"]
Direction = Literal["increase", "decrease"]


@dataclass(frozen=True)
class Rate:
    failures: int
    runs: int  # passes + failures (errors excluded)

    def __post_init__(self) -> None:
        if self.runs < 0 or not 0 <= self.failures <= self.runs:
            raise ValueError(f"invalid rate {self.failures}/{self.runs}")

    @property
    def rate(self) -> float:
        return self.failures / self.runs if self.runs else 0.0

    @property
    def passes(self) -> int:
        return self.runs - self.failures

    def flipped(self) -> Rate:
        """Count passes as the 'event' instead of failures."""
        return Rate(self.passes, self.runs)


def wilson_interval(k: int, n: int, z: float = Z95) -> tuple[float, float]:
    """95% Wilson score interval for k events in n trials. Works well for small n and k=0."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def difference_interval(perturbed: Rate, baseline: Rate) -> tuple[float, float]:
    """95% interval for (perturbed rate - baseline rate). Newcombe's method (built from Wilson)."""
    p1, p0 = perturbed.rate, baseline.rate
    l1, u1 = wilson_interval(perturbed.failures, perturbed.runs)
    l0, u0 = wilson_interval(baseline.failures, baseline.runs)
    d = p1 - p0
    return d - math.sqrt((p1 - l1) ** 2 + (u0 - p0) ** 2), d + math.sqrt((u1 - p1) ** 2 + (p0 - l0) ** 2)


def fisher_one_sided(perturbed: Rate, baseline: Rate) -> float:
    """p-value for 'the perturbed failure rate is HIGHER than the baseline rate'."""
    table = [[perturbed.failures, perturbed.passes], [baseline.failures, baseline.passes]]
    return float(fisher_exact(table, alternative="greater").pvalue)


@dataclass(frozen=True)
class Decision:
    status: Status
    p_value: float
    deterministic: bool          # perturbed run always gives the "bad" outcome
    effect_low: float            # interval for the change in failure rate
    effect_high: float
    reason: str                  # short, plain-English explanation for the UI


def decide(baseline: Rate, perturbed: Rate, *, direction: Direction = "increase",
           alpha: float = 0.01, min_rate: float = 0.5, max_effect: float = 0.15,
           deterministic_runs: int = 20) -> Decision:
    """Did the change make the test fail more (direction='increase')?

    direction='decrease' asks the opposite: did the change make it PASS more? (used for
    EXTERNAL_DEPENDENCY: the test fails without network and passes with it.)
    """
    if direction == "decrease":
        baseline, perturbed = baseline.flipped(), perturbed.flipped()

    p = fisher_one_sided(perturbed, baseline) if perturbed.runs and baseline.runs else 1.0
    lo, hi = difference_interval(perturbed, baseline)
    deterministic = perturbed.runs >= deterministic_runs and perturbed.failures == perturbed.runs
    word = "fails" if direction == "increase" else "passes"

    if p < alpha and perturbed.rate >= min_rate:
        reason = (f"{word} {perturbed.failures}/{perturbed.runs} with the change vs "
                  f"{baseline.failures}/{baseline.runs} normally (p={p:.1e})")
        return Decision("confirmed", p, deterministic, lo, hi, reason)
    if hi < max_effect:
        reason = (f"the change makes at most {hi:.0%} difference "
                  f"({perturbed.failures}/{perturbed.runs} vs {baseline.failures}/{baseline.runs})")
        return Decision("refuted", p, False, lo, hi, reason)
    reason = (f"not enough evidence yet ({perturbed.failures}/{perturbed.runs} vs "
              f"{baseline.failures}/{baseline.runs}); more runs needed")
    return Decision("inconclusive", p, False, lo, hi, reason)


@dataclass(frozen=True)
class FixCheck:
    passed: bool
    reason: str
    trigger_upper_bound: float  # worst-case failure rate still possible under the trigger


def verify_fix(under_trigger: Rate, baseline: Rate, *, min_trigger_runs: int = 50,
               min_baseline_runs: int = 20) -> FixCheck:
    """A fix is accepted only with ZERO failures in enough runs, under the trigger AND normally."""
    _, upper = wilson_interval(under_trigger.failures, under_trigger.runs)
    if under_trigger.runs < min_trigger_runs or baseline.runs < min_baseline_runs:
        return FixCheck(False, f"too few runs (need {min_trigger_runs} with trigger, "
                               f"{min_baseline_runs} normal)", upper)
    if under_trigger.failures or baseline.failures:
        return FixCheck(False, f"still fails: {under_trigger.failures}/{under_trigger.runs} with "
                               f"trigger, {baseline.failures}/{baseline.runs} normal", upper)
    return FixCheck(True, f"0/{under_trigger.runs} with trigger and 0/{baseline.runs} normal; "
                          f"remaining failure rate is at most {upper:.1%}", upper)
