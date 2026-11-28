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


# ---------------- EngineLab (Phase 10) ----------------

def test_collect_tests_inside_sandbox():
    from mcp_servers.testlab.lab import EngineLab

    ids = EngineLab(ZOO).collect_tests()
    assert "tests/order/test_cache_a_view.py::test_user_absent" in ids
    assert len(ids) >= 50


def test_find_polluter_by_halving():
    from mcp_servers.testlab.lab import EngineLab

    lab = EngineLab(ZOO)
    candidates = [t for t in lab.collect_tests(["tests/order"])
                  if t != "tests/order/test_cache_a_view.py::test_user_absent"]
    res = lab.find_polluter("tests/order/test_cache_a_view.py::test_user_absent", candidates,
                            runs_per_probe=2)
    assert res["polluters"] == ["tests/order/test_cache_b_login.py::test_login_sets_user"]
    assert len(res["probes"]) < len(candidates)


def test_verify_patch_on_a_copy_never_touches_the_repo():
    from mcp_servers.testlab.lab import EngineLab

    victim = ZOO / "tests/order/test_cache_a_view.py"
    before = victim.read_text()
    fix = ("--- a/tests/order/test_cache_a_view.py\n+++ b/tests/order/test_cache_a_view.py\n"
           "@@ -1,5 +1,6 @@\n from zoo import state\n \n \n def test_user_absent():\n"
           "+    state.CACHE.clear()\n     assert \"user\" not in state.CACHE\n")
    res = EngineLab(ZOO).verify_patch(
        "tests/order/test_cache_a_view.py::test_user_absent", fix,
        preceding=["tests/order/test_cache_b_login.py::test_login_sets_user"], runs=3,
        baseline_runs=2)
    assert res["applied"] and res["trigger"]["failures"] == 0 and res["trigger"]["passes"] == 3
    assert victim.read_text() == before  # the real repo is unchanged


# ---------------- testlab MCP server over the real engine (Phase 11) ----------------

async def test_mcp_run_experiment_streams_progress_and_keeps_the_report():
    from mcp import Client

    from mcp_servers.testlab.lab import EngineLab
    from mcp_servers.testlab.server import build_server

    progress = []

    async def on_progress(p, total, message):
        progress.append((p, total, message))

    async with Client(build_server(EngineLab(ZOO))) as c:
        res = await c.call_tool("run_experiment", {
            "target": "tests/order/test_cache_a_view.py::test_user_absent",
            "preceding": ["tests/order/test_cache_b_login.py::test_login_sets_user"], "runs": 3},
            progress_callback=on_progress)
        assert not res.is_error and res.structured_content["failures"] == 3
        assert [p[0] for p in progress] == [1, 2, 3] and progress[0][2] == "failed"
        run_id = res.structured_content["run_id"]
        full = (await c.read_resource(f"testlab://runs/{run_id}")).contents[0].text
        assert '"failures":3' in full.replace(" ", "")
        log = (await c.read_resource(f"testlab://runs/{run_id}/log")).contents[0].text
        assert "repetition 0 (failed)" in log
