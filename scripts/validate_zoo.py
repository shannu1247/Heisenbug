"""Phase 8: prove the Flaky Zoo answer key is correct, using the real testlab engine.

For every case in flaky_zoo/cases.yaml:
  flaky + reproducible : run normally (baseline) and with the trigger.
                         PASS if the trigger gives the "bad" outcome in EVERY run.
  not reproducible     : run normally only (information).
  control (NONE)       : run normally AND under a stress mix of changes.
                         PASS if it never fails.

Usage:  python scripts/validate_zoo.py [--runs 6] [--only order_cache,tz_epoch_format]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from mcp_servers.testlab.engine import ExperimentSpec, run_experiment
from mcp_servers.testlab.perturbations import Perturbation

ZOO = ROOT / "flaky_zoo"
# Changes that must NOT break a correctly written test.
STRESS = [
    Perturbation(kind="hash_seed", params={"seed": [0, 1, 2, 3, 4, 5]}),
    Perturbation(kind="random_seed", params={"seed": [0, 1, 2, 3, 4, 5]}),
    Perturbation(kind="timezone", params={"tz": "Pacific/Kiritimati"}),
    Perturbation(kind="freeze_clock", params={"at": "2026-01-31T23:30:00"}),
]


def run(case: dict, runs: int, **extra) -> dict:
    spec = ExperimentSpec(target=case["nodeid"], runs=runs, **extra)
    r = run_experiment(ZOO, spec)
    return {"pass": r.passes, "fail": r.failures, "err": r.errors, "sec": r.duration_s,
            "fingerprints": r.fingerprints,
            "first_error": next((x.log_tail for x in r.runs if x.log_tail), None)}


def check(case: dict, runs: int) -> dict:
    out = {"id": case["id"], "category": case["category"]}
    trigger = case.get("trigger") or {}
    out["baseline"] = run(case, runs)

    if case["category"] == "NONE":
        out["stress"] = run(case, runs, perturbations=STRESS)
        ok = out["baseline"]["fail"] == 0 and out["stress"]["fail"] == 0 \
            and out["baseline"]["err"] == 0 and out["stress"]["err"] == 0
        out["verdict"] = "PASS" if ok else "WRONG: control test failed"
        return out

    if case.get("reproducible", True) is False:
        out["verdict"] = "INFO (not reproducible by design)"
        return out

    out["trigger"] = run(case, runs, preceding=trigger.get("preceding", []),
                         perturbations=[Perturbation(**p) for p in trigger.get("perturbations", [])])
    t = out["trigger"]
    if case.get("direction", "increase") == "decrease":
        ok = t["pass"] == runs and out["baseline"]["fail"] == runs
    else:
        ok = t["fail"] == runs
    out["verdict"] = "PASS" if ok else "WRONG: trigger did not reproduce every time"
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=6)
    ap.add_argument("--only", default="")
    args = ap.parse_args()

    cases = yaml.safe_load((ZOO / "cases.yaml").read_text())["cases"]
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in wanted]

    t0, results = time.monotonic(), []
    for c in cases:
        res = check(c, args.runs)
        results.append(res)
        b = res["baseline"]
        trig = res.get("trigger") or res.get("stress")
        trig_txt = f"{trig['fail']}/{trig['pass'] + trig['fail']} fail" if trig else "-"
        print(f"{res['verdict'][:5]:5}  {c['id']:24} {c['category']:20} "
              f"normal {b['fail']}/{b['pass'] + b['fail']} fail | with trigger/stress {trig_txt}"
              f"{'  errors!' if b['err'] or (trig and trig['err']) else ''}", flush=True)

    out = ROOT / "data" / "zoo_validation.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(results, indent=2))
    bad = [r for r in results if r["verdict"].startswith("WRONG")]
    print(f"\n{len(results) - len(bad)}/{len(results)} cases OK in {time.monotonic() - t0:.0f}s "
          f"-> {out}")
    for r in bad:
        print("  WRONG:", r["id"], json.dumps({k: r.get(k) for k in ("baseline", "trigger", "stress")})[:600])
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
