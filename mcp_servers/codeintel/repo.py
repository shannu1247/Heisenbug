"""A repository on disk, seen safely: every path is confined to the repository root.

This is the server-side line of defence. The MCP hub also checks permissions, but a server
must never trust its client: `../../etc/passwd` is refused HERE, whatever the caller is.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules",
             ".mypy_cache", ".ruff_cache", "build", "dist", ".tox", ".eggs"}
MAX_FILE_BYTES = 1_000_000


class RepoError(ValueError):
    """A request the repository refuses (path outside the root, missing file, ...)."""


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        if not self.root.is_dir():
            raise RepoError(f"repository not found: {self.root}")
        self._ast: dict[str, tuple[float, ast.Module]] = {}

    # ---- paths ----
    def resolve(self, rel: str) -> Path:
        rel = rel.replace("\\", "/").strip()
        if not rel or rel.startswith("/") or (len(rel) > 1 and rel[1] == ":"):
            raise RepoError(f"path must be relative to the repository root: {rel!r}")
        p = (self.root / rel).resolve()
        try:
            p.relative_to(self.root)
        except ValueError:
            raise RepoError(f"path escapes the repository: {rel!r}") from None
        if any(part in SKIP_DIRS for part in p.relative_to(self.root).parts):
            raise RepoError(f"path is in an ignored folder: {rel!r}")
        return p

    def rel(self, p: Path) -> str:
        return p.resolve().relative_to(self.root).as_posix()

    def files(self, under: str | None = None, suffix: str | None = None) -> Iterator[Path]:
        base = self.resolve(under) if under else self.root
        if base.is_file():
            yield base
            return
        for p in sorted(base.rglob("*")):
            if not p.is_file() or any(part in SKIP_DIRS for part in p.relative_to(self.root).parts):
                continue
            if suffix and p.suffix != suffix:
                continue
            yield p

    def py_files(self, under: str | None = None) -> Iterator[Path]:
        return self.files(under, ".py")

    # ---- content ----
    def read(self, rel: str) -> str:
        p = self.resolve(rel)
        if not p.is_file():
            raise RepoError(f"file not found: {rel!r}")
        if p.stat().st_size > MAX_FILE_BYTES:
            raise RepoError(f"file too large to read: {rel!r}")
        return p.read_text(encoding="utf-8", errors="replace")

    def parse(self, rel: str) -> ast.Module:
        p = self.resolve(rel)
        mtime = p.stat().st_mtime
        hit = self._ast.get(rel)
        if hit and hit[0] == mtime:
            return hit[1]
        try:
            tree = ast.parse(self.read(rel), filename=rel)
        except SyntaxError as e:
            raise RepoError(f"cannot parse {rel}: {e.msg} (line {e.lineno})") from e
        self._ast[rel] = (mtime, tree)
        return tree

    def module_file(self, dotted: str) -> str | None:
        """'zoo.state' -> 'src/zoo/state.py' (tries the root, src/ and the root's folders)."""
        tail = dotted.replace(".", "/")
        bases = [self.root, self.root / "src"]
        bases += [d for d in sorted(self.root.iterdir()) if d.is_dir() and d.name not in SKIP_DIRS]
        for base in bases:
            for cand in (base / f"{tail}.py", base / tail / "__init__.py"):
                if cand.is_file():
                    return self.rel(cand)
        return None


def split_nodeid(nodeid: str) -> tuple[str, list[str]]:
    """'tests/a.py::TestX::test_y[1]' -> ('tests/a.py', ['TestX', 'test_y'])."""
    parts = nodeid.split("::")
    if len(parts) < 2 or not parts[0].endswith(".py"):
        raise RepoError(f"not a pytest node id: {nodeid!r} (expected 'path/test_x.py::test_name')")
    names = [p.split("[", 1)[0] for p in parts[1:]]
    return parts[0], names


def find_def(tree: ast.Module, names: list[str]) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    body: list[ast.stmt] = tree.body
    node: ast.AST | None = None
    for name in names:
        node = next((n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                                                       ast.ClassDef)) and n.name == name), None)
        if node is None:
            return None
        body = node.body if isinstance(node, ast.ClassDef) else []
    return node if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else None


def numbered(text: str, start: int = 1) -> str:
    return "\n".join(f"{i:>5}  {line}" for i, line in enumerate(text.splitlines(), start))
