"""Unit tests for testlab parts that do not need Docker."""

import pytest

from mcp_servers.testlab.engine import ExperimentSpec
from mcp_servers.testlab.fingerprint import exception_type, fingerprint
from mcp_servers.testlab.perturbations import (
    KINDS,
    Perturbation,
    PerturbationError,
    build_plan,
    describe_kinds,
)


def P(kind, **params):
    return Perturbation(kind=kind, params=params)


def test_every_kind_is_described_with_a_schema():
    described = describe_kinds()
    assert {d["kind"] for d in described} == set(KINDS)
    assert all(d["params_schema"]["type"] == "object" for d in described)
    assert [d["kind"] for d in described if d["needs_approval"]] == ["network"]


def test_seed_sweep_gives_one_value_per_run():
    plan = build_plan([P("hash_seed", seed=[1, 2, 3])])
    assert [plan.env_for_run(i)["PYTHONHASHSEED"] for i in range(4)] == ["1", "2", "3", "1"]


def test_combination_of_clock_and_timezone():
    plan = build_plan([P("freeze_clock", at="2026-03-10T12:00:00Z"), P("timezone", tz="Asia/Kolkata")])
    env = plan.env_for_run(0)
    assert env["TZ"] == "Asia/Kolkata" and env["HB_FREEZE_AT"].startswith("2026-03-10")


def test_unknown_kind_is_rejected():
    with pytest.raises(PerturbationError, match="unknown"):
        build_plan([P("make_it_pass")])


def test_bad_params_are_rejected():
    with pytest.raises(PerturbationError):
        build_plan([P("cpu_limit", cpus=99)])
    with pytest.raises(PerturbationError):
        build_plan([P("freeze_clock", at="yesterday")])


def test_two_perturbations_cannot_set_the_same_thing():
    with pytest.raises(PerturbationError, match="already set"):
        build_plan([P("random_seed", seed=1), P("random_seed", seed=2)])


def test_env_cannot_override_protected_variables():
    for key in ("PATH", "HB_ORDER", "PYTHONHASHSEED", "LD_PRELOAD"):
        with pytest.raises(PerturbationError):
            build_plan([P("env", set={key: "x"})])


def test_cwd_cannot_escape_repo():
    with pytest.raises(PerturbationError):
        build_plan([P("cwd", path="../../etc")])


@pytest.mark.parametrize("bad", ["/etc/passwd.py", "../x.py::t", "tests/x.txt", "x.py; rm -rf /"])
def test_bad_node_ids_are_rejected(bad):
    with pytest.raises(ValueError):
        ExperimentSpec(target=bad)


def test_fingerprint_ignores_changing_numbers():
    a = fingerprint("AssertionError: assert 0.731 <= 1.0", "/work/run3/tests/x.py")
    b = fingerprint("AssertionError: assert 1.094 <= 1.0", "/work/run7/tests/x.py")
    assert a == b


def test_fingerprint_separates_different_errors():
    assert fingerprint("AssertionError: assert 1 == 2", "x.py") != \
        fingerprint("zoo.resources.PoolExhausted: no free connections", "x.py")


def test_exception_type():
    assert exception_type("zoo.resources.PoolExhausted: no free") == "PoolExhausted"
    assert exception_type("assert 'user' not in {}") == "AssertionError"
