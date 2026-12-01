"""The changes ("perturbations") an experiment can apply to a test run.

Each kind has:
  - a JSON schema for its params (agents will see these through MCP: testlab.list_perturbations)
  - an `apply` function that edits a RunPlan (what the container will actually do)

Adding a new kind = add one entry to KINDS. Nothing else changes.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import jsonschema
from pydantic import BaseModel, Field

NODEID_RE = re.compile(r"^(?!/)(?!.*\.\.)[\w./\-]+\.py(::[\w\[\]\-.,:]+)*$")
SEED = {"oneOf": [{"type": "integer", "minimum": 0, "maximum": 4294967295},
                  {"type": "array", "minItems": 1, "maxItems": 500,
                   "items": {"type": "integer", "minimum": 0, "maximum": 4294967295}}]}
# Env vars an experiment may NOT set through the generic "env" kind.
PROTECTED_ENV = re.compile(r"^(HB_.*|PATH|PYTHONPATH|PYTHONHASHSEED|TZ|HOME|LD_.*)$")


class PerturbationError(ValueError):
    """Bad perturbation: unknown kind, invalid params, or a conflict with another one."""


class Perturbation(BaseModel):
    kind: str
    params: dict[str, Any] = Field(default_factory=dict)


@dataclass
class RunPlan:
    """Everything the engine needs to start the container. Built from the perturbations."""

    env: dict[str, str] = field(default_factory=dict)          # same for every run
    sweeps: dict[str, list[str]] = field(default_factory=dict)  # env var -> value per run
    pytest_args: list[str] = field(default_factory=list)
    concurrent: list[str] = field(default_factory=list)         # partners for parallel runs
    cpus: float | None = None
    network: bool = False
    cwd: str = ""
    repeat_count: int | None = None

    def set_env(self, key: str, value: str | list[str], source: str) -> None:
        if key in self.env or key in self.sweeps:
            raise PerturbationError(f"{source}: {key} is already set by another perturbation")
        if isinstance(value, list):
            self.sweeps[key] = value
        else:
            self.env[key] = value

    def env_for_run(self, index: int) -> dict[str, str]:
        env = dict(self.env)
        for key, values in self.sweeps.items():
            env[key] = values[index % len(values)]
        return env


def _seed_value(seed: int | list[int]) -> str | list[str]:
    return [str(s) for s in seed] if isinstance(seed, list) else str(seed)


def _freeze(plan: RunPlan, p: dict) -> None:
    # jsonschema skips "format": "date-time" unless an extra package is installed, so check here.
    try:
        datetime.fromisoformat(p["at"])
    except ValueError as e:
        raise PerturbationError(f"freeze_clock: 'at' is not an ISO datetime: {p['at']!r}") from e
    plan.set_env("HB_FREEZE_AT", p["at"], "freeze_clock")
    plan.env["HB_FREEZE_TICK"] = "1" if p.get("tick", True) else "0"


def _timezone(plan: RunPlan, p: dict) -> None:
    plan.set_env("TZ", p["tz"], "timezone")


def _random_seed(plan: RunPlan, p: dict) -> None:
    plan.set_env("HB_RANDOM_SEED", _seed_value(p["seed"]), "random_seed")


def _hash_seed(plan: RunPlan, p: dict) -> None:
    plan.set_env("PYTHONHASHSEED", _seed_value(p["seed"]), "hash_seed")


def _cpu_limit(plan: RunPlan, p: dict) -> None:
    plan.cpus = float(p["cpus"])


def _parallel(plan: RunPlan, p: dict) -> None:
    for n in p["with"]:
        if not NODEID_RE.match(n):
            raise PerturbationError(f"parallel: bad node id {n!r}")
    # Each partner runs in its own pytest process, started just BEFORE the target, so they are
    # guaranteed to overlap. (pytest-xdist did not guarantee overlap: 1-4 of 6 runs in Phase 8.)
    plan.concurrent += p["with"]


def _repeat(plan: RunPlan, p: dict) -> None:
    plan.repeat_count = int(p["count"])


def _env(plan: RunPlan, p: dict) -> None:
    for key, value in p["set"].items():
        if PROTECTED_ENV.match(key):
            raise PerturbationError(f"env: {key} cannot be set here (use its own perturbation)")
        plan.set_env(key, str(value), "env")


def _cwd(plan: RunPlan, p: dict) -> None:
    path = p["path"].strip("/")
    if ".." in path.split("/"):
        raise PerturbationError("cwd: path must stay inside the repository")
    plan.cwd = path


def _network(plan: RunPlan, p: dict) -> None:
    plan.network = bool(p["enabled"])


@dataclass(frozen=True)
class Kind:
    description: str
    schema: dict
    apply: Callable[[RunPlan, dict], None]
    needs_approval: bool = False


def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required,
            "additionalProperties": False}


KINDS: dict[str, Kind] = {
    "freeze_clock": Kind(
        "Start the clock at a given moment (ISO datetime, UTC if no offset). "
        "Finds bugs at midnight, month end, weekends, DST.",
        _obj({"at": {"type": "string", "format": "date-time"}, "tick": {"type": "boolean"}}, ["at"]),
        _freeze),
    "timezone": Kind(
        "Run with a different local timezone (IANA name, e.g. Asia/Kolkata).",
        _obj({"tz": {"type": "string", "pattern": r"^[A-Za-z_]+(/[A-Za-z0-9_+\-]+)*$"}}, ["tz"]),
        _timezone),
    "random_seed": Kind(
        "Seed Python's random module before each test. A list = a different seed per run (sweep).",
        _obj({"seed": SEED}, ["seed"]), _random_seed),
    "hash_seed": Kind(
        "Set PYTHONHASHSEED (changes set/dict order of strings). A list = a sweep.",
        _obj({"seed": SEED}, ["seed"]), _hash_seed),
    "cpu_limit": Kind(
        "Give the container less CPU (e.g. 0.2 = 20% of one core). Finds timing races.",
        _obj({"cpus": {"type": "number", "minimum": 0.05, "maximum": 4}}, ["cpus"]), _cpu_limit),
    "parallel": Kind(
        "Run the target at the same time as other tests, each in its own process. "
        "Finds shared files, ports and databases.",
        _obj({"with": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "string"}}},
             ["with"]),
        _parallel),
    "repeat_in_process": Kind(
        "Repeat the target many times inside ONE Python process. Finds leaks and self-pollution.",
        _obj({"count": {"type": "integer", "minimum": 2, "maximum": 50}}, ["count"]), _repeat),
    "env": Kind(
        "Set environment variables for the run. Not for TZ, PYTHONHASHSEED, PATH, HOME, "
        "PYTHONPATH, LD_* or HB_*: use the timezone / hash_seed kinds instead.",
        _obj({"set": {"type": "object", "additionalProperties": {"type": "string"},
                      "propertyNames": {"not": {"pattern": PROTECTED_ENV.pattern}},
                      "minProperties": 1, "maxProperties": 20}}, ["set"]),
        _env),
    "cwd": Kind(
        "Run pytest from a different folder inside the repository.",
        _obj({"path": {"type": "string", "maxLength": 200}}, ["path"]), _cwd),
    "network": Kind(
        "Allow internet access in the sandbox (off by default). Needs human approval.",
        _obj({"enabled": {"type": "boolean"}}, ["enabled"]), _network, needs_approval=True),
}


def describe_kinds() -> list[dict]:
    """What testlab.list_perturbations will return to agents."""
    return [{"kind": k, "description": v.description, "params_schema": v.schema,
             "needs_approval": v.needs_approval} for k, v in KINDS.items()]


def build_plan(perturbations: list[Perturbation]) -> RunPlan:
    plan = RunPlan()
    for p in perturbations:
        kind = KINDS.get(p.kind)
        if kind is None:
            raise PerturbationError(f"unknown perturbation kind {p.kind!r}; known: {sorted(KINDS)}")
        try:
            jsonschema.validate(p.params, kind.schema, format_checker=jsonschema.FormatChecker())
        except jsonschema.ValidationError as e:
            raise PerturbationError(f"{p.kind}: {e.message}") from e
        kind.apply(plan, p.params)
    return plan
