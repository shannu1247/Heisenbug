# Phase 10 — LangGraph orchestration (in simple words)

## 1. What was built

| File | What it is |
|---|---|
| `backend/heisenbug/graph/state.py` | The whiteboard (state) + the request form |
| `backend/heisenbug/graph/services.py` | What every box is given: the AI, the Lab, the tool boxes |
| `backend/heisenbug/graph/nodes.py` | The boxes of the flowchart (one function each) and the arrows with questions (routers) |
| `backend/heisenbug/graph/build.py` | Connects the boxes into one LangGraph `StateGraph` |
| `mcp_servers/testlab/lab.py` | `EngineLab`: everything the sandbox can do (list tests, run, find polluter, check patch, apply patch) |
| `mcp_servers/testlab/patching.py` | A strict patch applier (all-or-nothing) |
| `mcp_servers/testlab/polluter.py` | Finds the polluting test by splitting candidates in halves |
| `scripts/run_investigation.py` | Runs a real investigation in the terminal |

## 2. The flowchart (drawn by LangGraph itself)

```mermaid
graph TD;
  START --> intake
  intake -.-> triage & history & forensics
  intake -.-> report
  triage --> join
  history --> join
  forensics --> join
  join -.-> supervisor
  join -.-> report
  supervisor -.-> designer
  supervisor -.-> polluter
  supervisor -.-> fixer
  supervisor -.-> budget_gate
  supervisor -.-> report
  designer -.-> network_gate
  designer -.-> runner
  network_gate -.-> runner
  runner --> verifier
  polluter --> verifier
  verifier --> supervisor
  fixer -.-> fix_verify
  fix_verify -.-> approval
  fix_verify -.-> fixer
  approval -.-> apply
  approval -.-> report
  apply --> report
  budget_gate -.-> supervisor
  report --> END
```

Solid arrow = always. Dotted arrow = decided by a router.

## 3. Every LangGraph feature, and where we use it

| Feature | Where | Simple meaning |
|---|---|---|
| **StateGraph + state** | whole graph | One shared whiteboard. All plain JSON, so it saves safely. |
| **Reducers** | `outcomes`, `runs_used`, `hypotheses` | Rules for merging writes that happen at the same time: lists are joined, numbers added, hypotheses merged by id. |
| **Static parallel** | triage, history, forensics | Three boxes start together. `join` waits for all three. |
| **Dynamic parallel (`Send`)** | designer → runner | The designer plans 1–4 experiments. One `Send` per experiment, all run at the same time. |
| **Conditional edges** | every router | "If confirmed, go to fixer; if the budget is gone, ask the human; ..." |
| **Context (services)** | every node | The AI, the Lab and the tools are **given** to the nodes, never global. Tests give fakes. |
| **Checkpoints** | after every step | Save points in SQLite (`data/checkpoints.db`). |
| **Interrupts** | network_gate, approval, budget_gate | Pause and ask the human. Resume with `Command(resume={"decision": "approve"})`. |
| **Retry policy** | lab nodes | A sandbox hiccup (`LabError`) is retried 3 times, waiting longer each time. |
| **Recovery** | `ainvoke(None, config)` | After a crash, a NEW program loads the save point and continues. Finished work is not redone. |
| **Custom stream events** | `runtime.stream_writer` | Live events (plan, experiment finished, decision) for the terminal now and the website later. |

### The interrupt trap (remember this)

When the graph resumes after a pause, LangGraph runs the paused box **again from its first line**.
So the boxes that ask questions (`approval`, `network_gate`, `budget_gate`) do nothing risky.
The real change to your code happens in the **next** box (`apply`), and `apply` is safe to run twice.

## 4. Three human approval gates

| Gate | When | If you say no |
|---|---|---|
| `network_gate` | An experiment wants the internet | That experiment is dropped; its hypothesis stays "inconclusive" |
| `budget_gate` | The run budget is used up, but untested hypotheses remain | The investigation reports what it has |
| `approval` | A fix passed 50 trigger runs + 20 normal runs | The fix is not applied (the report keeps it) |

## 5. Honest degradation

If a part is missing, the graph says so and goes on:
- No git tools -> "History agent skipped".
- No code tools -> "Fix step skipped" (the root cause is still found).
- The AI fails -> the Supervisor uses a simple fallback rule; History/Forensics continue without output.

## 6. Tests (70 without Docker + 9 with Docker)

`backend/tests/test_graph.py` drives the REAL graph with a fake Lab and a scripted AI:
the full path to approval and applying the fix, rejection, a broken test (0 AI calls),
an unknown target, no tools, the fix that fails 3 times (never applied), the network gate,
the budget gate, an automatic retry, and **crash recovery from a SQLite file with a new
graph object**.

## 7. Live runs: what we learned

**`order_cache`**: confirmed in 3 AI calls / 40 sandbox runs. The designer picked the polluter.

**`tz_date_vs_utc`**, first try: **inconclusive** after 10 AI calls / 220 runs. Three real
weaknesses in the design:

| Weakness | Why | Fix |
|---|---|---|
| Nothing was ever "refuted" | 0/20 vs 0/20 still allows a 16% effect (limit: 15%) | 30 runs per experiment and baseline |
| The same experiment ran 3 times | The prompt said "don't repeat"; the AI did anyway | A code guardrail rejects repeated experiments |
| It never combined two changes | Not suggested | The designer prompt now suggests combinations and revealing times |

Second try: **confirmed in 3 AI calls / 120 runs**. Two wrong guesses were refuted.

### Open problem (for a later phase)

The recipe found was "timezone = Pacific/Kiritimati". That fails only while UTC is after 10:00.
At other hours, the same recipe passes. The system called it "deterministic" because it failed
30/30 **today**. Planned fix: a **robustness check** that re-runs the recipe with the clock
frozen at a few different hours before calling it deterministic.
