# Heisenbug — System Architecture

Status: Phase 6 draft · 2026-11-26 · Companion to [PRD.md](PRD.md)

Library APIs named here were checked against the installed, pinned versions in Phase 7
(see `pyproject.toml`). Version notes that matter:

- **MCP SDK 2.x**: `FastMCP` was renamed `MCPServer` (`from mcp.server.mcpserver import MCPServer`).
  The client is still `ClientSession` (`initialize`, `list_tools`, `call_tool`, `read_resource`).
  The HTTP client is `streamable_http_client`. Result fields are snake_case in Python
  (`input_schema`, `is_error`, `server_info`).
- **LangGraph 1.2**: `add_node(..., retry_policy=RetryPolicy(...))`; `interrupt`, `Command` and `Send`
  live in `langgraph.types`; `get_stream_writer` in `langgraph.config`.
- **Ollama client 0.6**: `chat(format=<json schema>, think=False, tools=...)`.

---

## 0. Reading guide

| § | Contents |
|---|---|
| 1 | Overall architecture and process layout |
| 2 | Multi-agent design: agents, contracts, how they communicate |
| 3 | LangGraph workflow: state, nodes, edges, parallelism, interrupts |
| 4 | MCP layer: servers, tools, client, discovery, permissions |
| 5 | Sandbox (testlab internals) |
| 6 | Memory and context engineering |
| 7 | Persistence (database schema) |
| 8 | Backend API and the live event stream |
| 9 | Frontend |
| 10 | Observability and evaluation |
| 11 | Failure handling and recovery |
| 12 | End-to-end trace of one request |
| 13 | Component cards (what / why / how / failure / alternatives) |
| 14 | Repository layout |

---

## 1. Overall architecture

### Diagram 1 — System overview

```mermaid
flowchart LR
  subgraph Browser
    UI["React dashboard<br/>Vite + TypeScript + React Flow"]
  end

  subgraph Backend["Backend process: FastAPI"]
    API["REST API + SSE"]
    RUN["Investigation runner<br/>(asyncio, 1 at a time)"]
    G["LangGraph graph"]
    HUB["MCP client hub<br/>(official mcp SDK)"]
    LLMGW["LLM gateway"]
    BUS["Event bus"]
    OBS["Tracer"]
  end

  subgraph MCPServers["MCP servers (separate processes)"]
    CI["cihistory<br/>stdio"]
    CODE["codeintel<br/>stdio"]
    GIT["mcp-server-git<br/>stdio, 3rd-party"]
    TL["testlab<br/>Streamable HTTP :8765"]
  end

  DOCKER["Docker Engine<br/>sandbox containers"]
  OLLAMA["Ollama :11434<br/>local LLM + embeddings"]
  DB[("app.db<br/>SQLite")]
  CKPT[("checkpoints.db<br/>SQLite")]
  REPO[["Target repo<br/>(read-only)"]]

  UI -- "HTTP / EventSource" --> API
  API --> RUN --> G
  G --> HUB
  G --> LLMGW --> OLLAMA
  G <--> CKPT
  G --> BUS --> API
  G --> OBS --> DB
  HUB --> CI & CODE & GIT
  HUB -- "HTTP" --> TL
  TL --> DOCKER
  DOCKER -. "mount ro" .-> REPO
  CODE -. reads .-> REPO
  GIT -. reads .-> REPO
  CI --> DB
```

### Processes and ports

| Process | Started by | Port / transport |
|---|---|---|
| `uvicorn heisenbug.api:app` | developer / compose | `:8000` HTTP |
| `testlab` MCP server | developer / compose | `:8765` Streamable HTTP (`/mcp`) |
| `cihistory`, `codeintel`, `mcp-server-git` | **spawned by the backend's MCP hub** | stdio (subprocess pipes) |
| Ollama | already installed | `:11434` HTTP |
| Vite dev server | `npm run dev` | `:5173` |
| Jaeger (optional) | `docker compose` | `:16686` UI, `:4317` OTLP |

**Why testlab uses HTTP and the rest use stdio.** stdio servers live and die with the
client that spawned them, which suits small, stateless, per-session helpers. testlab is
long-running, owns Docker containers, streams progress for runs that take minutes, and
could be shared by several clients (the backend, the evaluation harness, MCP Inspector).
That is what Streamable HTTP is for. Using both transports also shows how each one behaves.

**Concurrency.** One investigation runs at a time (queue of 1) because the CPU is shared
between Ollama and the sandboxes. *Inside* an investigation, experiments run in parallel
(default 2 containers).

---

## 2. Multi-agent design

### 2.1 Agents and deterministic nodes

The rule is that something is an **agent** only if it needs judgement. Everything else is a
plain graph node.

