"""Resolve names in Python source to what they really are.

`from datetime import datetime as dt; dt.now()`  ->  "datetime.datetime.now"
`import numpy as np; np.random.rand()`             ->  "numpy.random.rand"

Static analysis only: the repository's code is NEVER imported or run on the host.
"""

from __future__ import annotations

import ast


def import_aliases(tree: ast.Module, module_name: str | None = None) -> dict[str, str]:
    """Local name -> fully qualified name, from the module's imports (any nesting level)."""
    out: dict[str, str] = {}
    pkg = module_name.rsplit(".", 1)[0] if module_name and "." in module_name else ""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    out[a.asname] = a.name
                else:
                    top = a.name.split(".")[0]
                    out[top] = top
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:  # relative import: resolve against our package
                parts = pkg.split(".") if pkg else []
                parts = parts[: len(parts) - (node.level - 1)] if node.level > 1 else parts
                base = ".".join([*parts, base] if base else parts)
            for a in node.names:
                if a.name != "*":
                    out[a.asname or a.name] = f"{base}.{a.name}" if base else a.name
    return out


def dotted(node: ast.AST) -> str | None:
    """`a.b.c` -> 'a.b.c' for Name/Attribute chains, else None."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def qualify(node: ast.AST, aliases: dict[str, str]) -> str | None:
    """Like `dotted`, with the first part replaced by what it was imported as."""
    d = dotted(node)
    if d is None:
        return None
    head, _, rest = d.partition(".")
    if head in aliases:
        return aliases[head] + ("." + rest if rest else "")
    return d


def module_globals(tree: ast.Module) -> dict[str, int]:
    """Names assigned at module level (plus classes and functions) -> line."""
    out: dict[str, int] = {}
    for node in tree.body:
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            out[node.name] = node.lineno
        for t in targets:
            for n in ast.walk(t):
                if isinstance(n, ast.Name):
                    out.setdefault(n.id, node.lineno)
    return out


def class_attributes(tree: ast.Module) -> dict[str, int]:
    """'Counter.instances' -> line, for plain class-level assignments."""
    out: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for st in node.body:
                tgt = st.targets if isinstance(st, ast.Assign) else \
                    [st.target] if isinstance(st, ast.AnnAssign) else []
                for t in tgt:
                    if isinstance(t, ast.Name):
                        out[f"{node.name}.{t.id}"] = st.lineno
    return out


def functions(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """'f' and 'Class.method' -> def node."""
    out: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out[node.name] = node
        elif isinstance(node, ast.ClassDef):
            for st in node.body:
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out[f"{node.name}.{st.name}"] = st
    return out


def is_fixture(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for d in fn.decorator_list:
        target = d.func if isinstance(d, ast.Call) else d
        name = dotted(target) or ""
        if name.endswith("fixture"):
            return True
    return False
