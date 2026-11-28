"""scan_nondeterminism: AST rules that flag code whose result can change from run to run.

Each finding is a CLUE, not a verdict: the experiments decide. Every rule maps to one
heisenbug.domain.RootCause category (RULE_CATEGORY):
  clock            TIME                 datetime.now(), date.today(), time.time() ...
  timezone         TIMEZONE_LOCALE      time.localtime/strftime, fromtimestamp() without tz, locale
  random           RANDOMNESS           random.*, uuid4, secrets, os.urandom, unseeded numpy
  set_order        HASH_ORDER           iterating / joining / next(iter()) over a set
  env              ENVIRONMENT          os.environ / os.getenv reads, terminal size, current folder
  relative_path    ENVIRONMENT          file paths relative to the current folder
  env_write        ORDER_POLLUTION      os.environ[...] = ... (leaks into later tests)
  global_mutation  ORDER_POLLUTION      writes to module-level state (dicts, lists, class attrs)
  sleep            ASYNC_TIMING         fixed time.sleep / asyncio.sleep
  timing           ASYNC_TIMING         elapsed-time measurements (perf_counter, monotonic)
  thread           ASYNC_TIMING         a thread started and never joined in the same function
  network          EXTERNAL_DEPENDENCY  sockets, urllib, requests, httpx ...
  shared_resource  PARALLEL_CONFLICT    fixed ports, absolute shared paths (/tmp/x), shared db files
  resource_leak    RESOURCE_LEAK        open() outside a with-block
"""

from __future__ import annotations

import ast
from dataclasses import asdict, dataclass

from .names import class_attributes, dotted, import_aliases, module_globals, qualify
from .repo import Repo

MAX_FINDINGS = 150
RULE_CATEGORY = {
    "clock": "TIME", "timezone": "TIMEZONE_LOCALE", "random": "RANDOMNESS",
    "set_order": "HASH_ORDER", "env": "ENVIRONMENT", "relative_path": "ENVIRONMENT",
    "env_write": "ORDER_POLLUTION", "global_mutation": "ORDER_POLLUTION",
    "sleep": "ASYNC_TIMING", "timing": "ASYNC_TIMING", "thread": "ASYNC_TIMING",
    "network": "EXTERNAL_DEPENDENCY", "shared_resource": "PARALLEL_CONFLICT",
    "resource_leak": "RESOURCE_LEAK",
}

CLOCK = {"datetime.datetime.now", "datetime.datetime.utcnow", "datetime.datetime.today",
         "datetime.date.today", "time.time", "time.time_ns"}
TIMEZONE = {"time.localtime", "time.mktime", "time.strftime", "time.ctime", "time.tzset"}
RANDOM = {f"random.{f}" for f in ("random", "randint", "uniform", "choice", "choices", "shuffle",
                                  "sample", "randrange", "getrandbits", "gauss", "betavariate",
                                  "triangular", "normalvariate")} | {
    "uuid.uuid1", "uuid.uuid4", "os.urandom"}
NETWORK_PREFIX = ("socket.", "urllib.request.", "requests.", "httpx.", "http.client.",
                  "aiohttp.", "smtplib.", "ftplib.")
ENV_READ = {"os.getenv", "os.environ.get", "shutil.get_terminal_size", "os.get_terminal_size",
            "os.getcwd", "pathlib.Path.cwd", "os.getlogin", "getpass.getuser"}
ENV_WRITE = {"os.putenv", "os.environ.update", "os.environ.setdefault", "os.environ.pop",
             "os.chdir", "os.unsetenv"}
SLEEP = {"time.sleep", "asyncio.sleep"}
TIMING = {"time.perf_counter", "time.monotonic", "time.perf_counter_ns", "time.monotonic_ns"}
MUTATORS = {"append", "extend", "insert", "update", "setdefault", "pop", "popitem", "clear",
            "remove", "add", "discard", "__setitem__"}
PATH_CALLS = {"open", "pathlib.Path", "sqlite3.connect", "io.open", "builtins.open"}


@dataclass
class Finding:
    rule: str
    file: str
    line: int
    code: str
    detail: str
    function: str | None = None
    category: str = ""

    def __post_init__(self) -> None:
        self.category = self.category or RULE_CATEGORY.get(self.rule, "UNKNOWN")


