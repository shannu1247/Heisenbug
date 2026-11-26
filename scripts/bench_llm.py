"""Phase 7: pick the model.

Question: which model picks the right tool and fills its inputs correctly, and how fast is it?

Two ways of asking the model for a tool call are compared:
  A) "schema" : the reply must be one JSON object {"tool": ..., "args": ...};
                we validate the arguments ourselves with jsonschema.
  B) "native" : the provider's built-in tool calling (`tools=`).

Usage:
  python scripts/bench_llm.py --list-groq                       # show models your key can use
  python scripts/bench_llm.py groq:<model> ollama:qwen3:4b      # run the benchmark
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import jsonschema

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from heisenbug.config import get_settings

# Tool definitions shaped like the real Heisenbug MCP tools (Phase 11).
TOOLS = {
    "codeintel.get_test_context": {
        "description": "Get the source code of one test, its fixtures and imports.",
        "schema": {"type": "object", "properties": {"nodeid": {"type": "string"}},
                   "required": ["nodeid"], "additionalProperties": False},
    },
    "codeintel.find_shared_state": {
        "description": "Find module-level variables that other tests write and this test reads.",
        "schema": {"type": "object", "properties": {"nodeid": {"type": "string"}},
                   "required": ["nodeid"], "additionalProperties": False},
    },
    "codeintel.scan_nondeterminism": {
        "description": "Scan files for clock use, unseeded randomness, set ordering, sleeps, env reads.",
        "schema": {"type": "object",
                   "properties": {"paths": {"type": "array", "items": {"type": "string"}, "minItems": 1}},
                   "required": ["paths"], "additionalProperties": False},
    },
    "git.git_log": {
        "description": "Show recent commits of the repository.",
        "schema": {"type": "object",
                   "properties": {"repo_path": {"type": "string"},
                                  "max_count": {"type": "integer", "minimum": 1}},
                   "required": ["repo_path"], "additionalProperties": False},
    },
    "testlab.run_experiment": {
        "description": "Run one test N times inside the sandbox with perturbations applied. "
                       "Perturbation kinds: freeze_clock(at: ISO datetime), hash_seed(seed: int), "
                       "random_seed(seed: int), timezone(tz: str), cpu_limit(cpus: number).",
        "schema": {"type": "object",
                   "properties": {
                       "target": {"type": "string"},
                       "runs": {"type": "integer", "minimum": 1, "maximum": 200},
                       "perturbations": {"type": "array", "items": {
                           "type": "object",
                           "properties": {"kind": {"enum": ["freeze_clock", "hash_seed", "random_seed",
                                                            "timezone", "cpu_limit"]},
                                          "params": {"type": "object"}},
                           "required": ["kind", "params"]}}},
                   "required": ["target", "runs", "perturbations"], "additionalProperties": False},
    },
    "cihistory.rank_flaky_tests": {
        "description": "List the flakiest tests from CI history.",
        "schema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1}},
                   "required": ["limit"], "additionalProperties": False},
    },
}

# (task given to the model, expected tool, extra check on the arguments)
CASES = [
    ("Show me the code of the test tests/test_cache.py::test_user_absent and its fixtures.",
     "codeintel.get_test_context", lambda a: a.get("nodeid") == "tests/test_cache.py::test_user_absent"),
    ("Which global variables does tests/test_cache.py::test_user_absent read that other tests change?",
     "codeintel.find_shared_state", lambda a: "test_user_absent" in a.get("nodeid", "")),
    ("Check tests/test_ids.py and src/ids.py for unseeded randomness or clock usage.",
     "codeintel.scan_nondeterminism", lambda a: set(a.get("paths", [])) >= {"tests/test_ids.py"}),
    ("Show the last 20 commits of the repository at /repo.",
     "git.git_log", lambda a: a.get("repo_path") == "/repo" and a.get("max_count") == 20),
    (("Run tests/test_report.py::test_month_total 30 times with the clock frozen at "
      "2026-01-31T23:59:59."), "testlab.run_experiment",
     lambda a: a.get("runs") == 30 and a["perturbations"][0]["kind"] == "freeze_clock"),
    ("Which 10 tests are the most flaky in CI?",
     "cihistory.rank_flaky_tests", lambda a: a.get("limit") == 10),
]

SYSTEM = ("You are an agent in a flaky-test investigation system. "
          "Choose exactly one tool for the task and give its arguments. Use only the listed tools.")
SCHEMA_INSTRUCTION = ('\nReply with ONE JSON object only: {"tool": "<tool name>", "args": {...}}.'
                      "\n\nTools:\n")


def tool_list_text() -> str:
    return "\n".join(f"- {n}: {t['description']}\n  input schema: {json.dumps(t['schema'])}"
                     for n, t in TOOLS.items())


def native_tools() -> list[dict]:
    # Dots are not allowed in function names by some providers, so "a.b" becomes "a__b".
    return [{"type": "function",
             "function": {"name": n.replace(".", "__"), "description": t["description"],
                          "parameters": t["schema"]}} for n, t in TOOLS.items()]


# ---------------- providers ----------------
# Each `ask` returns (tool name or None, args dict, completion tokens or None).

class GroqProvider:
    def __init__(self, model: str) -> None:
        from groq import Groq

        key = get_settings().groq_api_key
        if key is None:
            sys.exit("GROQ_API_KEY is not set in .env")
        self.client = Groq(api_key=key.get_secret_value(), timeout=120, max_retries=3)
        self.model = model

    def ask_schema(self, task: str):
        r = self.client.chat.completions.create(
            model=self.model, temperature=0, response_format={"type": "json_object"},
            messages=[{"role": "system", "content": SYSTEM + SCHEMA_INSTRUCTION + tool_list_text()},
                      {"role": "user", "content": task}])
        data = json.loads(r.choices[0].message.content)
        return data.get("tool"), data.get("args") or {}, r.usage.completion_tokens

    def ask_native(self, task: str):
        r = self.client.chat.completions.create(
            model=self.model, temperature=0, tools=native_tools(), tool_choice="required",
            messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": task}])
        calls = r.choices[0].message.tool_calls or []
        if not calls:
            return None, {}, r.usage.completion_tokens
        fn = calls[0].function
        return fn.name.replace("__", "."), json.loads(fn.arguments or "{}"), r.usage.completion_tokens


class OllamaProvider:
    def __init__(self, model: str) -> None:
        import ollama

        self.client = ollama.Client(host=get_settings().ollama_host, timeout=300)
        self.model = model
        self.think = False if "qwen3" in model else None

    def ask_schema(self, task: str):
        reply_schema = {"type": "object",
                        "properties": {"tool": {"enum": list(TOOLS)}, "args": {"type": "object"}},
                        "required": ["tool", "args"]}
        r = self.client.chat(model=self.model, think=self.think, format=reply_schema,
                             options={"temperature": 0, "num_ctx": 8192},
                             messages=[{"role": "system",
                                        "content": SYSTEM + SCHEMA_INSTRUCTION + tool_list_text()},
                                       {"role": "user", "content": task}])
        data = json.loads(r.message.content)
        return data.get("tool"), data.get("args") or {}, r.eval_count

    def ask_native(self, task: str):
        r = self.client.chat(model=self.model, think=self.think, tools=native_tools(),
                             options={"temperature": 0, "num_ctx": 8192},
                             messages=[{"role": "system", "content": SYSTEM},
                                       {"role": "user", "content": task}])
        calls = r.message.tool_calls or []
        if not calls:
            return None, {}, r.eval_count
        fn = calls[0].function
        return fn.name.replace("__", "."), dict(fn.arguments or {}), r.eval_count


def make_provider(spec: str):
    provider, _, model = spec.partition(":")
    if provider == "groq":
        return GroqProvider(model)
    if provider == "ollama":
        return OllamaProvider(model)
    sys.exit(f"unknown provider in {spec!r}; use groq:<model> or ollama:<model>")


# ---------------- benchmark ----------------

def run(spec: str) -> list[dict]:
    p = make_provider(spec)
    rows = []
    for mode in ("schema", "native"):
        ask = p.ask_schema if mode == "schema" else p.ask_native
        for task, expected, check in CASES:
            t0 = time.perf_counter()
            row = {"model": spec, "mode": mode, "expected": expected, "tool_ok": False,
                   "args_ok": False}
            try:
                tool, args, tokens = ask(task)
                row.update(tool=tool, tokens=tokens, tool_ok=tool == expected)
                if tool in TOOLS:
                    jsonschema.validate(args, TOOLS[tool]["schema"])
                    row["args_ok"] = bool(row["tool_ok"] and check(args))
            except Exception as e:  # noqa: BLE001 - benchmark records every failure kind
                row["error"] = f"{type(e).__name__}: {str(e)[:120]}"
            row["seconds"] = round(time.perf_counter() - t0, 2)
            print(json.dumps(row), flush=True)
            rows.append(row)
    return rows


def summarise(rows: list[dict]) -> None:
    print(f"\n{'model':<40} {'mode':<7} tool-correct  fully-correct  avg-sec")
    for key in sorted({(r["model"], r["mode"]) for r in rows}):
        sub = [r for r in rows if (r["model"], r["mode"]) == key]
        n = len(sub)
        print(f"{key[0]:<40} {key[1]:<7} {sum(r['tool_ok'] for r in sub)}/{n:<11} "
              f"{sum(r['args_ok'] for r in sub)}/{n:<12} {sum(r['seconds'] for r in sub) / n:7.2f}")


def list_groq_models() -> None:
    p = GroqProvider("")
    for m in sorted(p.client.models.list().data, key=lambda m: m.id):
        print(f"{m.id:<50} context={getattr(m, 'context_window', '?')}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--list-groq"]:
        list_groq_models()
        sys.exit(0)
    specs = sys.argv[1:]
    if not specs:
        sys.exit(__doc__)
    all_rows = [row for s in specs for row in run(s)]
    out = Path(__file__).resolve().parents[1] / "data" / "bench_llm.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(all_rows, indent=2))
    summarise(all_rows)
    print(f"\nsaved: {out}")
