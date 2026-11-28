"""cihistory: JUnit XML -> per-test flake statistics."""

import pytest
from mcp import Client

from mcp_servers.cihistory.server import build_server
from mcp_servers.cihistory.store import CIError, CIStore, junit_nodeid, parse_junit

TARGET = "tests/order/test_cache_a_view.py::test_user_absent"


def junit(day: int, *, fail_target: bool, broken: bool = True) -> str:
    failure = ('<failure message="AssertionError: assert \'user\' not in {\'user\': \'admin\'}">'
               "trace</failure>") if fail_target else ""
    always = '<failure message="KeyError: 42">t</failure>' if broken else ""
    return (f'<testsuites><testsuite name="pytest" timestamp="2026-11-{day:02d}T10:00:00">'
            f'<testcase classname="tests.order.test_cache_a_view" name="test_user_absent" '
            f'time="0.02">{failure}</testcase>'
            f'<testcase classname="tests.unit.test_api.TestApi" name="test_get" time="0.5"/>'
            f'<testcase classname="tests.unit.test_db" name="test_broken" time="1.0">{always}'
            f'</testcase>'
            f'<testcase classname="tests.unit.test_db" name="test_skip" time="0">'
            f'<skipped message="later"/></testcase>'
            f"</testsuite></testsuites>")


@pytest.fixture
def inbox(tmp_path):
    box = tmp_path / "inbox"
    box.mkdir()
    for day, fail in enumerate([False, True, False, False, True, False], start=1):
        (box / f"run{day}.xml").write_text(junit(day, fail_target=fail))
    return box


def test_junit_names_become_pytest_node_ids():
    assert junit_nodeid("tests.order.test_a", "test_x") == "tests/order/test_a.py::test_x"
    assert junit_nodeid("tests.t.TestApi", "test_get") == "tests/t.py::TestApi::test_get"
    assert junit_nodeid("x", "test_y[1]", file="tests\\x.py") == "tests/x.py::test_y[1]"


def test_bad_xml_is_refused():
    with pytest.raises(CIError):
        parse_junit("<nope")
    with pytest.raises(CIError, match="no <testcase>"):
        parse_junit("<testsuite/>")


def test_flake_stats_with_wilson_interval_and_fingerprints(tmp_path, inbox):
    store = CIStore(tmp_path / "app.db")
    for f in sorted(inbox.iterdir()):
        store.ingest_junit(f)
    s = store.flake_stats(TARGET)
    assert (s["runs"], s["failures"], s["verdict"]) == (6, 2, "flaky")
    lo, hi = s["wilson_95"]
    assert lo < 2 / 6 < hi < 0.8
    assert s["fingerprints"][0]["count"] == 2 and "user" in s["fingerprints"][0]["example"]
    assert s["first_seen_flaky"].startswith("2026-11-02")

    assert store.flake_stats("tests/unit/test_db.py::test_broken")["verdict"] == "broken"
    assert store.flake_stats("tests/unit/test_api.py::TestApi::test_get")["verdict"] == "no_failures"
    assert store.flake_stats("tests/none.py::t")["known"] is False
    skip = store.flake_stats("tests/unit/test_db.py::test_skip")
    assert skip["runs"] == 0 and skip["skipped"] == 6

    ranked = store.rank_flaky(10)
    assert [r["nodeid"] for r in ranked] == [TARGET]  # broken / always-passing are not flaky


def test_ingesting_the_same_file_twice_is_a_no_op(tmp_path, inbox):
    store = CIStore(tmp_path / "app.db")
    first = store.ingest_junit(inbox / "run1.xml")
    again = store.ingest_junit(inbox / "run1.xml")
    assert first["rows"] == 4 and again == {"source_file": "run1.xml", "rows": 0,
                                            "already_ingested": True}
    assert len(store.history(TARGET)) == 1


async def test_server_confines_ingest_to_the_inbox(tmp_path, inbox):
    async with Client(build_server(tmp_path / "app.db", inbox)) as c:
        ok = await c.call_tool("ingest_junit", {"path": "run2.xml", "commit": "abc123"})
        assert ok.structured_content["outcomes"] == {"failed": 2, "passed": 1, "skipped": 1}
        bad = await c.call_tool("ingest_junit", {"path": "../app.db"})
        assert bad.is_error and "inbox" in bad.content[0].text

        hist = (await c.call_tool("get_test_history", {"nodeid": TARGET})).structured_content
        assert hist["runs"][0]["commit"] == "abc123"
        res = await c.read_resource(f"ci://tests/{TARGET}")
        assert '"failures": 1' in res.contents[0].text
