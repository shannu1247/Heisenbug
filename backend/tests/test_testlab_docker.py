"""Integration tests: the real engine, a real container, the real Flaky Zoo. Needs Docker."""

from pathlib import Path

import pytest

from mcp_servers.testlab.engine import ExperimentSpec, run_experiment
from mcp_servers.testlab.perturbations import Perturbation

docker = pytest.importorskip("docker")
ZOO = Path(__file__).resolve().parents[2] / "flaky_zoo"


def _docker_ok() -> bool:
    try:
        docker.from_env().ping()
        return True
    except Exception:  # noqa: BLE001 - any failure means "no Docker here"
        return False


pytestmark = [pytest.mark.docker,
              pytest.mark.skipif(not _docker_ok(), reason="Docker is not running")]


def test_polluter_first_makes_victim_fail():
    spec = ExperimentSpec(target="tests/order/test_config.py::test_default_not_debug", runs=2,
                          preceding=["tests/order/test_config.py::test_enable_debug"])
    r = run_experiment(ZOO, spec)
    assert (r.failures, r.errors) == (2, 0)
    assert len(r.fingerprints) == 1  # same failure both times


def test_frozen_clock_reaches_the_test():
    spec = ExperimentSpec(target="tests/time/test_clock.py::test_standard_price", runs=2,
                          perturbations=[Perturbation(kind="freeze_clock",
                                                      params={"at": "2026-03-14T12:00:00"})])
    assert run_experiment(ZOO, spec).failures == 2


def test_repeat_in_process_finds_leak_but_single_run_does_not():
    target = "tests/leak/test_leaks.py::test_checkout_connection"
    single = run_experiment(ZOO, ExperimentSpec(target=target, runs=1))
    repeated = run_experiment(ZOO, ExperimentSpec(
        target=target, runs=1,
        perturbations=[Perturbation(kind="repeat_in_process", params={"count": 5})]))
    assert single.passes == 1
    assert repeated.failures == 1 and "PoolExhausted" in (repeated.runs[0].message or "")


def test_missing_test_is_an_error_not_a_failure():
    r = run_experiment(ZOO, ExperimentSpec(target="tests/order/test_config.py::no_such_test", runs=1))
    assert (r.failures, r.errors) == (0, 1)


def test_sandbox_blocks_network():
    r = run_experiment(ZOO, ExperimentSpec(
        target="tests/external/test_network.py::test_resolve_api_host", runs=1))
    assert r.failures == 1


def test_progress_callback_is_called_once_per_run():
    seen = []
    run_experiment(ZOO, ExperimentSpec(target="tests/controls/test_stable.py::test_sorted_set", runs=3),
                   on_progress=lambda i, n, rec: seen.append((i, n, rec.outcome)))
    assert seen == [(1, 3, "passed"), (2, 3, "passed"), (3, 3, "passed")]
