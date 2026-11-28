"""testlab engine: runs one experiment in a fresh, locked-down Docker container.

    spec (what to run)  ->  RunPlan (perturbations)  ->  container  ->  ExperimentReport

The MCP server (Phase 11) is a thin wrapper around `run_experiment`.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import docker
from docker.types import Mount
from pydantic import BaseModel, Field, field_validator

from .fingerprint import fingerprint
from .perturbations import NODEID_RE, Perturbation, PerturbationError, build_plan

Outcome = Literal["passed", "failed", "error", "skipped"]


@dataclass(frozen=True)
class SandboxConfig:
    image: str = "heisenbug-sandbox:py3.12"
    cpus: float = 2.0
    memory: str = "1g"
    pids_limit: int = 256

    @classmethod
    def from_env(cls) -> SandboxConfig:
        return cls(image=os.environ.get("HB_SANDBOX_IMAGE", cls.image),
                   cpus=float(os.environ.get("HB_SANDBOX_CPUS", cls.cpus)),
                   memory=os.environ.get("HB_SANDBOX_MEMORY", cls.memory))


class ExperimentSpec(BaseModel):
    target: str
    preceding: list[str] = Field(default_factory=list, max_length=200)
    perturbations: list[Perturbation] = Field(default_factory=list, max_length=6)
    runs: int = Field(30, ge=1, le=500)
    run_timeout_s: int = Field(120, ge=5, le=900)

    @field_validator("target")
    @classmethod
    def _check_target(cls, v: str) -> str:
        if not NODEID_RE.match(v):
            raise ValueError(f"not a valid pytest node id: {v!r}")
        return v

    @field_validator("preceding")
    @classmethod
    def _check_preceding(cls, v: list[str]) -> list[str]:
        for n in v:
            if not NODEID_RE.match(n):
                raise ValueError(f"not a valid pytest node id: {n!r}")
        return v


class RunRecord(BaseModel):
    run: int
    outcome: Outcome
    duration_s: float
    env: dict[str, str] = Field(default_factory=dict)
    message: str | None = None
    fingerprint: str | None = None
    log_tail: str | None = None


class ExperimentReport(BaseModel):
    run_id: str
    spec: ExperimentSpec
    passes: int
    failures: int
    errors: int       # could not tell (crash, timeout, collection error). NEVER counted as failures.
    skipped: int
    fingerprints: dict[str, int]
    runs: list[RunRecord]
    duration_s: float
    image_id: str
    cpus: float
    network: bool

    @property
    def counted_runs(self) -> int:
        return self.passes + self.failures


ProgressFn = Callable[[int, int, RunRecord], None]


def _to_record(raw: dict, target: str) -> RunRecord:
    rec = RunRecord(run=raw["run"], outcome=raw["outcome"], duration_s=raw["duration_s"],
                    env=raw.get("env", {}), log_tail=raw.get("log_tail"))
    if rec.outcome == "failed":
        mine = [r for r in raw["results"] if r["outcome"] == "failed"
                and (r["nodeid"] == target or r["nodeid"].startswith(target + "["))]
        if mine:
            rec.message = mine[0].get("message", "")[:1000]
            rec.fingerprint = fingerprint(rec.message, mine[0].get("path"))
    return rec


def run_experiment(repo: Path, spec: ExperimentSpec, *, config: SandboxConfig | None = None,
                   on_progress: ProgressFn | None = None,
                   docker_client: docker.DockerClient | None = None) -> ExperimentReport:
    """Run `spec.runs` repetitions of the target inside one new container. Blocking."""
    config = config or SandboxConfig.from_env()
    repo = repo.resolve()
    if not repo.is_dir():
        raise FileNotFoundError(f"repository not found: {repo}")
    plan = build_plan(spec.perturbations)  # raises PerturbationError on bad input

    nodeids = [*spec.preceding, spec.target]
    env = {}
    if spec.preceding:
        env["HB_ORDER"] = json.dumps([*spec.preceding, spec.target])
    if plan.repeat_count:
        env["HB_REPEAT"] = json.dumps({"target": spec.target, "count": plan.repeat_count})
    driver_spec = {
        "target": spec.target,
        "nodeids": nodeids,
        "concurrent": plan.concurrent,
        "runs": [{"env": {**env, **plan.env_for_run(i)}} for i in range(spec.runs)],
        "pytest_args": plan.pytest_args,
        "cwd": plan.cwd,
        "run_timeout_s": spec.run_timeout_s,
    }

    client = docker_client or docker.from_env()
    run_id = "run_" + uuid.uuid4().hex[:10]
    cpus = plan.cpus or config.cpus
    t0 = time.monotonic()
    records: list[RunRecord] = []

    def on_line(raw: dict) -> None:
        if "run" not in raw:
            return
        rec = _to_record(raw, spec.target)
        records.append(rec)
        if on_progress:
            on_progress(len(records), spec.runs, rec)

    _run_container(client, config, repo, driver_spec, run_id=run_id, cpus=cpus,
                   network=plan.network, timeout_s=spec.runs * spec.run_timeout_s + 60,
                   on_line=on_line)

    # Repetitions that never reported (container killed) count as errors.
    for i in range(len(records), spec.runs):
        records.append(RunRecord(run=i, outcome="error", duration_s=0.0,
                                 log_tail="no result: container stopped (timeout or crash)"))

    counts = Counter(r.outcome for r in records)
    return ExperimentReport(
        run_id=run_id, spec=spec,
        passes=counts["passed"], failures=counts["failed"],
        errors=counts["error"], skipped=counts["skipped"],
        fingerprints=dict(Counter(r.fingerprint for r in records if r.fingerprint)),
        runs=records, duration_s=round(time.monotonic() - t0, 2),
        image_id=client.images.get(config.image).id, cpus=cpus, network=plan.network,
    )


def _run_container(client: docker.DockerClient, config: SandboxConfig, repo: Path, driver_spec: dict,
                   *, run_id: str, cpus: float, network: bool, timeout_s: float,
                   on_line: Callable[[dict], None]) -> None:
    """Start one locked-down container, feed every `HB:` line to `on_line`, always clean up."""
    container = client.containers.run(
        config.image,
        environment={"HB_SPEC": json.dumps(driver_spec)},
        mounts=[Mount(target="/src", source=str(repo), type="bind", read_only=True)],
        network_mode="bridge" if network else "none",
        mem_limit=config.memory,
        nano_cpus=int(cpus * 1e9),
        pids_limit=config.pids_limit,
        cap_drop=["ALL"],
        security_opt=["no-new-privileges"],
        labels={"app": "heisenbug", "run_id": run_id},
        detach=True,
    )
    killer = threading.Timer(timeout_s, lambda: container.kill())  # hard stop, even if hung
    killer.start()
    buffer = b""
    try:
        for chunk in container.logs(stream=True, follow=True):
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                text = line.decode("utf-8", "replace")
                if text.startswith("HB:"):
                    raw = json.loads(text[3:])
                    if not raw.get("done"):
                        on_line(raw)
        container.wait(timeout=30)
    finally:
        killer.cancel()
        container.remove(force=True)


def collect_tests(repo: Path, paths: list[str] | None = None, *,
                  config: SandboxConfig | None = None,
                  docker_client: docker.DockerClient | None = None) -> list[str]:
    """`pytest --collect-only` inside the sandbox (collecting imports the repo's code)."""
    config = config or SandboxConfig.from_env()
    repo = repo.resolve()
    for p in paths or []:
        if p.startswith("/") or ".." in p.split("/"):
            raise ValueError(f"path must stay inside the repository: {p!r}")
    found: dict = {}
    _run_container(docker_client or docker.from_env(), config, repo,
                   {"mode": "collect", "paths": paths or []},
                   run_id="collect_" + uuid.uuid4().hex[:8], cpus=config.cpus, network=False,
                   timeout_s=360, on_line=found.update)
    if "collected" not in found:
        raise RuntimeError("test collection produced no result")
    if not found["collected"]:
        raise RuntimeError("no tests collected: " + found.get("log_tail", "")[-500:])
    return found["collected"]


__all__ = ["ExperimentReport", "ExperimentSpec", "PerturbationError", "RunRecord",
           "SandboxConfig", "collect_tests", "run_experiment"]
