"""get_test_context and find_shared_state: what a test uses, and who else touches it.

State keys look like:  "zoo.state.CACHE", "zoo.state.Counter.instances", "env:ZOO_MODE".
Effects are followed through calls into the repository's own functions (a few levels deep),
so `state.login("admin")` counts as a write to "zoo.state.CACHE".
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .names import class_attributes, functions, import_aliases, is_fixture, module_globals, qualify
from .repo import Repo, RepoError, find_def, split_nodeid
from .scan import MUTATORS, scan_source

BUILTIN_FIXTURES = {"tmp_path", "tmp_path_factory", "tmpdir", "tmpdir_factory", "monkeypatch",
                    "capsys", "capsysbinary", "capfd", "capfdbinary", "caplog", "request",
                    "recwarn", "pytestconfig", "record_property", "cache", "doctest_namespace"}
RESETTERS = {"clear", "pop", "popitem", "remove", "discard"}
MAX_DEPTH = 3
SRC_LINES = 40


@dataclass
class Module:
    name: str
    rel: str
    tree: ast.Module
    aliases: dict[str, str]
    variables: dict[str, int]  # module-level data (not functions/classes)
    class_attrs: dict[str, int]
    funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef]
    classes: set[str]


@dataclass
class Effects:
    reads: dict[str, str] = field(default_factory=dict)   # key -> where/how
    writes: dict[str, str] = field(default_factory=dict)
    resets: set[str] = field(default_factory=set)         # keys cleared/restored
    calls: list[tuple[str, str]] = field(default_factory=list)  # (qualname, "file:line")


def module_name_for(rel: str) -> str:
    p = PurePosixPath(rel)
    parts = list(p.with_suffix("").parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


class Index:
    def __init__(self, repo: Repo) -> None:
        self.repo = repo
        self._mods: dict[str, Module | None] = {}
        self._fx: dict[tuple[str, str, int], Effects] = {}

    # ---- modules ----
    def module_by_file(self, rel: str) -> Module:
        name = module_name_for(rel)
        mod = self._mods.get(name)
        if mod is None or mod.rel != rel:
            tree = self.repo.parse(rel)
            funcs = functions(tree)
            classes = {n.name for n in tree.body if isinstance(n, ast.ClassDef)}
            variables = {k: v for k, v in module_globals(tree).items()
                         if k not in funcs and k not in classes}
            mod = Module(name, rel, tree, import_aliases(tree, name), variables,
                         class_attributes(tree), funcs, classes)
            self._mods[name] = mod
        return mod

    def module(self, dotted: str) -> Module | None:
        if dotted in self._mods:
            return self._mods[dotted]
        rel = self.repo.module_file(dotted)
        mod = self.module_by_file(rel) if rel else None
        self._mods[dotted] = mod
        return mod

    def split(self, qual: str) -> tuple[Module, str] | None:
        """'zoo.state.Counter.instances' -> (module zoo.state, 'Counter.instances')."""
        parts = qual.split(".")
        for i in range(len(parts) - 1, 0, -1):
            mod = self.module(".".join(parts[:i]))
            if mod is not None:
                return mod, ".".join(parts[i:])
        return None

    # ---- state keys ----
    def state_key(self, node: ast.AST, mod: Module) -> str | None:
        if isinstance(node, ast.Name) and node.id in mod.variables and node.id not in mod.aliases:
            return f"{mod.name}.{node.id}"
        if isinstance(node, ast.Attribute):
            local = _dotted(node)  # e.g. "state.CACHE" or "Counter.instances"
            if not local:
                return None
            if local in mod.class_attrs:
                return f"{mod.name}.{local}"
            if local.split(".")[0] in mod.aliases:  # starts with an imported name
                hit = self.split(qualify(node, mod.aliases) or "")
                if hit:
                    other, rest = hit
                    if rest in other.variables or rest in other.class_attrs:
                        return f"{other.name}.{rest}"
        return None

    def in_repo(self, qual: str) -> bool:
        return self.module(qual) is not None or self.split(qual + ".x") is not None

    # ---- effects ----
    def effects(self, mod: Module, fn: ast.FunctionDef | ast.AsyncFunctionDef,
                depth: int = 0) -> Effects:
        memo = (mod.rel, fn.name, fn.lineno)
        if memo in self._fx:
            return self._fx[memo]
        fx = Effects()
        self._fx[memo] = fx  # breaks recursion cycles
        declared = {n for st in ast.walk(fn) if isinstance(st, ast.Global) for n in st.names}
        written_nodes: set[int] = set()

        def where(node: ast.AST) -> str:
            return f"{mod.rel}:{getattr(node, 'lineno', fn.lineno)}"

        for n in ast.walk(fn):
            # --- writes through assignment ---
            targets: list[ast.AST] = []
            if isinstance(n, (ast.Assign, ast.Delete)):
                targets = list(n.targets)
            elif isinstance(n, (ast.AugAssign, ast.AnnAssign)):
                targets = [n.target]
            for t in targets:
                base = t.value if isinstance(t, ast.Subscript) else t
                if isinstance(t, ast.Subscript) and qualify(t.value, mod.aliases) == "os.environ":
                    key = _env_key(t.slice)
                    if key:
                        fx.writes.setdefault(key, f"sets it at {where(t)}")
                    continue
                if isinstance(t, ast.Name) and t.id in declared:
                    fx.writes.setdefault(f"{mod.name}.{t.id}", f"rebinds it at {where(t)}")
                    continue
                key = self.state_key(base, mod)
                if key:
                    written_nodes.add(id(base))
                    fx.writes.setdefault(key, f"writes it at {where(t)}")
                    if isinstance(n, ast.Delete):
                        fx.resets.add(key)
            if not isinstance(n, ast.Call):
                continue
            q = qualify(n.func, mod.aliases) or ""
            # --- environment ---
            if q in ("os.environ.get", "os.getenv") and n.args:
                key = _env_key(n.args[0])
                if key:
                    fx.reads.setdefault(key, f"reads it at {where(n)}")
                continue
            if q in ("os.environ.pop", "os.unsetenv") and n.args:
                key = _env_key(n.args[0])
                if key:
                    fx.writes.setdefault(key, f"removes it at {where(n)}")
                    fx.resets.add(key)
                continue
            # --- mutating method on shared state: CACHE.clear(), state.REGISTRY.append(x) ---
            if isinstance(n.func, ast.Attribute) and n.func.attr in MUTATORS:
                key = self.state_key(n.func.value, mod)
                if key:
                    written_nodes.add(id(n.func.value))
                    fx.writes.setdefault(key, f".{n.func.attr}() at {where(n)}")
                    if n.func.attr in RESETTERS:
                        fx.resets.add(key)
                    continue
            # --- call into the repository's own code ---
            target = self._resolve_call(n.func, mod)
            if target and depth < MAX_DEPTH:
                tmod, tname, tfn = target
                fx.calls.append((f"{tmod.name}.{tname}", f"{tmod.rel}:{tfn.lineno}"))
                sub = self.effects(tmod, tfn, depth + 1)
                for k, v in sub.reads.items():
                    fx.reads.setdefault(k, f"via {tmod.name}.{tname}() ({v})")
                for k, v in sub.writes.items():
                    fx.writes.setdefault(k, f"via {tmod.name}.{tname}() ({v})")
                fx.resets |= sub.resets

        for n in ast.walk(fn):  # --- reads: any other use of a state key ---
            if isinstance(n, (ast.Name, ast.Attribute)) and isinstance(getattr(n, "ctx", None),
                                                                       ast.Load):
                if id(n) in written_nodes:
                    continue
                key = self.state_key(n, mod)
                if key:
                    fx.reads.setdefault(key, f"reads it at {where(n)}")
            if isinstance(n, ast.Subscript) and qualify(n.value, mod.aliases) == "os.environ" \
                    and isinstance(n.ctx, ast.Load):
                key = _env_key(n.slice)
                if key:
                    fx.reads.setdefault(key, f"reads it at {where(n)}")
        return fx

    def _resolve_call(self, func: ast.AST, mod: Module):
        if isinstance(func, ast.Name) and func.id in mod.funcs and func.id not in mod.aliases:
            return mod, func.id, mod.funcs[func.id]
        if isinstance(func, ast.Name) and func.id in mod.classes:
            init = mod.funcs.get(f"{func.id}.__init__")
            return (mod, f"{func.id}.__init__", init) if init else None
        q = qualify(func, mod.aliases)
        if not q or "." not in q:
            return None
        hit = self.split(q)
        if not hit:
            return None
        other, rest = hit
        if rest in other.funcs:
            return other, rest, other.funcs[rest]
        if rest in other.classes and f"{rest}.__init__" in other.funcs:
            return other, f"{rest}.__init__", other.funcs[f"{rest}.__init__"]
        return None

    # ---- tests and fixtures ----
    def tests(self) -> list[tuple[str, Module, ast.FunctionDef | ast.AsyncFunctionDef]]:
        out = []
        for p in self.repo.py_files():
            name = p.name
            if not (name.startswith("test_") or name.endswith("_test.py")):
                continue
            rel = self.repo.rel(p)
            try:
                mod = self.module_by_file(rel)
            except RepoError:
                continue
            for qual, fn in mod.funcs.items():
                cls, _, fname = qual.rpartition(".")
                if fname.startswith("test") and (not cls or cls.startswith("Test")) \
                        and not is_fixture(fn):
                    out.append((f"{rel}::{qual.replace('.', '::')}", mod, fn))
        return out

    def fixture_chain(self, test_rel: str) -> list[Module]:
        """The test module, then conftest.py files from its folder up to the root."""
        mods = [self.module_by_file(test_rel)]
        folder = PurePosixPath(test_rel).parent
        while True:
            cand = (folder / "conftest.py").as_posix() if str(folder) != "." else "conftest.py"
            try:
                if self.repo.resolve(cand).is_file():
                    mods.append(self.module_by_file(cand))
            except RepoError:
                pass
            if str(folder) in (".", ""):
                break
            folder = folder.parent
        return mods

    def fixtures_for(self, test_rel: str, fn: ast.FunctionDef | ast.AsyncFunctionDef,
                     ) -> list[dict]:
        chain = self.fixture_chain(test_rel)
        found: dict[str, dict] = {}

        def lookup(name: str):
            for m in chain:
                f = m.funcs.get(name)
                if f is not None and is_fixture(f):
                    return m, f
            return None

        def visit(names: list[str], depth: int) -> None:
            for name in names:
                if name in found or name in ("self", "cls"):
                    continue
                if name in BUILTIN_FIXTURES:
                    found[name] = {"name": name, "builtin": True}
                    continue
                hit = lookup(name)
                if hit is None:
                    found[name] = {"name": name, "unresolved": True}
                    continue
                m, f = hit
                found[name] = {"name": name, "defined_at": f"{m.rel}:{f.lineno}",
                               "autouse": _autouse(f), "_mod": m, "_fn": f}
                if depth < MAX_DEPTH:
                    visit(_params(f), depth + 1)

        visit(_params(fn), 0)
        for m in chain:  # autouse fixtures apply without being named
            for name, f in m.funcs.items():
                if "." not in name and is_fixture(f) and _autouse(f) and name not in found:
                    found[name] = {"name": name, "defined_at": f"{m.rel}:{f.lineno}",
                                   "autouse": True, "_mod": m, "_fn": f}
        return list(found.values())


# ---------------------------------------------------------------- tools

def get_test_context(repo: Repo, nodeid: str, index: Index | None = None) -> dict:
    index = index or Index(repo)
    rel, names = split_nodeid(nodeid)
    mod = index.module_by_file(rel)
    fn = find_def(mod.tree, names)
    if fn is None:
        raise RepoError(f"test {'::'.join(names)!r} not found in {rel}")
    lines = repo.read(rel).splitlines()
    start = min([d.lineno for d in fn.decorator_list] + [fn.lineno])
    end = fn.end_lineno or fn.lineno
    fixtures = index.fixtures_for(rel, fn)
    fx = index.effects(mod, fn)
    calls = dict(fx.calls)
    fixture_out = []
    for f in fixtures:
        if "_fn" in f:
            ffx = index.effects(f["_mod"], f["_fn"])
            calls.update(dict(ffx.calls))
            fixture_out.append({"name": f["name"], "defined_at": f["defined_at"],
                                "autouse": f["autouse"],
                                "source": _source(repo, f["_mod"].rel, f["_fn"], 15)})
        else:
            fixture_out.append({k: v for k, v in f.items()})
    called = []
    for qual, loc in list(calls.items())[:8]:
        file, line = loc.rsplit(":", 1)
        m = index.module_by_file(file)
        f = next((x for x in m.funcs.values() if x.lineno == int(line)), None)
        if f is not None:
            called.append({"function": qual, "defined_at": loc,
                           "source": _source(repo, file, f, 15)})
    # clues: scanner findings inside the test and the functions it calls
    clues = []
    files = {rel} | {c["defined_at"].rsplit(":", 1)[0] for c in called}
    spans = {(rel, start, end)} | {
        (c["defined_at"].rsplit(":", 1)[0], int(c["defined_at"].rsplit(":", 1)[1]),
         int(c["defined_at"].rsplit(":", 1)[1]) + c["source"].count("\n")) for c in called}
    for f in sorted(files):
        for x in scan_source(f, repo.read(f), repo.parse(f)):
            if any(f == s[0] and s[1] <= x.line <= s[2] for s in spans) or \
                    (f == rel and x.function is None):
                clues.append(f"{x.file}:{x.line} [{x.category}/{x.rule}] {x.detail}")
    repo_imports = {k: v for k, v in mod.aliases.items() if index.in_repo(v)}
    return {
        "nodeid": nodeid, "file": rel, "line": fn.lineno,
        "source": "\n".join(f"{i:>4}  {lines[i - 1]}" for i in range(start, end + 1)),
        "fixtures": fixture_out, "repo_imports": repo_imports, "calls": called,
        "state_read": sorted(fx.reads), "state_written": sorted(fx.writes),
        "clues": clues[:20],
    }


def find_shared_state(repo: Repo, nodeid: str, index: Index | None = None) -> dict:
    index = index or Index(repo)
    rel, names = split_nodeid(nodeid)
    mod = index.module_by_file(rel)
    fn = find_def(mod.tree, names)
    if fn is None:
        raise RepoError(f"test {'::'.join(names)!r} not found in {rel}")
    target_fx = index.effects(mod, fn)
    reads = dict(target_fx.reads)
    for f in index.fixtures_for(rel, fn):
        if "_fn" in f:
            reads.update({k: v for k, v in index.effects(f["_mod"], f["_fn"]).reads.items()
                          if k not in reads})
    shared: dict[str, dict] = {}
    for other_id, omod, ofn in index.tests():
        if other_id.split("[")[0] == nodeid.split("[")[0]:
            continue
        ofx = index.effects(omod, ofn)
        fixtures = index.fixtures_for(omod.rel, ofn)
        restored = set(ofx.resets)
        uses_monkeypatch = any(f["name"] == "monkeypatch" for f in fixtures)
        for f in fixtures:
            if "_fn" in f:
                restored |= index.effects(f["_mod"], f["_fn"]).resets
        for key, how in ofx.writes.items():
            if key not in reads:
                continue
            entry = shared.setdefault(key, {"state": key, "target_reads": reads[key],
                                            "written_by": []})
            entry["written_by"].append({
                "test": other_id, "how": how,
                "restored": key in restored or (uses_monkeypatch and key.startswith("env:"))})
    out = sorted(shared.values(), key=lambda e: (all(w["restored"] for w in e["written_by"]),
                                                 e["state"]))
    for e in out:
        e["written_by"].sort(key=lambda w: (w["restored"], w["test"]))
        e["written_by"] = e["written_by"][:10]
    return {"nodeid": nodeid, "state_read": sorted(reads), "shared": out,
            "summary": (f"{len(out)} piece(s) of shared state read by this test are written by "
                        f"other tests" if out else
                        "No other test writes the state this test reads (as far as static "
                        "analysis can see).")}


# ---------------------------------------------------------------- small helpers

def _dotted(node: ast.AST) -> str | None:
    from .names import dotted
    return dotted(node)


def _env_key(node: ast.AST) -> str | None:
    return f"env:{node.value}" if isinstance(node, ast.Constant) and isinstance(node.value,
                                                                              str) else None


def _params(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    a = fn.args
    return [x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs]]


def _autouse(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for d in fn.decorator_list:
        if isinstance(d, ast.Call):
            for k in d.keywords:
                if k.arg == "autouse" and isinstance(k.value, ast.Constant) and k.value.value:
                    return True
    return False


def _source(repo: Repo, rel: str, fn: ast.FunctionDef | ast.AsyncFunctionDef, limit: int) -> str:
    lines = repo.read(rel).splitlines()
    start = min([d.lineno for d in fn.decorator_list] + [fn.lineno])
    end = min(fn.end_lineno or fn.lineno, start + limit - 1)
    text = "\n".join(f"{i:>4}  {lines[i - 1]}" for i in range(start, end + 1))
    if (fn.end_lineno or 0) > end:
        text += f"\n      ... ({(fn.end_lineno or 0) - end} more lines)"
    return text
