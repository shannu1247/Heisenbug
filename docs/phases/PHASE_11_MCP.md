# Phase 11 — The MCP layer (in simple words)

## 1. What was built

| File | What it is |
|---|---|
| `mcp_servers/codeintel/` | A server that **reads the code** (never runs it): test context, a nondeterminism scanner, a shared-state finder, bounded reads, search, per-file git history, apply a patch |
| `mcp_servers/cihistory/` | A server for **CI history**: reads JUnit XML, keeps it in SQLite, returns flake statistics |
| `mcp_servers/testlab/server.py` | The Docker sandbox (`EngineLab`) as an MCP server over **Streamable HTTP**, with live progress |
| `mcp-server-git` (third-party) | The official git server. We use only its read tools |
| `backend/heisenbug/mcp/hub.py` | The **MCP host**: one connection per server, the tool registry, the permission checks, tracing, reconnect |
| `backend/heisenbug/mcp/policy.py` + `config/permissions.yaml` | **Who may call what**. Deny by default |
| `backend/heisenbug/mcp/lab.py` | `McpLab`: the graph's `Lab`, done with MCP calls. The graph did not change |
| `backend/heisenbug/mcp/stack.py` | Starts the standard 4 servers for a repository |

## 2. How the pieces talk

```mermaid
flowchart LR
  subgraph Host["Heisenbug backend (MCP host)"]
    G["LangGraph nodes<br/>+ LLM agents"] --> HUB["MCPHub<br/>allowlist · schema · approval<br/>tracing · reconnect"]
  end
  HUB <-- "stdio" --> CI["codeintel"]
  HUB <-- "stdio" --> CH["cihistory"]
  HUB <-- "stdio" --> GIT["mcp-server-git"]
  HUB <-- "Streamable HTTP" --> TL["testlab"]
  CI --> R[["repo files"]]
  GIT --> R
  CH --> DB[("app.db: ci_runs")]
  TL --> D["Docker"]
```

At start-up the hub starts every server, does the MCP handshake, and asks each one
"what tools do you have?" (`tools/list`). The answers fill the registry:
`codeintel.read_source`, `git.git_log`, `testlab.run_experiment`, ... Nothing is hard-coded.

## 3. Every call passes three checks

| # | Check | Example of a refusal |
|---|---|---|
| 1 | **Allowlist** (`permissions.yaml`). An agent only ever *sees* its own tools | `history` tries `git.git_commit` → `denied` |
| 2 | **Schema**: the arguments must match the tool's JSON schema. Checked by the hub *before* sending | `read_source(path=1)` → `invalid` |
| 3 | **Approval**: some calls need a human "approve" first | `apply_patch` without approval → `needs_approval` |

Two extra rules make the approval check hard to get around:

- **`approved` is a host-only argument.** It is removed from every schema the LLM sees. If
  anyone passes it, the call is refused. Only the host adds it, and only after the approval gate
  said yes.
- **Servers check too.** `codeintel.apply_patch` and network experiments in `testlab` refuse
  to run without `approved=true`, even if the client is broken. Paths are confined to the
  repository on the server side (`../`, absolute paths, `.git/` and `venv/` are refused).

The git server's `repo_path` argument is **bound** by the host: the LLM never sees it and
cannot point git at another folder.

Every call, refused or not, becomes an `MCPCallRecord`: role, tool, arguments (long strings
shortened, secrets masked), outcome, time, size, attempts.

## 4. What the code tools find (no LLM involved)

**`scan_nondeterminism`** walks the syntax tree and flags clues, each with its root-cause
category: the clock, local time, unseeded randomness, set order, environment reads, fixed sleeps,
timing checks, unjoined threads, network calls, fixed ports and paths, writes to global
state, unclosed files.
On the Flaky Zoo it flags every planted bug and **none of the 7 correct control tests**
(seeded `Random(42)`, `sorted(set)`, `fromtimestamp(0, timezone.utc)`, a joined thread, ...).

**`find_shared_state`** follows calls into the repository's own code (3 levels deep). So it
knows that `state.login("admin")` writes `zoo.state.CACHE`, and that `Counter()` changes
`Counter.instances`. For each of the 5 order-pollution cases in the zoo, it names the real
polluter. It also marks a writer as `restored` when its fixture cleans up (the control test
`test_cache_with_cleanup`).

**`get_test_context`** returns the test source, its fixtures (through the `conftest.py`
chain, plus autouse fixtures), the repo functions it calls (with their source), and the clues
inside them. One call is usually enough for the Forensics agent to start.

## 5. MCP features used

| Feature | Where |
|---|---|
| Tools with JSON schemas + annotations (`readOnlyHint`, `destructiveHint`) | all servers |
| Structured results (`structuredContent`) | all tools return JSON objects |
| Tool errors as results (`isError`), so the LLM can read and fix them | bad paths, unknown tests, `[bad_input]` / `[lab_error]` |
| **Progress notifications** | `testlab.run_experiment` sends one per repetition |
| **Resources** | `repo://tree`, `repo://file/{+path}`, `ci://tests/{+nodeid}`, `testlab://runs/{run_id}`, `testlab://runs/{run_id}/log` |
| **Prompts** | `codeintel.hypothesis_from_findings`, `codeintel.fix_for_category` |
| Two transports | stdio (subprocesses) and Streamable HTTP (testlab) |
| A third-party server | `mcp-server-git`: its write tools are discovered **and denied** |

