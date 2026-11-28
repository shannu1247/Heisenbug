import pytest

from mcp_servers.testlab import patching
from mcp_servers.testlab.polluter import find_polluter

DIFF = """--- a/pkg/mod.py
+++ b/pkg/mod.py
@@ -1,3 +1,4 @@
 CACHE = {}
+
 def login(u):
     CACHE["user"] = u
"""


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text('CACHE = {}\ndef login(u):\n    CACHE["user"] = u\n')
    return tmp_path


def test_apply_and_detect_applied(repo):
    assert not patching.is_applied(repo, DIFF)
    assert patching.apply(repo, DIFF) == ["pkg/mod.py"]
    assert (repo / "pkg/mod.py").read_text().splitlines()[1] == ""
    assert patching.is_applied(repo, DIFF)


def test_mismatch_changes_nothing(repo):
    bad = DIFF.replace(' CACHE = {}', ' CACHE = []')
    before = (repo / "pkg/mod.py").read_text()
    with pytest.raises(patching.PatchError):
        patching.apply(repo, bad)
    assert (repo / "pkg/mod.py").read_text() == before


def test_new_file(repo):
    diff = "--- /dev/null\n+++ b/tests/conftest.py\n@@ -0,0 +1,2 @@\n+import pytest\n+X = 1\n"
    patching.apply(repo, diff)
    assert (repo / "tests/conftest.py").read_text() == "import pytest\nX = 1\n"


@pytest.mark.parametrize("path", ["../outside.py", "/etc/passwd", "C:/x.py"])
def test_unsafe_paths_rejected(repo, path):
    diff = f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-a\n+b\n"
    with pytest.raises(patching.PatchError):
        patching.apply(repo, diff)


def test_dry_run_writes_nothing(repo):
    before = (repo / "pkg/mod.py").read_text()
    patching.apply(repo, DIFF, dry_run=True)
    assert (repo / "pkg/mod.py").read_text() == before



def test_bare_hunk_header_is_placed_by_unique_context(repo):
    """LLMs often write '@@' without line numbers."""
    diff = ("--- a/pkg/mod.py\n+++ b/pkg/mod.py\n@@\n def login(u):\n"
            "-    CACHE[\"user\"] = u\n+    CACHE[\"user\"] = u.strip()\n")
    assert patching.apply(repo, diff) == ["pkg/mod.py"]
    assert "u.strip()" in (repo / "pkg" / "mod.py").read_text()
    assert patching.is_applied(repo, diff)


def test_bare_hunk_with_ambiguous_context_is_refused(repo):
    (repo / "pkg" / "twice.py").write_text("x = 1\nx = 1\n")
    diff = "--- a/pkg/twice.py\n+++ b/pkg/twice.py\n@@\n-x = 1\n+x = 2\n"
    with pytest.raises(patching.PatchError, match="matches 2 places"):
        patching.apply(repo, diff)
    add_only = "--- a/pkg/mod.py\n+++ b/pkg/mod.py\n@@\n+import os\n"
    with pytest.raises(patching.PatchError, match="needs line numbers"):
        patching.apply(repo, add_only)


def test_new_file_written_with_a_slash_b_headers(repo):
    diff = "--- a/tests/conftest.py\n+++ b/tests/conftest.py\n@@\n+import pytest\n+X = 1\n"
    assert patching.apply(repo, diff) == ["tests/conftest.py"]
    assert (repo / "tests" / "conftest.py").read_text() == "import pytest\nX = 1\n"


def test_polluter_search_finds_single_polluter_quickly():
    candidates = [f"t{i}" for i in range(40)]

    def fails(prec):
        return (3, 3) if "t27" in prec else (0, 3)

    s = find_polluter(fails, candidates)
    assert s.polluters == ["t27"] and s.all_candidates_fail
    assert len(s.probes) <= 1 + 2 * 6  # far fewer than 40 probes


def test_polluter_search_no_polluter():
    s = find_polluter(lambda prec: (0, 3), ["a", "b", "c"])
    assert s.polluters == [] and not s.all_candidates_fail and len(s.probes) == 1


def test_polluter_search_needs_two_tests():
    def fails(prec):  # fails only when BOTH a and d ran first
        return (3, 3) if {"a", "d"} <= set(prec) else (0, 3)

    s = find_polluter(fails, ["a", "b", "c", "d"])
    assert set(s.polluters) == {"a", "b", "c", "d"}  # honest: could not split further
