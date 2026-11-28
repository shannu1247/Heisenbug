"""codeintel: static analysis of the Flaky Zoo (no Docker, nothing from the zoo is executed)."""

import shutil
from pathlib import Path

import pytest
import yaml
from mcp import Client

from mcp_servers.codeintel import files
from mcp_servers.codeintel.context import Index, find_shared_state, get_test_context
from mcp_servers.codeintel.repo import Repo, RepoError
from mcp_servers.codeintel.scan import scan_nondeterminism
from mcp_servers.codeintel.server import build_server

ZOO = Path(__file__).resolve().parents[2] / "flaky_zoo"
CASES = yaml.safe_load((ZOO / "cases.yaml").read_text())["cases"]
REPO = Repo(ZOO)


def rules_in(path: str, function: str) -> set[str]:
    res = scan_nondeterminism(REPO, [path])
    return {f["rule"] for f in res["findings"] if f["function"] == function}


# ---------------------------------------------------------------- scan_nondeterminism

@pytest.mark.parametrize(("path", "function", "rule"), [
    ("src/zoo/clock.py", "greeting", "clock"),
    ("src/zoo/fmt.py", "format_epoch", "timezone"),
    ("src/zoo/fmt.py", "day_label", "timezone"),
    ("src/zoo/fmt.py", "banner", "env"),
    ("src/zoo/rand.py", "make_code", "random"),
    ("src/zoo/rand.py", "request_id", "random"),
    ("src/zoo/rand.py", "dedupe", "set_order"),
    ("src/zoo/state.py", "login", "global_mutation"),
    ("src/zoo/state.py", "Counter.__init__", "global_mutation"),
    ("src/zoo/state.py", "current_mode", "env"),
    ("src/zoo/net.py", "fetch_status", "network"),
    ("src/zoo/resources.py", "open_audit_log", "resource_leak"),
    ("tests/hashorder/test_sets.py", "test_first_tag_is_alpha", "set_order"),
    ("tests/hashorder/test_sets.py", "test_names_csv", "set_order"),
    ("tests/tz/test_timezone.py", "test_local_date_matches_utc_date", "timezone"),
    ("tests/timing/test_timing.py", "test_background_job_finishes", "sleep"),
    ("tests/timing/test_timing.py", "test_background_job_finishes", "thread"),
    ("tests/timing/test_timing.py", "test_render_is_fast", "timing"),
    ("tests/parallel/test_export_a.py", "test_bind_metrics_port_a", "shared_resource"),
    ("tests/parallel/test_export_a.py", "test_create_schema_a", "shared_resource"),
    ("tests/environment/test_env.py", "test_loads_sample_file", "relative_path"),
    ("tests/order/test_mode_switch.py", "test_switch_to_prod", "env_write"),
    ("tests/order/test_config.py", "test_enable_debug", "global_mutation"),
])
def test_scanner_finds_the_planted_cause(path, function, rule):
    assert rule in rules_in(path, function)


@pytest.mark.parametrize("function", [
    "test_seeded_random_is_repeatable", "test_sorted_set", "test_weekend_with_injected_date",
    "test_epoch_in_explicit_utc", "test_write_in_tmp_path", "test_pool_acquire_release",
    "test_thread_joined_properly"])
def test_correct_control_tests_raise_no_clues(function):
    assert rules_in("tests/controls/test_stable.py", function) == set()


def test_findings_carry_a_root_cause_category():
    res = scan_nondeterminism(REPO, ["src/zoo/fmt.py"])
    assert {f["category"] for f in res["findings"]} == {"TIMEZONE_LOCALE", "ENVIRONMENT"}
    assert res["counts"]["timezone"] == 2 and res["errors"] == []


# ---------------------------------------------------------------- find_shared_state

ORDER_CASES = [c for c in CASES if c["category"] == "ORDER_POLLUTION"]


@pytest.mark.parametrize("case", ORDER_CASES, ids=[c["id"] for c in ORDER_CASES])
def test_shared_state_names_the_real_polluter(case):
    res = find_shared_state(REPO, case["nodeid"], Index(REPO))
    writers = [w for e in res["shared"] for w in e["written_by"] if not w["restored"]]
    assert case["polluter"] in [w["test"] for w in writers]


def test_a_writer_that_cleans_up_is_marked_restored():
    res = find_shared_state(REPO, "tests/order/test_cache_a_view.py::test_user_absent")
    by_test = {w["test"].split("::")[1]: w for w in res["shared"][0]["written_by"]}
    assert by_test["test_login_sets_user"]["restored"] is False
    assert by_test["test_cache_with_cleanup"]["restored"] is True  # its fixture clears CACHE
    assert "via zoo.state.login()" in by_test["test_login_sets_user"]["how"]


def test_a_test_without_shared_state_says_so():
    res = find_shared_state(REPO, "tests/tz/test_timezone.py::test_format_epoch_zero")
    assert res["shared"] == [] and "No other test" in res["summary"]


# ---------------------------------------------------------------- get_test_context

