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