class _Scanner(ast.NodeVisitor):
    def __init__(self, rel: str, tree: ast.Module, lines: list[str]) -> None:
        self.rel, self.lines = rel, lines
        self.aliases = import_aliases(tree)
        self.globals = set(module_globals(tree))
        self.class_attrs = set(class_attributes(tree))
        self.imported = set(self.aliases)
        self.out: list[Finding] = []
        self.func: list[str] = []
        self.set_names: list[set[str]] = [set()]
        self.with_calls: set[int] = set()
        self.joined: list[bool] = []
        self.seeded = any(isinstance(n, ast.Call) and qualify(n.func, self.aliases) in
                          {"random.seed", "numpy.random.seed"} for n in ast.walk(tree))

    # ---- helpers ----
    def add(self, rule: str, node: ast.AST, detail: str) -> None:
        line = getattr(node, "lineno", 0)
        code = self.lines[line - 1].strip() if 0 < line <= len(self.lines) else ""
        f = Finding(rule, self.rel, line, code[:160], detail, ".".join(self.func) or None)
        if not any(x.rule == f.rule and x.line == f.line for x in self.out):
            self.out.append(f)

    def q(self, node: ast.AST) -> str | None:
        return qualify(node, self.aliases)

    def is_set_expr(self, node: ast.AST) -> bool:
        if isinstance(node, (ast.Set, ast.SetComp)):
            return True
        if isinstance(node, ast.Call) and self.q(node.func) in ("set", "frozenset"):
            return True
        return isinstance(node, ast.Name) and node.id in self.set_names[-1]

    # ---- scopes ----
    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.func.append(node.name)
        self.set_names.append(set())
        joins = any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "join" and not (isinstance(n.func.value, ast.Constant))
                    for n in ast.walk(node))
        self.joined.append(joins)
        self._global_writes(node)
        self.generic_visit(node)
        self.joined.pop()
        self.set_names.pop()
        self.func.pop()

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.func.append(node.name)
        self.generic_visit(node)
        self.func.pop()

    def visit_With(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            if isinstance(item.context_expr, ast.Call):
                self.with_calls.add(id(item.context_expr))
        self.generic_visit(node)

    visit_AsyncWith = visit_With

    # ---- statements ----
    def visit_Assign(self, node: ast.Assign) -> None:
        if self.is_set_expr(node.value):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    self.set_names[-1].add(t.id)
        for t in node.targets:
            self._env_write_target(t)
        self.generic_visit(node)

    def visit_For(self, node: ast.For | ast.AsyncFor) -> None:
        if self.is_set_expr(node.iter):
            self.add("set_order", node, "iterates over a set: the order is not guaranteed")
        self.generic_visit(node)

    visit_AsyncFor = visit_For

    def visit_comprehension(self, node: ast.comprehension) -> None:
        if self.is_set_expr(node.iter):
            self.add("set_order", node.iter, "comprehension over a set: the order is not guaranteed")
        self.generic_visit(node)

    def _env_write_target(self, t: ast.AST) -> None:
        if isinstance(t, ast.Subscript) and self.q(t.value) == "os.environ":
            self.add("env_write", t, "sets an environment variable: it stays set for later tests")

    def _global_writes(self, fn: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """Writes to module-level state from inside a function."""
        declared = {n for st in ast.walk(fn) if isinstance(st, ast.Global) for n in st.names}
        for n in ast.walk(fn):
            targets: list[ast.AST] = []
            if isinstance(n, (ast.Assign, ast.Delete)):
                targets = list(n.targets)
            elif isinstance(n, (ast.AugAssign, ast.AnnAssign)):
                targets = [n.target]
            for t in targets:
                if isinstance(t, ast.Name) and t.id in declared:
                    self.add("global_mutation", t, f"rebinds module global '{t.id}'")
                elif isinstance(t, ast.Subscript):
                    base = dotted(t.value)
                    if base and self._is_shared(base) and self.q(t.value) != "os.environ":
                        self.add("global_mutation", t, f"writes into shared '{base}'")
                elif isinstance(t, ast.Attribute):
                    base = dotted(t)
                    if base and (base in self.class_attrs or (
                            base.split(".")[0] in self.imported and base.split(".")[0] != "self"
                            and self.q(t.value) not in ("os.environ",))):
                        self.add("global_mutation", t, f"changes shared attribute '{base}'")
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr in MUTATORS):
                base = dotted(n.func.value)
                if base and self._is_shared(base) and self.q(n.func.value) != "os.environ":
                    self.add("global_mutation", n, f"mutates shared '{base}' (.{n.func.attr})")

    def _is_shared(self, base: str) -> bool:
        head = base.split(".")[0]
        if head in self.globals and head not in self.aliases:
            return True  # a module-level name of THIS file
        # an attribute of an imported module, e.g. state.CACHE (not a plain local)
        return "." in base and head in self.imported and head != "self"

    # ---- expressions ----
    def visit_Subscript(self, node: ast.Subscript) -> None:
        if isinstance(node.ctx, ast.Load) and self.q(node.value) == "os.environ":
            self.add("env", node, "reads an environment variable")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = self.q(node.func) or ""
        attr = node.func.attr if isinstance(node.func, ast.Attribute) else ""
        no_args = not node.args and not node.keywords

        if name in CLOCK:
            naive = name.endswith(("now", "today")) and no_args and "utc" not in name
            self.add("clock", node, "reads the current time"
                     + (" as naive LOCAL time (also depends on the timezone)" if naive else ""))
            if name == "datetime.date.today":
                self.add("timezone", node, "date.today() is the LOCAL date: it differs from "
                         "the UTC date near midnight")
        elif name in TIMEZONE:
            self.add("timezone", node, f"{name.split('.')[-1]}() uses the machine's local timezone")
        elif name == "datetime.datetime.fromtimestamp" or attr == "fromtimestamp":
            if len(node.args) < 2 and not any(k.arg == "tz" for k in node.keywords):
                self.add("timezone", node, "fromtimestamp() without tz= uses local time")
        elif attr == "astimezone" and no_args:
            self.add("timezone", node, "astimezone() without a zone uses the local timezone")
        elif name.startswith("locale."):
            self.add("timezone", node, "depends on the machine's locale")
        elif name in RANDOM or name.startswith("secrets."):
            seeded = " (random.seed is called in this file)" if self.seeded and \
                name.startswith("random.") else ""
            urandom = " (uses os.urandom: no seed can control it)" if name.startswith(
                ("uuid.uuid4", "os.urandom", "secrets.")) else ""
            self.add("random", node, f"unseeded randomness: {name}(){seeded}{urandom}")
        elif name == "random.Random" and no_args:
            self.add("random", node, "random.Random() without a seed")
        elif name.startswith("numpy.random.") and name not in ("numpy.random.seed",) and not (
                name == "numpy.random.default_rng" and node.args):
            self.add("random", node, f"unseeded numpy randomness: {name}()")
        elif name in SLEEP:
            self.add("sleep", node, "waits a FIXED time instead of waiting for the event")
        elif name in TIMING:
            self.add("timing", node, "measures elapsed time: results depend on machine speed/load")
        elif name in ENV_READ:
            what = "the terminal size (COLUMNS)" if "terminal_size" in name else \
                "the current folder" if name in ("os.getcwd", "pathlib.Path.cwd") else \
                "an environment value"
            self.add("env", node, f"depends on {what}")
        elif name in ENV_WRITE:
            self.add("env_write", node, f"{name}() changes the process environment for later tests")
        elif name.startswith(NETWORK_PREFIX) and not name.startswith("socket.AF_"):
            self.add("network", node, f"network access: {name}()")
        elif name in ("threading.Thread", "multiprocessing.Process") and not (self.joined and self.joined[-1]):
            self.add("thread", node, "starts a thread/process that is never joined here")

        if attr == "bind" and node.args and isinstance(node.args[0], ast.Tuple):
            port = node.args[0].elts[-1] if node.args[0].elts else None
            if isinstance(port, ast.Constant) and isinstance(port.value, int) and port.value:
                self.add("shared_resource", node, f"binds the FIXED port {port.value}: "
                         "parallel runs collide")
        if name in PATH_CALLS and node.args and isinstance(node.args[0], ast.Constant) \
                and isinstance(node.args[0].value, str):
            path = node.args[0].value
            if path.startswith(("/tmp", "/var/tmp")) or (path.startswith("/") and path != "/"):
                self.add("shared_resource", node, f"fixed absolute path {path!r}: shared between "
                         "parallel runs (use tmp_path)")
            elif path and path != ":memory:":
                self.add("relative_path", node, f"path {path!r} is relative to the CURRENT "
                         "folder, not to the file")
        if name in ("open", "io.open", "builtins.open") and id(node) not in self.with_calls:
            self.add("resource_leak", node, "open() outside a with-block: may never be closed")

        if name in ("list", "tuple", "next", "enumerate") or attr == "join":
            arg = node.args[0] if node.args else None
            if isinstance(arg, ast.Call) and self.q(arg.func) == "iter" and arg.args:
                arg = arg.args[0]
            if arg is not None and self.is_set_expr(arg):
                self.add("set_order", node, "turns a set into an ordered sequence: the order "
                         "can change between runs (PYTHONHASHSEED)")
        self.generic_visit(node)


def scan_source(rel: str, text: str, tree: ast.Module) -> list[Finding]:
    s = _Scanner(rel, tree, text.splitlines())
    s.visit(tree)
    return sorted(s.out, key=lambda f: f.line)


def scan_nondeterminism(repo: Repo, paths: list[str]) -> dict:
    findings: list[Finding] = []
    files: list[str] = []
    errors: list[str] = []
    for p in paths or ["."]:
        for f in repo.py_files(None if p in (".", "") else p):
            rel = repo.rel(f)
            files.append(rel)
            try:
                findings.extend(scan_source(rel, repo.read(rel), repo.parse(rel)))
            except ValueError as e:
                errors.append(str(e))
    by_rule: dict[str, int] = {}
    for f in findings:
        by_rule[f.rule] = by_rule.get(f.rule, 0) + 1
    return {"files_scanned": len(files), "counts": by_rule,
            "findings": [asdict(f) for f in findings[:MAX_FINDINGS]],
            "truncated": len(findings) > MAX_FINDINGS, "errors": errors}
