"""Find which earlier test(s) pollute the target, by splitting the candidates in halves.

  candidates = [t1 ... t40], target fails when ALL run first?
     yes -> try first half; fails? keep it. else try second half; fails? keep it.
            neither half alone fails -> the polluter needs tests from both halves: stop.
  About log2(40) = 6 probes instead of 40.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

FailsFn = Callable[[list[str]], tuple[int, int]]  # preceding -> (failures, counted runs)


@dataclass
class PolluterSearch:
    polluters: list[str]
    probes: list[dict] = field(default_factory=list)
    runs_used: int = 0
    all_candidates_fail: bool = False


def find_polluter(fails: FailsFn, candidates: list[str], max_probes: int = 14) -> PolluterSearch:
    result = PolluterSearch(polluters=[])

    def probe(prec: list[str]) -> bool:
        f, n = fails(prec)
        result.runs_used += n
        result.probes.append({"preceding": len(prec), "first": prec[:1], "failures": f, "runs": n})
        return n > 0 and f == n  # order pollution is deterministic: must fail EVERY time

    if not candidates or not probe(candidates):
        return result
    result.all_candidates_fail = True
    current = list(candidates)
    while len(current) > 1 and len(result.probes) < max_probes:
        half = len(current) // 2
        left, right = current[:half], current[half:]
        if probe(left):
            current = left
        elif probe(right):
            current = right
        else:
            break  # needs a combination from both halves
    result.polluters = current
    return result
