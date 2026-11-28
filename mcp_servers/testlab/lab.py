"""EngineLab: everything the investigation needs from the sandbox, for ONE repository.

All results are plain dicts (JSON-ready). That is on purpose: in Phase 11 the testlab MCP
server returns exactly these dicts as structured tool results.
"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from pathlib import Path

from . import patching
from .engine import ExperimentReport, ExperimentSpec, SandboxConfig, collect_tests, run_experiment
from .perturbations import Perturbation, describe_kinds
from .polluter import find_polluter

DEFAULT_WORK_DIR = Path(__file__).resolve().parents[2] / "data" / "tmp"
COPY_IGNORE = shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".venv", "venv",
                                     "node_modules", "*.pyc")


def summarize(r: ExperimentReport) -> dict:
    first = next((x for x in r.runs if x.outcome == "failed"), None)
    err = next((x.log_tail for x in r.runs if x.outcome == "error" and x.log_tail), None)
    return {"run_id": r.run_id, "passes": r.passes, "failures": r.failures, "errors": r.errors,
            "skipped": r.skipped, "fingerprints": r.fingerprints,
            "first_failure": first.message if first else None,
            "first_error": (err or "")[-600:] or None, "duration_s": r.duration_s}


class EngineLab:
    def __init__(self, repo: Path, config: SandboxConfig | None = None,
                 work_dir: Path | None = None) -> None:
        self.repo = repo.resolve()
        if not self.repo.is_dir():
            raise FileNotFoundError(f"repository not found: {self.repo}")
        self.config = config or SandboxConfig.from_env()
        self.work_dir = work_dir or DEFAULT_WORK_DIR

    # ---- discovery ----
    def list_perturbations(self) -> list[dict]:
        return describe_kinds()

    def collect_tests(self, paths: list[str] | None = None) -> list[str]:
        return collect_tests(self.repo, paths, config=self.config)

    # ---- experiments ----
    def _run(self, repo: Path, target: str, preceding: list[str], perturbations: list[dict],
             runs: int) -> ExperimentReport:
        spec = ExperimentSpec(target=target, preceding=preceding, runs=runs,
                              perturbations=[Perturbation(**p) for p in perturbations])
        return run_experiment(repo, spec, config=self.config)

    def run_experiment(self, target: str, preceding: list[str] | None = None,
                       perturbations: list[dict] | None = None, runs: int = 20) -> dict:
        return summarize(self._run(self.repo, target, preceding or [], perturbations or [], runs))

    def find_polluter(self, target: str, candidates: list[str], runs_per_probe: int = 3) -> dict:
        candidates = [c for c in candidates if c != target]

        def fails(prec: list[str]) -> tuple[int, int]:
            r = self._run(self.repo, target, prec, [], runs_per_probe)
            return r.failures, r.failures + r.passes

        s = find_polluter(fails, candidates)
        return {"polluters": s.polluters, "all_candidates_fail": s.all_candidates_fail,
                "probes": s.probes, "runs_used": s.runs_used}

    # ---- patches ----
    def verify_patch(self, target: str, diff: str, preceding: list[str] | None = None,
                     perturbations: list[dict] | None = None, runs: int = 50,
                     baseline_runs: int = 20) -> dict:
        """Apply the diff to a COPY of the repo, then run under the trigger and normally."""
        self.work_dir.mkdir(parents=True, exist_ok=True)
        copy = Path(tempfile.mkdtemp(prefix="patch_", dir=self.work_dir))
        try:
            shutil.copytree(self.repo, copy, ignore=COPY_IGNORE, dirs_exist_ok=True)
            try:
                changed = patching.apply(copy, diff)
            except patching.PatchError as e:
                return {"applied": False, "error": str(e), "runs_used": 0}
            trig = self._run(copy, target, preceding or [], perturbations or [], runs)
            base = self._run(copy, target, [], [], baseline_runs)
            return {"applied": True, "changed_files": changed,
                    "trigger": summarize(trig), "baseline": summarize(base),
                    "runs_used": trig.passes + trig.failures + base.passes + base.failures}
        finally:
            shutil.rmtree(copy, ignore_errors=True)

    def apply_patch(self, diff: str) -> dict:
        """Apply to the REAL repository. Idempotent: applying twice is a no-op."""
        if patching.is_applied(self.repo, diff):
            return {"applied": True, "already_applied": True, "changed_files": []}
        try:
            changed = patching.apply(self.repo, diff)
        except patching.PatchError as e:
            return {"applied": False, "error": str(e)}
        return {"applied": True, "already_applied": False, "changed_files": changed,
                "id": uuid.uuid4().hex[:8]}
