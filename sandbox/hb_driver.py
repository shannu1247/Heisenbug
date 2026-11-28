"""Heisenbug driver. Runs INSIDE the sandbox container as its main program.

Input : env var HB_SPEC (JSON), written by the testlab engine on the host:
  {
    "target": "tests/x.py::test_y",          # the test we study
    "nodeids": ["tests/a.py::t", "..."],     # what the main pytest runs, in order (target included)
    "concurrent": ["tests/b.py::t2"],        # partner tests started in OTHER pytest processes
                                             #   at the same time (parallel experiments)
    "runs": [ {"env": {...}}, ... ],         # one entry per repetition (sweeps differ per run)
    "pytest_args": [],                       # extra pytest arguments
    "cwd": "",                               # folder (inside the repo) to run pytest from
    "run_timeout_s": 120
  }

Output: one line per repetition on stdout, starting with "HB:" so it can be told apart
from any other output:
  HB:{"run": 0, "outcome": "failed", "results": [...], "duration_s": 0.71, "exit_code": 1}
and a final line  HB:{"done": true}
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

SRC = Path("/src")
WORK = Path("/work")
IGNORE = shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".venv", "venv",
                                "node_modules", "*.pyc")
PARTNER_LEAD_S = 0.5  # partners start first, so the target always runs while they are busy


def emit(obj: dict) -> None:
    sys.stdout.write("HB:" + json.dumps(obj) + "\n")
    sys.stdout.flush()


def target_outcome(target: str, results: list[dict]) -> str:
    """Outcome of the studied test in one run. 'error' means: could not tell (not a failure)."""
    mine = [r for r in results
            if r["nodeid"] == target or r["nodeid"].startswith(target + "[")]
    if any(r["outcome"] == "collect_error" for r in results):
        return "error"
    if not mine:
        return "error"  # the target never ran
    if any(r["outcome"] == "failed" for r in mine):
        return "failed"
    if any(r["outcome"] == "error" for r in mine):
        return "error"
    if all(r["outcome"] == "skipped" for r in mine):
        return "skipped"
    return "passed"


def start_pytest(repo: Path, spec: dict, nodeids: list[str], env: dict,
                 result_file: Path) -> subprocess.Popen:
    result_file.unlink(missing_ok=True)
    # absolute paths, so the tests can be run from any folder (cwd experiments)
    args = [str(repo / n) for n in nodeids]
    cmd = [sys.executable, "-m", "pytest", "-p", "hb_plugin", "-p", "no:cacheprovider",
           "-q", "--rootdir", str(repo), *spec.get("pytest_args", []), *args]
    return subprocess.Popen(cmd, cwd=repo / spec.get("cwd", ""),
                            env={**env, "HB_RESULT_FILE": str(result_file)},
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def read_results(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def one_run(index: int, spec: dict, run: dict) -> dict:
    repo = WORK / f"run{index}"
    if repo.exists():
        shutil.rmtree(repo)
    shutil.copytree(SRC, repo, ignore=IGNORE)  # fresh copy: earlier runs cannot leave files behind

    env = {**os.environ, **run.get("env", {})}
    env.pop("HB_SPEC", None)
    timeout = spec.get("run_timeout_s", 120)

    t0 = time.monotonic()
    partners = []
    for j, nodeid in enumerate(spec.get("concurrent", [])):
        partner_env = {k: v for k, v in env.items() if k not in ("HB_ORDER", "HB_REPEAT")}
        partners.append(start_pytest(repo, spec, [nodeid], partner_env,
                                     Path(f"/tmp/hb_partner_{index}_{j}.jsonl")))
    if partners:
        time.sleep(PARTNER_LEAD_S)

    result_file = Path(f"/tmp/hb_results_{index}.jsonl")
    main = start_pytest(repo, spec, spec["nodeids"], env, result_file)
    timed_out = False
    try:
        out, _ = main.communicate(timeout=timeout)
        exit_code, tail = main.returncode, (out or "")[-1500:]
    except subprocess.TimeoutExpired:
        main.kill()
        main.communicate()
        timed_out, exit_code, tail = True, -1, "run timed out"
    for p in partners:
        try:
            p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()

    results = read_results(result_file)
    outcome = "error" if timed_out else target_outcome(spec["target"], results)
    rec = {"run": index, "outcome": outcome, "results": results, "exit_code": exit_code,
           "duration_s": round(time.monotonic() - t0, 3), "env": run.get("env", {})}
    if outcome == "error":
        rec["log_tail"] = tail
    shutil.rmtree(repo, ignore_errors=True)
    return rec


def collect(spec: dict) -> None:
    """List test node ids. Runs INSIDE the box: collecting imports the repo's code."""
    repo = WORK / "collect"
    shutil.copytree(SRC, repo, ignore=IGNORE)
    proc = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q",
                           "-p", "no:cacheprovider", "--rootdir", str(repo),
                           *[str(repo / s) for s in spec.get("paths", [])]],
                          check=False, cwd=repo, capture_output=True, text=True, timeout=300)
    ids = [line.strip() for line in proc.stdout.splitlines() if "::" in line]
    emit({"collected": ids, "exit_code": proc.returncode,
          "log_tail": "" if ids else (proc.stdout + proc.stderr)[-1500:]})


def main() -> None:
    spec = json.loads(os.environ["HB_SPEC"])
    if spec.get("mode") == "collect":
        collect(spec)
        emit({"done": True})
        return
    for i, run in enumerate(spec["runs"]):
        emit(one_run(i, spec, run))
    emit({"done": True})


if __name__ == "__main__":
    main()