| Name | Kind | Responsibility | Tools allowed (via MCP) | Output schema |
|---|---|---|---|---|
| **Intake** | node | Validate repo/target, collect tests, open investigation | `testlab.collect_tests` | `IntakeResult` |
| **Triage** | node + 1 LLM summary | CI flake stats, sandbox baseline, flaky vs broken | `cihistory.flake_stats`, `testlab.run_experiment` | `TriageReport` |
| **History Agent** | agent (≤ 4 steps) | When flakiness began, related commits | `git.git_log`, `git.git_show` | `HistoryReport` |
| **Code Forensics Agent** | agent (≤ 6 steps) | Read test, fixtures and code under test; turn scanner findings into hypotheses with evidence | `codeintel.*` (read-only) | `list[Hypothesis]` |
| **Supervisor** | agent (structured output, no tools) | Owns the hypothesis board; chooses next experiments, combinations, or stopping | — | `SupervisorDecision` |
| **Experiment Designer** | agent (structured output) | Hypothesis → concrete `ExperimentSpec` using discovered perturbation schemas | `testlab.list_perturbations` (schema only) | `list[ExperimentSpec]` |
| **Experiment Runner** | node (parallel ×N) | Execute one spec | `testlab.run_experiment`, `testlab.find_polluter` | `ExperimentResult` |
| **Statistical Verifier** | node (pure Python) | Fisher / Wilson rules from PRD §8 → verdicts | — | `list[Verdict]` |
| **Fix Proposer** | agent (≤ 5 steps) | Minimal patch for the confirmed category | `codeintel.read_source`, `codeintel.get_test_context`, MCP prompt `fix_for_category` | `FixProposal` |
| **Fix Verifier** | node | Run the patch under the triggering perturbation and the baseline | `testlab.verify_patch` | `FixVerification` |
| **Approval Gate** | node with `interrupt()` | Pause for a human decision | — | `ApprovalRecord` |
| **Reporter** | node + 1 LLM call | Write the final report from the state | — | `FinalReport` |

That gives **5 LLM agents** (History, Forensics, Supervisor, Designer, Fix) and 7 deterministic nodes.

### 2.2 How agents communicate: a typed blackboard

Agents never exchange free-form chat. They communicate through **typed objects written to a
shared state**, a blackboard. LangGraph merges each update with reducers.

```text
Forensics  --writes-->  Hypothesis{id:H3, category:ORDER_POLLUTION, evidence:[E7,E9]}
Supervisor --reads-->   hypotheses + verdicts  --writes--> SupervisorDecision{run:[H3,H1]}
Designer   --reads-->   H3 + perturbation schemas --writes--> ExperimentSpec{X12, order: reverse}
Runner     --reads-->   X12 --writes--> ExperimentResult{X12, 30/30 fail}
Verifier   --reads-->   X12 + baseline --writes--> Verdict{H3: CONFIRMED, p=1e-12}
```

There are also **directed requests**. When the Fix Proposer cannot write a safe patch, it returns
`FixProposal{status:"needs_evidence", request:"identify polluter"}`; the router sends this
to the Supervisor, which schedules a `find_polluter` experiment. So agents ask each other for
work through the graph, not through a chat transcript.

### Diagram 2 — Multi-agent architecture

```mermaid
flowchart TB
  subgraph BB["Shared state (blackboard)"]
    H["hypotheses"]
    X["experiments + results"]
    V["verdicts"]
    E["code evidence"]
    F["fix + verification"]
  end

  SUP{{"Supervisor agent"}}
  FOR["Code Forensics agent"]
  HIS["History agent"]
  DES["Experiment Designer agent"]
  RUN["Experiment Runner ×N<br/>(deterministic)"]
  VER["Statistical Verifier<br/>(deterministic)"]
  FIX["Fix Proposer agent"]
  HUMAN(("Human"))

  FOR -- "Hypothesis[]" --> H
  FOR -- "CodeEvidence[]" --> E
  HIS -- "HistoryReport" --> BB
  SUP -- reads --> H & V
  SUP -- "SupervisorDecision" --> DES
  DES -- "ExperimentSpec[]" --> RUN
  RUN -- "ExperimentResult" --> X
  VER -- reads --> X
  VER -- "Verdict[]" --> V
  SUP -- "confirmed → fix" --> FIX
  FIX -- "needs_evidence" --> SUP
  FIX -- "FixProposal" --> F
  F --> HUMAN
  HUMAN -- "approve / reject" --> F
```

### 2.3 Core schemas (Pydantic v2)

```python
class RateEstimate(BaseModel):
    runs: int; failures: int
    rate: float; wilson_low: float; wilson_high: float

class CodeEvidence(BaseModel):
    id: str                      # "E7"
    file: str; line: int; snippet: str
    rule: str                    # e.g. "module_global_mutated_in_test"
    category_hint: RootCause | None

class Hypothesis(BaseModel):
    id: str                      # "H3"
    category: RootCause          # enum from PRD §5
    statement: str               # one sentence, shown in the UI
    evidence_ids: list[str]
    prior: float                 # 0..1, Forensics + similar past cases
    status: Literal["open", "testing", "confirmed", "refuted", "inconclusive"] = "open"
    experiment_ids: list[str] = []

class Perturbation(BaseModel):
    kind: str                    # must match a kind from testlab.list_perturbations
    params: dict[str, Any]       # validated against that kind's JSON schema

class ExperimentSpec(BaseModel):
    id: str; hypothesis_id: str | None    # None = baseline
    target: str                            # pytest node id
    preceding: list[str] = []              # tests to run first (order experiments)
    perturbations: list[Perturbation]      # >1 = combination experiment
    runs: int = 30; timeout_s: int = 600

class ExperimentResult(BaseModel):
    spec_id: str; run_id: str              # run_id → MCP resource testlab://runs/{id}
    estimate: RateEstimate
    errors: int                            # collection/infra errors, NOT counted as failures
    fingerprints: dict[str, int]           # fingerprint → count
    duration_s: float; image_digest: str

class Verdict(BaseModel):
    hypothesis_id: str; status: Literal["confirmed", "refuted", "inconclusive"]
    p_value: float | None; deterministic: bool; experiment_id: str

class SupervisorDecision(BaseModel):
    action: Literal["experiment", "combine", "find_polluter", "propose_fix", "report"]
    hypothesis_ids: list[str]
    rationale: str               # short, user-facing; NOT hidden reasoning
```

---

## 3. LangGraph workflow

### 3.1 State