def test_context_includes_called_code_and_clues():
    ctx = get_test_context(REPO, "tests/tz/test_timezone.py::test_format_epoch_zero")
    assert ctx["repo_imports"] == {"fmt": "zoo.fmt"}
    assert ctx["calls"][0]["function"] == "zoo.fmt.format_epoch"
    assert "time.localtime(ts)" in ctx["calls"][0]["source"]
    assert any("[TIMEZONE_LOCALE/timezone]" in c for c in ctx["clues"])


def test_context_resolves_fixtures_through_the_conftest_chain(tmp_path):
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture(autouse=True)\ndef env_guard():\n    yield\n\n"
        "@pytest.fixture\ndef db():\n    return {}\n")
    (tmp_path / "tests" / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef user(db):\n    db['u'] = 1\n    return 'u'\n")
    (tmp_path / "tests" / "unit" / "test_x.py").write_text(
        "def test_it(user, tmp_path, mystery):\n    assert user\n")
    ctx = get_test_context(Repo(tmp_path), "tests/unit/test_x.py::test_it")
    fx = {f["name"]: f for f in ctx["fixtures"]}
    assert fx["user"]["defined_at"] == "tests/conftest.py:4"
    assert fx["db"]["defined_at"] == "conftest.py:8"           # a fixture's own fixture
    assert fx["tmp_path"] == {"name": "tmp_path", "builtin": True}
    assert fx["mystery"] == {"name": "mystery", "unresolved": True}
    assert fx["env_guard"]["autouse"] is True                   # applies without being named


def test_unknown_test_is_a_clear_error():
    with pytest.raises(RepoError, match="not found"):
        get_test_context(REPO, "tests/order/test_mode.py::test_nope")
    with pytest.raises(RepoError, match="node id"):
        get_test_context(REPO, "test_mode")


# ---------------------------------------------------------------- confinement and bounds

@pytest.mark.parametrize("bad", ["../pyproject.toml", "/etc/passwd", "C:/Windows/win.ini",
                                 "src/../../README.md", ".git/config", "venv/x.py"])
def test_paths_outside_the_repo_are_refused(bad):
    with pytest.raises(RepoError):
        files.read_source(REPO, bad)


def test_read_source_is_bounded_and_numbered():
    r = files.read_source(REPO, "src/zoo/state.py", 9, 10)
    assert r["text"].splitlines()[0].strip().startswith("9  def login")
    big = files.read_source(REPO, "src/zoo/state.py", 1, 10_000)
    assert big["end"] == big["total_lines"] <= files.MAX_READ_LINES


def test_search_code_caps_results():
    r = files.search_code(REPO, r"\S", "tests/*")  # every non-empty line
    assert r["truncated"] is True and len(r["matches"]) == files.MAX_MATCHES
    with pytest.raises(RepoError, match="invalid regex"):
        files.search_code(REPO, "(")


# ---------------------------------------------------------------- the MCP server

FIX = ("--- a/tests/order/test_cache_a_view.py\n+++ b/tests/order/test_cache_a_view.py\n"
       "@@ -1,5 +1,6 @@\n from zoo import state\n \n \n def test_user_absent():\n"
       "+    state.CACHE.clear()\n     assert \"user\" not in state.CACHE\n")


async def test_server_apply_patch_needs_approval_and_is_idempotent(tmp_path):
    repo = tmp_path / "zoo"
    shutil.copytree(ZOO, repo, ignore=shutil.ignore_patterns("__pycache__"))
    async with Client(build_server(repo)) as c:
        refused = await c.call_tool("apply_patch", {"diff": FIX})
        assert refused.is_error and "approval" in refused.content[0].text
        assert "CACHE.clear" not in (repo / "tests/order/test_cache_a_view.py").read_text()

        first = await c.call_tool("apply_patch", {"diff": FIX, "approved": True})
        again = await c.call_tool("apply_patch", {"diff": FIX, "approved": True})
        assert first.structured_content["changed_files"] == ["tests/order/test_cache_a_view.py"]
        assert again.structured_content["already_applied"] is True

        # the analysis sees the new code (the cached index was dropped)
        shared = await c.call_tool("find_shared_state",
                                   {"nodeid": "tests/order/test_cache_a_view.py::test_user_absent"})
        assert not shared.is_error


async def test_server_tools_resources_and_prompts():
    async with Client(build_server(ZOO)) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        assert set(tools) == {"get_test_context", "scan_nondeterminism", "find_shared_state",
                              "read_source", "search_code", "log_for_path", "apply_patch"}
        assert tools["read_source"].annotations.read_only_hint is True
        assert tools["apply_patch"].annotations.destructive_hint is True

        bad = await c.call_tool("read_source", {"path": "../pyproject.toml"})
        assert bad.is_error and "escapes the repository" in bad.content[0].text

        text = (await c.read_resource("repo://file/src/zoo/state.py")).contents[0].text
        assert text.startswith('"""Global state')
        prompt = await c.get_prompt("fix_for_category", {"category": "hash_order"})
        assert "Sort before comparing" in prompt.messages[0].content.text