## 6. When things break

| Failure | What happens |
|---|---|
| Server cannot start | Marked unavailable. Its tools disappear. The graph skips honestly ("History agent skipped") |
| Server starts late | The registry refreshes on every (re)connect, so its tools appear when it is ready |
| Server process dies mid-call | The hub reconnects (3 tries, waiting longer each time) and repeats the call. Tested with a server that kills itself |
| Docker down | `[lab_error]` → `LabError` → the node's `RetryPolicy`. After that, the script says "Is Docker running?" and gives the `--resume` command |
| Bad input | `[bad_input]` → `ValueError`. Not retried |

**One task per connection.** anyio requires a client to be closed in the same task that
opened it. LangGraph runs nodes in many tasks, and tests and web servers close things from
other tasks. So every connection has its own owner task that opens, reopens and closes it.

## 7. Running it

```bash
python scripts/run_investigation.py --case order_cache            # full MCP path (needs Docker)
python scripts/run_investigation.py --case order_cache --offline  # Phase 10 path, no MCP
python -m mcp_servers.codeintel.server --repo flaky_zoo           # one server alone (stdio)
python -m mcp_servers.testlab.server --repo flaky_zoo --port 8765 # testlab alone (HTTP)
```

In the MCP path the Forensics agent **writes the hypotheses itself** from the code. The 5
generic hypotheses are used only with `--offline`.

## 8. Tests (154 without Docker + 10 with Docker)

| File | What it proves |
|---|---|
| `test_codeintel.py` | Every planted cause is found. The controls stay clean. The 5 polluters are named. Fixtures resolve through conftest. Paths cannot escape. `apply_patch` needs approval and is idempotent |
| `test_cihistory.py` | JUnit → node ids, Wilson interval, fingerprints, flaky vs broken, ingesting twice is a no-op, the inbox is confined |
| `test_mcp_hub.py` | Discovery. Each refusal never reaches the server. Approval and bound arguments. Redaction. The real Forensics agent over real codeintel. Reconnect after a crash. Degradation. A late server is picked up. **The whole investigation through MCP**, ending with the approved fix written to a copy of the zoo |
| `test_mcp_stack.py` | The real processes: 3 stdio servers + testlab over HTTP, git writes denied, approval enforced |
| `test_testlab_docker.py` (+1) | Progress notifications and run resources from the real engine |
| `test_agents.py` (+5) | A malformed tool call is retried. An answer written as text is accepted only if it validates. The final answer in JSON mode |
| `test_patching_polluter.py` (+3) | Bare `@@` hunks are placed by unique context. Ambiguous ones are refused. New files with `a/ b/` headers |

## 9. Live run (Groq gpt-oss-120b + Docker), `order_cache`

```text
INTAKE     50 tests collected in the sandbox
FORENSICS  get_test_context -> find_shared_state -> read_source -> final answer
           => H1 ORDER_POLLUTION (written by the agent, nobody told it)
TRIAGE     baseline 0/30 fail
SUPERVISOR find_polluter -> POLLUTER test_login_sets_user after 10 probes
SUPERVISOR propose_fix
FIX CHECK  FAILED: still fails 50/50          (attempt 1: the verifier caught a bad fix)
FIX CHECK  FAILED: patch does not apply      (attempt 2: not a unified diff)
FIX CHECK  PASSED: 0/50 with trigger, 0/20 normal
RESULT     fixed  (230 sandbox runs, 33 LLM calls)
```

It took 5 live runs to get there. Each failure showed a real weakness, now fixed:

| Live failure | Why | Fix |
|---|---|---|
| Forensics "LLM call failed: 400 tool_use_failed" | The model wrote its answer as markdown into a fake tool. Groq rejects that | A rejected generation is a *step*, not a crash. The model is told what went wrong and tries again |
| The answer was there, but as text | The model wrote valid JSON as text, or as a call to a tool named `json` | `salvage_answer`: accept it **only if it validates** against the output schema |
| Still out of steps | A big `submit_result` schema is hard for this model in tool mode | The last step (or after 2 malformed calls in a row) asks in **JSON mode** with all tool results. Same validation, with retries |
| History "400 output_parse_failed" | Another Groq rejection code | Handled the same way |
| Every fix failed | The Fixer wrote `@@` without line numbers and `--- a/new_file` for new files | The patcher places bare hunks by context (must match **exactly once**) and accepts new files. The prompt shows the format |
| Run edited the real zoo | `--yes` approved `apply_patch` | `--yes` now rejects writing the fix unless `--apply` is given (the change was reverted) |

## 10. Not done yet (honest list)

- Only `order_cache` was run live. The other zoo cases are next (an evaluation phase).
- The Fixer still invents arguments (`depth`, `line_end`) and reads folders with `read_source`.
  Schema validation catches it, but it wastes steps.
- **Start-up is slow on this machine**: about 5 s just to import `mcp` per process (the venv is
  on OneDrive). The connect timeout is 90 s.
- `cihistory` has no CI data yet for the zoo. Triage does not call `flake_stats` (Forensics
  may).
- The **time-of-day robustness check** from Phase 10 is still open.
- The `mcp_calls` table (Phase 16) will store the `MCPCallRecord`s; today they live in memory.
