"""Heisenbug pytest plugin. Runs INSIDE the sandbox, loaded with `-p hb_plugin`.

It reads HB_* environment variables and changes how the tests run:

  HB_ORDER          JSON list of node ids/prefixes. Tests run in exactly this order.
  HB_RANDOM_SEED    int. random (and numpy, if already imported) is seeded before every test.
  HB_FREEZE_AT      ISO datetime. The clock starts at this moment (UTC if no timezone given).
  HB_FREEZE_TICK    "1" (default) lets the clock move forward from there; "0" stops it.
  HB_REPEAT         JSON {"target": nodeid, "count": n}. Repeat that test n times in ONE process.
  HB_RESULT_FILE    where to write one JSON line per test result.

Things that must be set before Python starts (PYTHONHASHSEED, TZ, COLUMNS, ...) are set
by the driver as normal environment variables, not here.
"""

from __future__ import annotations

import json
import os
import random
from datetime import UTC, datetime

import pytest

_config = None
_traveller = None


def pytest_configure(config):
    global _config
    _config = config


def _is_xdist_worker() -> bool:
    return _config is not None and hasattr(_config, "workerinput")


# ---------------- order ----------------

def pytest_collection_modifyitems(session, config, items):
    order = json.loads(os.environ.get("HB_ORDER", "[]"))
    if not order:
        return

    def rank(item) -> int:
        for i, prefix in enumerate(order):
            if item.nodeid == prefix or item.nodeid.startswith(prefix + "[") \
                    or item.nodeid.startswith(prefix.rstrip("/") + "/") \
                    or item.nodeid.startswith(prefix + "::"):
                return i
        return len(order)

    items.sort(key=rank)  # stable: keeps the normal order inside each group


# ---------------- repeat in one process ----------------

def _repeat_spec() -> dict | None:
    raw = os.environ.get("HB_REPEAT")
    return json.loads(raw) if raw else None


@pytest.fixture
def hb_repeat_index(request):
    return request.param


def pytest_generate_tests(metafunc):
    spec = _repeat_spec()
    if not spec:
        return
    nodeid = metafunc.definition.nodeid
    if nodeid == spec["target"] or nodeid.startswith(spec["target"] + "["):
        metafunc.fixturenames.append("hb_repeat_index")
        metafunc.parametrize("hb_repeat_index", range(int(spec["count"])), indirect=True)


# ---------------- random seed + clock ----------------

@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    global _traveller
    seed = os.environ.get("HB_RANDOM_SEED")
    if seed is not None:
        random.seed(int(seed))
        np = __import__("sys").modules.get("numpy")
        if np is not None:
            np.random.seed(int(seed))

    freeze_at = os.environ.get("HB_FREEZE_AT")
    if freeze_at and _traveller is None:
        import time_machine

        dest = datetime.fromisoformat(freeze_at)
        if dest.tzinfo is None:
            dest = dest.replace(tzinfo=UTC)
        tick = os.environ.get("HB_FREEZE_TICK", "1") == "1"
        # Pass a plain timestamp, NOT a datetime: time_machine switches the process timezone to
        # the datetime's tzinfo, which would silently cancel a TZ perturbation (found in Phase 8).
        _traveller = time_machine.travel(dest.timestamp(), tick=tick)
        _traveller.start()


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item, nextitem):
    global _traveller
    if _traveller is not None:
        _traveller.stop()
        _traveller = None


# ---------------- results ----------------

def _write(record: dict) -> None:
    path = os.environ.get("HB_RESULT_FILE")
    if not path or _is_xdist_worker():
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def _failure_info(report) -> dict:
    lr = report.longrepr
    crash = getattr(lr, "reprcrash", None)
    if crash is not None:
        return {"message": str(crash.message)[:2000], "path": str(crash.path), "lineno": crash.lineno}
    return {"message": str(lr)[-2000:], "path": None, "lineno": None}


def pytest_runtest_logreport(report):
    if report.when == "call":
        rec = {"nodeid": report.nodeid, "outcome": report.outcome}
    elif report.failed:  # failure in setup or teardown = error, not a test failure
        rec = {"nodeid": report.nodeid, "outcome": "error", "phase": report.when}
    elif report.when == "setup" and report.skipped:
        rec = {"nodeid": report.nodeid, "outcome": "skipped"}
    else:
        return
    if report.failed:
        rec.update(_failure_info(report))
    _write(rec)


def pytest_collectreport(report):
    if report.failed:
        _write({"nodeid": report.nodeid, "outcome": "collect_error", **_failure_info(report)})