```python
class InvestigationState(TypedDict):
    investigation_id: str
    request: InvestigationRequest              # repo, target, budget
    intake: IntakeResult | None
    triage: TriageReport | None
    history: HistoryReport | None
    similar_cases: list[PastCase]
    evidence: Annotated[list[CodeEvidence], add]
    hypotheses: Annotated[dict[str, Hypothesis], merge_by_id]   # custom reducer
    pending: list[ExperimentSpec]
    results: Annotated[list[ExperimentResult], add]             # parallel writers
    verdicts: Annotated[list[Verdict], add]
    reproduction: ReproRecipe | None
    fix: FixProposal | None
    fix_verification: FixVerification | None
    approvals: Annotated[list[ApprovalRecord], add]
    budget_used: BudgetUsage                   # runs, llm_calls, wall time
    iteration: int
    status: InvestigationStatus
    errors: Annotated[list[NodeError], add]
```

**Why reducers matter.** Three experiment runners finish at the same super-step and each
returns `{"results": [r]}`. Without `Annotated[list, add]`, the last write would overwrite the
others. With it, LangGraph concatenates them. `merge_by_id` lets the Verifier update the status of
`H3` without rewriting the whole hypothesis dict.

### Diagram 3 — Workflow graph (nodes, edges, conditional routing)

```mermaid
flowchart TD
  START((START)) --> intake
  intake -->|"ok"| fanout{{"fan-out"}}
  intake -->|"invalid repo / target"| report
  fanout --> triage & history & forensics
  triage --> join
  history --> join
  forensics --> join
  join["join (waits for all 3)"] --> gate_broken{"baseline ≥ 95% fail?"}
  gate_broken -->|"yes: broken, not flaky"| report
  gate_broken -->|"no"| supervisor

  supervisor -->|"experiment / combine / find_polluter"| designer
  supervisor -->|"propose_fix"| fixer
  supervisor -->|"report"| report
  supervisor -->|"budget exhausted"| budget_gate

  designer -->|"Send() × N"| runner["runner (parallel)"]
  runner --> verifier
  verifier --> supervisor

  budget_gate["approval: extend budget? (interrupt)"] -->|"approved"| supervisor
  budget_gate -->|"rejected"| report

  fixer -->|"FixProposal"| fixverify["fix verifier"]
  fixer -->|"needs_evidence"| supervisor
  fixverify -->|"verified"| approval["approval: apply patch? (interrupt)"]
  fixverify -->|"failed (≤2 attempts)"| fixer
  fixverify -->|"failed 3×"| report
  approval -->|"approve"| apply["apply_patch via MCP"] --> report
  approval -->|"reject"| report
  report --> END((END))
```

### 3.2 How each LangGraph feature is used

| Feature | Where | How |
|---|---|---|
| `StateGraph` | whole workflow | `StateGraph(InvestigationState)` |
| Nodes | every box above | plain async functions `async def node(state) -> dict` that return partial updates |
| Edges | fixed transitions | `add_edge("runner", "verifier")` |
| Conditional routing | after `intake`, `join`, `supervisor`, `fixer`, `fixverify`, gates | `add_conditional_edges("supervisor", route_supervisor, {...})` |
| Parallel execution (static) | triage ∥ history ∥ forensics | three edges out of `intake`; LangGraph runs them in one super-step and the join node waits for all |
| Parallel execution (dynamic) | experiments | router returns `[Send("runner", spec) for spec in pending]`, so the number of parallel branches is decided at runtime |
| Shared state | blackboard | reducers (`add`, `merge_by_id`) |
| Checkpointing | every super-step | `AsyncSqliteSaver` with `thread_id = investigation_id` |
| Interrupts / HITL | `budget_gate`, `approval` | `decision = interrupt({...payload...})`; resumed with `Command(resume={...})` |
| Retry | `runner`, LLM nodes | node-level `RetryPolicy` for transient errors (MCP transport, Ollama timeout) |
| Workflow recovery | backend restart | re-invoke `graph.ainvoke(None, config)` for `thread_id`s whose status is `running` |
| Streaming | live UI | `graph.astream(..., stream_mode=["updates", "custom"])`; nodes emit fine-grained events with `get_stream_writer()` |

**A subtlety of interrupts to remember.** When a graph resumes after `interrupt()`, LangGraph
**re-executes the interrupted node from its start**. Anything before the `interrupt()` call
therefore runs twice. Approval nodes are kept side-effect-free up to the interrupt; the actual
`apply_patch` is a separate node that runs after.

**Loop guard.** `supervisor` increments `iteration`. Routing forces `report` once
`iteration > 8` or the budget is exhausted and rejected. This prevents infinite agent loops.

### 3.3 Inside an LLM agent (the tool loop)

Each tool-using agent runs a bounded loop:

```text
1. context = ContextBuilder.for_agent(name, state)          # §6: minimal slice
2. tools   = hub.tools_for(agent=name)                      # discovered + allowlisted
3. repeat up to max_steps:
     out = llm.structured(AgentStep schema, context, tools) # {"tool": ..., "args": ...} | {"final": ...}
     if out.final: validate against output schema → return
     validate out.args against tools[out.tool].inputSchema  (jsonschema)
        ✗ → feed the validation error back, retry (max 2), count as a tool-selection error
     result = await hub.call(name, out.tool, out.args)      # permission check inside
     context.append(compact(result))                        # summarised, not raw
4. step limit reached → return a partial result with status "incomplete"
```

**Why not native function-calling?** Ollama does support tool calls, but 4–8B models on
CPU are unreliable at them. Asking for one JSON object that matches a schema
(Ollama's `format` = JSON schema) and validating it ourselves is more robust, and it shows
every step of the tool-use mechanism instead of hiding it. The Phase 7 model check
compares both approaches; whichever is more reliable is used, behind the same interface.

---

## 4. MCP layer

### 4.1 Concepts: API vs function calling vs MCP

| Concept | What it is | In Heisenbug |
|---|---|---|
| **Traditional API** | A fixed contract that a programmer codes against (`GET /runs/42`) | FastAPI ↔ React |
| **Function calling** | An LLM *emits* a structured request naming a function; *your code* executes it. The tool list is hard-coded in the app | The LLM output `{"tool":..., "args":...}` in §3.3 |
| **MCP server** | A separate process exposing **tools** (actions), **resources** (readable data by URI) and **prompts** (templates) over JSON-RPC 2.0, with a self-describing schema | `testlab`, `codeintel`, `cihistory`, `mcp-server-git` |
| **MCP client** | One connection (session) to one server: handshake, discover, call | One `ClientSession` per server, owned by the hub |
| **MCP host** | The application that owns clients and decides what the model may see and do | The Heisenbug backend |

MCP standardises the **discovery and execution** side of function calling. The app does not
need to know in advance which tools exist; it asks every server at runtime (`tools/list`) and
gets names, descriptions and JSON schemas.

### Diagram 4 — MCP architecture

```mermaid
flowchart LR
  subgraph Host["MCP host: Heisenbug backend"]
    AG["Agents"] --> HUB["MCPHub<br/>registry + permission policy"]
    HUB --> C1["ClientSession<br/>cihistory"]
    HUB --> C2["ClientSession<br/>codeintel"]
    HUB --> C3["ClientSession<br/>git"]
    HUB --> C4["ClientSession<br/>testlab"]
  end
  C1 <-- "JSON-RPC over stdio" --> S1["cihistory server<br/>MCPServer"]
  C2 <-- "JSON-RPC over stdio" --> S2["codeintel server<br/>MCPServer"]
  C3 <-- "JSON-RPC over stdio" --> S3["mcp-server-git<br/>(reference server)"]
  C4 <-- "JSON-RPC over Streamable HTTP" --> S4["testlab server<br/>MCPServer"]
  S1 --> DB[("app.db: ci tables")]
  S2 --> R[["repo files"]]
  S3 --> R
  S4 --> D["Docker Engine"]
```

### 4.2 Lifecycle of one tool call

```mermaid
sequenceDiagram
  autonumber
  participant A as Forensics agent
  participant H as MCPHub
  participant C as ClientSession(codeintel)
  participant S as codeintel server
  Note over H,S: at startup
  H->>S: spawn subprocess (stdio)
  C->>S: initialize {protocolVersion, capabilities, clientInfo}
  S-->>C: {serverInfo, capabilities: tools/resources/prompts}
  C->>S: notifications/initialized
  C->>S: tools/list
  S-->>C: [{name, description, inputSchema, annotations}, ...]
  H->>H: registry["codeintel.scan_nondeterminism"] = schema
  Note over A,S: during an investigation
  A->>H: tools_for("forensics")
  H-->>A: allowlisted tool schemas
  A->>A: LLM picks tool + builds args
  A->>H: call("scan_nondeterminism", {"paths":["tests/test_cache.py"]})
  H->>H: permission check, jsonschema validation, trace start
  C->>S: tools/call {name, arguments}
  S-->>C: {content:[...], structuredContent:{...}, isError:false}
  H->>H: trace end (duration, size), redact
  H-->>A: compact result
```

### 4.3 Server catalogue

#### `testlab` (custom, Streamable HTTP)

| Tool | Purpose | Annotations |
|---|---|---|
| `list_perturbations()` | All perturbation kinds with a JSON schema for each one's params | readOnly |
| `collect_tests(selection?)` | `pytest --collect-only` **inside the sandbox** (collection imports user code, which must never run on the host) | readOnly |
| `run_experiment(target, perturbations, runs, preceding?, timeout_s, network=false)` | Run N repetitions; returns `RateEstimate`, fingerprints, `run_id`; **streams progress** | readOnly wrt repo; `network=true` → approval |
| `find_polluter(target, candidates, max_runs)` | Delta-debugging bisection over preceding tests | readOnly |
| `verify_patch(target, diff, perturbations, runs, baseline_runs)` | Apply diff to a sandbox copy, then run | readOnly wrt repo |

Resources: `testlab://runs/{run_id}` (full JSON report), `testlab://runs/{run_id}/log` (truncated stdout).

#### `codeintel` (custom, stdio)

| Tool | Purpose | Annotations |
|---|---|---|
| `get_test_context(nodeid)` | Test source, resolved fixtures (incl. `conftest.py` chain), imports | readOnly |
| `scan_nondeterminism(paths)` | AST rules: clock, random, unseeded numpy, `set` order, env reads, sleeps, sockets, file paths, module globals mutated | readOnly |
| `find_shared_state(nodeid)` | Module-level names written by *other* tests and read by this one | readOnly |
| `read_source(path, start, end)` | Bounded file read, confined to the repo root | readOnly |
| `search_code(pattern, glob?)` | Regex search with a result cap | readOnly |
| `apply_patch(diff)` | Apply a verified diff to the working tree | **destructive → approval only** |

Resources: `repo://tree`, `repo://file/{path}`.
Prompts: `hypothesis_from_findings`, `fix_for_category(category)`.

#### `cihistory` (custom, stdio)

| Tool | Purpose |
|---|---|
| `ingest_junit(path)` | Parse JUnit XML into run rows |
| `flake_stats(nodeid)` | Pass/fail counts, Wilson interval, fingerprints, first-seen-flaky |
| `rank_flaky_tests(limit)` | Ranking by flake rate × duration |
| `get_test_history(nodeid, limit)` | Raw history |

Resource: `ci://tests/{nodeid}`.

#### `git` (third-party reference server `mcp-server-git`, stdio)

Only read tools are allowlisted (`git_log`, `git_show`, `git_status`, `git_diff`). Its write
tools (`git_commit`, `git_reset`, …) are **discovered but denied** by the policy. That is a
good demo of the permission layer. Its `git_log` cannot filter by path (checked in Phase 11),
so `codeintel` has a small `log_for_path` tool. `repo_path` is bound by the host: the LLM
never chooses which repository git reads.

### 4.4 Permission policy (`config/permissions.yaml`)

```yaml
default: deny
agents:
  forensics:   [codeintel.get_test_context, codeintel.scan_nondeterminism,
                codeintel.find_shared_state, codeintel.read_source, codeintel.search_code]
  history:     [git.git_log, git.git_show]
  designer:    [testlab.list_perturbations]
  runner:      [testlab.run_experiment, testlab.find_polluter]
  triage:      [cihistory.flake_stats, testlab.run_experiment, testlab.collect_tests]
  fixer:       [codeintel.read_source, codeintel.get_test_context]
  fix_verifier: [testlab.verify_patch]
  applier:     [codeintel.apply_patch]
require_approval:
  - tool: codeintel.apply_patch
  - tool: testlab.run_experiment
    when: {network: true}
```

The hub enforces three layers: **allowlist**, then **schema validation**, then **approval rule**.
Server-side checks (path confinement, Docker limits) still apply, because the client is not
the only line of defence.

### 4.5 Error semantics

| Failure | MCP shape | Hub behaviour |
|---|---|---|
| Tool ran but failed (bad nodeid) | result with `isError: true` | returned to the agent as an observation; the agent can correct itself |
| Unknown tool / invalid params | JSON-RPC error | counted as a tool-selection error; the agent gets the message once, then the step fails |
| Transport broken (process died, HTTP down) | exception in client | reconnect with backoff (3×), then node-level `RetryPolicy`, then the node error is recorded |
| Timeout | client-side timeout | as above; long runs use progress notifications to show they are still alive |

---

## 5. Sandbox (testlab internals)

```text
host repo (read-only bind mount) ──► /src
container:
  cp -r /src /work            # tmpfs-backed; tests may write files
  [verify_patch] git apply diff in /work
  for i in 1..N:
      env: PYTHONHASHSEED, TZ, LC_ALL, HB_* (perturbation config)
      python -m pytest -p hb_plugin <preceding...> <target> --junitxml /out/run_i.xml
  emit JSON summary
```

- **Image:** `heisenbug-sandbox:py3.12`: Python, pytest, pytest-xdist, `time-machine`,
  and `hb_plugin`, a ~150-line pytest plugin that applies perturbations from `HB_*` env vars
  (forced order, `random`/`numpy` seeds, frozen/shifted clock, in-process repeat).
- **Dependencies of the target repo:** installed once per investigation into a cached image layer
  (`pip install -r requirements.txt`), with network enabled **only for that build step**.
- **Limits:** `network_mode=none`, `mem_limit=1g`, `nano_cpus` (2 CPUs default, lower for the
  `ASYNC_TIMING` throttle experiment), `pids_limit=256`, non-root user, `auto_remove`, hard timeout.
- **One container per experiment, one fresh pytest process per repetition.** This avoids state
  leaking between repetitions, except in `RESOURCE_LEAK`/in-process experiments, where leaking
  is the point.
- **Failure vs error:** a test *failing* counts toward the rate. Collection errors, timeouts and
  container crashes are `errors` and are never counted as failures.
- **Fingerprint:** `sha1(exception type + message with numbers/paths/hex normalised + top 3 frames
  in user code)`.

**Windows note.** Docker Desktop on Windows mounts `C:\...` paths through WSL2. The project lives
in a OneDrive-synced folder; if OneDrive locks files during mounts, the Flaky Zoo can be moved
outside OneDrive. This will be checked in Phase 8.

---

## 6. Memory and context engineering

### Diagram 5 — Memory architecture

```mermaid
flowchart TB
  subgraph Working["Working memory (per agent step)"]
    CTX["ContextBuilder slice<br/>≤ ~3k tokens"]
  end
  subgraph Short["Short-term: investigation state"]
    ST["LangGraph state<br/>hypotheses, results, verdicts"]
    SUM["step summaries<br/>(compacted tool results)"]
  end
  subgraph Persist["Persistent workflow state"]
    CK[("checkpoints.db")]
  end
  subgraph Long["Long-term memory"]
    KB[("kb_cases: confirmed root causes,<br/>fingerprints, fixes, embeddings")]
    TR[("traces / experiments")]
  end
  EMB["nomic-embed-text via Ollama"]

  ST --> CTX
  SUM --> CTX
  ST <--> CK
  ST -- "on report: confirmed case" --> KB
  KB -- "top-k similar cases at intake" --> ST
  EMB --- KB
  ST --> TR
```

| Layer | Lifetime | Storage | Used for |
|---|---|---|---|
| Working | one LLM call | prompt | exactly what this agent needs now |
| Short-term | one investigation | LangGraph state | blackboard between agents |
| Persistent workflow | until deleted | `checkpoints.db` | resume, time-travel, HITL pauses |
| Long-term | across investigations | `app.db` (`kb_cases`, traces) | priors for hypotheses, evaluation, history UI |

### 6.1 Context engineering rules

1. **Per-agent context packs.** `ContextBuilder.for_agent(name, state)` selects fields:
   the Supervisor sees the hypothesis board and verdict table (no code). Forensics sees code
   evidence and the test context (no experiment logs). The Fix Proposer sees the *confirmed*
   hypothesis, its evidence and the reproduction recipe only.
2. **References instead of payloads.** Agents pass IDs (`E7`, `X12`, `run_id`). Full data stays
   in state or in MCP resources and is fetched only if needed.
3. **Compaction at the source.** Tool results are summarised by deterministic code (counts,
   fingerprints, first N lines), not by the LLM.
4. **Hard budgets.** `num_ctx = 8192` for Ollama, about 3k tokens per context pack, truncation
   ordered by relevance.
5. **No chain-of-thought storage.** Agents output a short `rationale` field designed for users.
   That is what the UI shows.

### 6.2 Is RAG justified here?

Partly, and in a narrow form. When an investigation starts, the test source and failure
fingerprints are embedded (`nomic-embed-text`) and the top-3 most similar **confirmed** past
cases are retrieved. They raise the priors of matching hypotheses and give the Fix Proposer an
example of a fix that worked before. The knowledge base holds hundreds of rows, not millions,
so **brute-force cosine similarity over NumPy arrays stored in SQLite** is enough. Chroma or Qdrant would
add a service with no benefit at this scale; the storage sits behind a small interface so it can be swapped.

---

## 7. Persistence

Two SQLite files:
- `checkpoints.db`, owned by the LangGraph `AsyncSqliteSaver`.
- `app.db`, our schema, managed with SQLAlchemy 2.0 and Alembic.

| Table | Key columns |
|---|---|
| `investigations` | id, repo_path, target, status, created_at, finished_at, root_cause, deterministic, budget_json, report_json |
| `hypotheses` | id, investigation_id, category, statement, prior, status, p_value |
| `experiments` | id, investigation_id, hypothesis_id, spec_json, runs, failures, errors, duration_s, run_id, image_digest |
| `approvals` | id, investigation_id, kind, payload_json, decision, comment, decided_at |
| `events` | id, investigation_id, ts, type, node, agent, payload_json (redacted) |
| `llm_calls` | id, investigation_id, agent, model, prompt_tokens, completion_tokens, latency_ms, ok, retry_of |
| `mcp_calls` | id, investigation_id, agent, server, tool, args_json (redacted), is_error, duration_ms, result_bytes, retry_of |
| `ci_runs` | id, nodeid, outcome, duration_s, fingerprint, commit, run_at, source_file |
| `kb_cases` | id, investigation_id, category, test_signature, fingerprint, fix_diff, embedding BLOB |
| `eval_runs` / `eval_cases` | eval id, case id, expected, predicted, reproduced, fix_verified, llm_calls, duration |

The `events` table drives both the live UI and the history replay.

---

## 8. Backend API and the live event stream

### Endpoints

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/investigations` | `{repo_path, target, budget}` → `202 {id}` (queued) |
| GET | `/api/investigations` | list with filters |
| GET | `/api/investigations/{id}` | state snapshot (from checkpoint) + summary |
| GET | `/api/investigations/{id}/events` | **SSE** live stream; `?since=<event_id>` replays first |
| POST | `/api/investigations/{id}/resume` | `{decision: "approve"|"reject", comment}` resumes an interrupt |
| POST | `/api/investigations/{id}/cancel` | cooperative cancel |
| POST | `/api/ci/junit` | upload JUnit XML (forwarded to `cihistory.ingest_junit`) |
| GET | `/api/ci/flaky` | ranked flaky tests |
| GET | `/api/mcp/servers` | discovered servers, tools, schemas, resources, prompts, health |
| GET | `/api/investigations/{id}/trace` | LLM + MCP call records |
| POST/GET | `/api/eval/runs` | start / read evaluation runs |
| GET | `/api/health` | Ollama, Docker, MCP servers status |

Request bodies use Pydantic models; invalid input returns `422`. Repository paths are validated
against a configurable allowlist of roots.

### SSE event types

`investigation_queued`, `node_started`, `node_finished`, `agent_step`, `llm_call`,
`mcp_call`, `experiment_started`, `experiment_progress`, `experiment_finished`,
`hypothesis_updated`, `verdict`, `interrupt`, `resumed`, `error`, `investigation_finished`.

```json
{"id": 412, "type": "mcp_call", "ts": "2026-11-26T10:02:11Z", "investigation_id": "inv_8f2",
 "agent": "forensics", "server": "codeintel", "tool": "scan_nondeterminism",
 "args": {"paths": ["tests/test_cache.py"]}, "duration_ms": 84, "is_error": false,
 "result_summary": "3 findings: module_global_mutated×2, set_iteration×1"}
```

**Why SSE instead of WebSockets?** Traffic is one-way (server to browser), SSE runs over plain
HTTP, and the browser's `EventSource` reconnects automatically (resuming with `Last-Event-ID`).
Approvals are ordinary POSTs.

### Diagram 6 — Data flow

```mermaid
flowchart LR
  U["User"] -->|"POST /investigations"| API
  API -->|"insert row"| DB[("app.db")]
  API -->|"enqueue"| Q["runner queue"]
  Q --> G["LangGraph"]
  G -->|"state per step"| CK[("checkpoints.db")]
  G -->|"tool calls"| HUB["MCPHub"] -->|"JSON-RPC"| MCP["MCP servers"]
  MCP -->|"containers"| DK["Docker"]
  G -->|"prompts"| OL["Ollama"]
  G -->|"events"| BUS["EventBus"]
  HUB -->|"mcp_call events"| BUS
  BUS -->|"persist"| DB
  BUS -->|"SSE"| UIX["React UI"]
  UIX -->|"POST /resume"| API -->|"Command(resume)"| G
```

---

## 9. Frontend (React)

**Stack:** Vite 8, React 19, TypeScript, React Router, TanStack Query (server state),
`@xyflow/react` (React Flow, workflow graph), native `EventSource` (SSE), Tailwind CSS.
Exact versions are pinned in Phase 7.

| Page | Contents |
|---|---|
| **New investigation** | repo path, target (with collected-test autocomplete), budget sliders |
| **Investigation (live)** | graph that highlights the active node; hypothesis board (status, rates, CIs); experiments table with progress bars; MCP call inspector (args/result/duration); approval panel with diff viewer; final report |
| **History** | past investigations, filter by status and category; opening one replays its events |
| **CI triage** | upload JUnit, ranked flaky tests, "investigate" button |
| **MCP servers** | live discovery view: servers → tools → schemas → resources → prompts |
| **Evaluation** | per-category accuracy, reproduction rate, confusion matrix, LLM calls, time |

**State model.** The UI keeps no investigation logic of its own. It folds the SSE event stream into a
view model (`useInvestigationStream(id)` hook = reducer over events), so a live view and a
replayed historical view are the same code.

---

## 10. Observability and evaluation

- **Tracing:** every node, LLM call and MCP call opens a span (OpenTelemetry SDK) with
  `investigation_id`, `agent`, `tool`/`model`, duration, status, and retry links. Spans go to
  (a) the `events`/`llm_calls`/`mcp_calls` tables for the UI, and (b) optionally Jaeger over OTLP.
- **Token usage:** taken from Ollama's response fields (`prompt_eval_count`, `eval_count`).
- **Redaction:** a single `redact()` applied at the hub and logger. It masks env values,
  anything matching token/key patterns, and paths outside the repo root.
- **Evaluation harness** (`eval/run.py`): iterates over Flaky Zoo cases (`cases.yaml` with ground
  truth), runs full investigations with approvals auto-answered by policy, and writes `eval_runs`.
  Metrics:

| Metric | Computed from |
|---|---|
| root-cause accuracy, confusion matrix | `expected` vs `investigations.root_cause` |
| reproduction rate | `deterministic` flag on confirmed verdicts |
| false-flake rate | control (stable) cases ending in anything except "no flakiness found" |
| fix verification pass rate | `fix_verification.passed` |
| tool selection accuracy | `mcp_calls` vs expected tool set per category, plus schema-validation failures |
| reliability | investigations finished without unrecovered error |
| cost | LLM calls, tokens, container runs, wall time |

---

## 11. Failure handling and recovery

### Diagram 7 — Failure recovery

```mermaid
flowchart TD
  F{"failure type"}
  F -->|"LLM returns invalid JSON / schema mismatch"| L1["re-prompt with validation error (≤2)"]
  L1 -->|"still invalid"| L2["deterministic fallback<br/>(e.g. test hypotheses by prior order)"]
  F -->|"MCP isError result"| M1["return as observation to agent"]
  F -->|"MCP transport down"| M2["hub reconnect + backoff (3×)"]
  M2 -->|"still down"| M3["node RetryPolicy"]
  M3 -->|"exhausted"| FAILR["status = failed_recoverable<br/>checkpoint kept"]
  F -->|"sandbox timeout / crash"| S1["experiment marked error<br/>(not counted as failure)"]
  S1 --> S2["supervisor may rerun or skip"]
  F -->|"Ollama down"| M3
  F -->|"backend process killed"| R1["on startup: find status=running"]
  R1 --> R2["graph.ainvoke(None, thread_id)<br/>resume from last checkpoint"]
  F -->|"budget exhausted"| B1["interrupt → human"]
  FAILR -->|"user clicks Resume"| R2
```

| Guarantee | Mechanism |
|---|---|
| No lost work beyond one step | checkpoint after every super-step |
| No duplicated destructive action | `apply_patch` is its own node after the interrupt, and is idempotent (checks whether the diff is already applied) |
| No infinite loops | iteration cap, step caps per agent, run budget |
| No fake results | runner errors are `errors`, never failures; verdicts come only from the statistics code |

---

## 12. End-to-end trace of one request

Example: the Flaky Zoo test `tests/test_cache.py::test_user_absent`, which is polluted by
`test_login_sets_user`.

| # | Component | What happens | Data |
|---|---|---|---|
| 1 | React | user submits the form | `POST /api/investigations {repo, target, budget:{runs:400}}` |
| 2 | FastAPI | validates, inserts `investigations` row, enqueues | `202 {"id":"inv_8f2"}` |
| 3 | React | opens `EventSource(/api/investigations/inv_8f2/events)` | — |
| 4 | Runner | `graph.astream(initial_state, {"configurable":{"thread_id":"inv_8f2"}})` | checkpoint #1 |
| 5 | intake | `testlab.collect_tests` (HTTP MCP) → container runs `pytest --collect-only` | 41 node ids |
| 6 | fan-out | triage ∥ history ∥ forensics in one super-step | — |
| 6a | triage | `cihistory.flake_stats` → 7/200 CI failures; `testlab.run_experiment(baseline, runs=30)` → 0/30 | `RateEstimate` |
| 6b | history | LLM picks `git.git_log` → flakiness began after commit `a1c9` "add login cache" | `HistoryReport` |
| 6c | forensics | `codeintel.scan_nondeterminism` → `module_global_mutated` (CACHE); `find_shared_state` → `CACHE` written by `test_login_sets_user`; LLM writes H1 ORDER_POLLUTION (prior 0.8), H2 HASH_ORDER (0.1) | `Hypothesis[]`, `CodeEvidence[]` |
| 7 | KB | similar past case retrieved (cosine 0.83, ORDER_POLLUTION) → H1 prior raised | — |
| 8 | supervisor | decision `find_polluter` on H1, `experiment` on H2 | `SupervisorDecision` |
| 9 | designer | builds X1 (`find_polluter`), X2 (`hash_seed` sweep 0..29) using schemas from `list_perturbations` | `ExperimentSpec[]` |
| 10 | runner ×2 | `Send` → two parallel branches → testlab containers; progress events stream to the UI | `ExperimentResult[]` |
| 11 | verifier | X1: 30/30 fail with polluter first (p ≈ 1e-17, deterministic); X2: 0/30 → H1 confirmed, H2 refuted | `Verdict[]` |
| 12 | supervisor | `propose_fix` | — |
| 13 | fixer | reads context and the `fix_for_category` prompt → diff: autouse fixture that clears `CACHE` | `FixProposal` |
| 14 | fixverify | `testlab.verify_patch` → 0/50 under polluter order, 0/20 baseline | `FixVerification(passed)` |
| 15 | approval | `interrupt()` → SSE `interrupt` → UI shows diff and stats | checkpoint (paused) |
| 16 | React | user clicks Approve → `POST /resume {"decision":"approve"}` | `Command(resume=...)` |
| 17 | apply | `codeintel.apply_patch` (permission: approved) | patched working tree |
| 18 | report | LLM writes the summary; KB stores the case + embedding; `investigation_finished` | `FinalReport` |

Every row above appears in the UI's trace view with its timestamps and IDs.

---

## 13. Component cards

### LangGraph orchestrator
- **What:** a state-machine runtime for LLM workflows: typed state, nodes, edges, checkpoints.
- **Why:** the investigation is a loop with parallel branches, pauses for humans, and needs crash recovery.
- **How internally:** runs in "super-steps" (a Pregel/BSP model). In each step, all triggered nodes run in parallel, their updates are merged through reducers, the checkpoint is saved, and the next set of nodes is chosen by the edges.
- **Communicates via:** state updates; `Send` for dynamic fan-out; `interrupt`/`Command` for humans.
- **On failure:** the node raises → RetryPolicy → the error is recorded; state stays at the last checkpoint and can be resumed.
- **Alternatives:** CrewAI (role-based, less control over loops and state); AutoGen / Microsoft Agent Framework (conversation-centred); hand-written asyncio (no checkpointing or interrupts).
- **Chosen because:** explicit control flow plus built-in persistence and HITL, which is exactly the hard part of this product.

### MCP hub and servers
- **What:** the integration layer. Every external capability is a discoverable, schema-described tool.
- **Why:** it decouples agents from tool implementations; third-party servers (git) plug in unchanged; it is the security boundary.
- **How:** JSON-RPC 2.0 messages over stdio pipes or HTTP: initialize handshake, capability negotiation, `tools/list`, `tools/call`, `resources/read`, `prompts/get`, progress notifications.
- **On failure:** see §4.5.
- **Alternatives:** direct Python calls (no discovery or isolation); plain REST microservices (no standard discovery or schemas for LLMs).

### testlab sandbox
- **What:** a reproducible, isolated environment for running tests under controlled changes.
- **Why:** reproducing failures is the whole point, and running untrusted test code on the host is unsafe.
- **How:** Docker SDK → container per experiment, with `hb_plugin` applying the perturbations.
- **On failure:** errors are separated from failures; containers are always removed; hard timeouts.
- **Alternatives:** subprocess on the host (unsafe, not isolated); VMs (too heavy for this laptop).

### LLM gateway
- **What:** one async client for Ollama: structured output, retries, token accounting, tracing.
- **Why:** a single place for model choice (`HB_MODEL`), timeouts and JSON-schema validation.
- **Alternatives:** LangChain `ChatOllama`. It could be used too, but a thin gateway makes every byte of the request visible, which supports the learning goal.

### Statistics module
- **What:** Wilson intervals, one-sided Fisher exact test, the decision rules from PRD §8.
- **Why:** verdicts must be deterministic and testable; the LLM never decides truth.
- **Alternatives:** Bayesian beta-binomial (a possible later upgrade).

### Backend (FastAPI)
- **What:** HTTP API, background runner, SSE, persistence.
- **Why:** async-native, Pydantic validation, and you already know it.

### Frontend (React)
- **What:** the dashboard that shows the investigation as it happens and lets you approve or reject.
- **Why React over Streamlit:** real-time graph animation, a fine-grained event-driven UI, and a widely used industry skill.

---

## 14. Repository layout (planned)

```text
Multi_agent_project/
├─ docs/                    PRD.md, ARCHITECTURE.md, phase notes
├─ backend/
│  ├─ heisenbug/
│  │  ├─ api/               FastAPI routers, SSE
│  │  ├─ graph/             state.py, nodes/, routing.py, build.py
│  │  ├─ agents/            history.py, forensics.py, supervisor.py, designer.py, fixer.py
│  │  ├─ mcp_hub/           hub.py, policy.py, registry.py
│  │  ├─ llm/               gateway.py, schemas.py
│  │  ├─ memory/            context.py, kb.py, embeddings.py
│  │  ├─ stats/             decisions.py
│  │  ├─ observability/     tracing.py, redact.py, events.py
│  │  ├─ db/                models.py, session.py, migrations/
│  │  └─ config.py          pydantic-settings, env-based
│  └─ tests/
├─ mcp_servers/
│  ├─ testlab/              server.py, sandbox.py, perturbations.py, polluter.py
│  ├─ codeintel/            server.py, scanners/, fixtures.py
│  └─ cihistory/            server.py, junit.py
├─ sandbox/                 Dockerfile, hb_plugin/
├─ flaky_zoo/               planted flaky tests + cases.yaml (ground truth)
├─ eval/                    run.py, metrics.py
├─ frontend/                Vite React app
├─ config/                  permissions.yaml
├─ docker-compose.yml       testlab, jaeger (optional)
├─ pyproject.toml
└─ .env.example
```
