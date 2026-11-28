# Phase 9 — The agents (in simple words)

## 1. The pieces

| File | What it is |
|---|---|
| `backend/heisenbug/domain.py` | The fixed **note formats** on the whiteboard (Hypothesis, PlannedExperiment, SupervisorDecision, ...) |
| `backend/heisenbug/llm/gateway.py` | The **only** place that talks to the AI (Groq or Ollama) |
| `backend/heisenbug/agents/base.py` | The **tool loop** used by agents that need tools |
| `backend/heisenbug/agents/supervisor.py` | Team leader: chooses the next action |
| `backend/heisenbug/agents/designer.py` | Turns guesses into concrete experiments |
| `backend/heisenbug/agents/forensics.py` | Reads code, finds clues, writes guesses |
| `backend/heisenbug/agents/history.py` | Reads git history |
| `backend/heisenbug/agents/fixer.py` | Writes a small fix |

## 2. The LLM gateway

One door to the AI. It does four jobs:

1. **Sends messages** to Groq (or Ollama), and turns the answer into one common shape.
2. **Waits and retries** when Groq says "too many requests" (the Groq library does this).
3. **Switches to the backup model** if the main model is still busy. Each model has its own limit.
4. **Records every call** (agent, model, time, tokens). The API key is never recorded.

`structured()` asks for JSON in a fixed shape. If the AI's answer is wrong, the gateway
**shows the AI its mistake** and asks again (up to 3 times). An extra `check` function can add
rules the shape cannot express, for example "only use tests that really exist".

## 3. Two kinds of agent

| Kind | Agents | How it works |
|---|---|---|
| **One-shot** (no tools) | Supervisor, Designer | One question in, one JSON answer out |
| **Tool-using** | Forensics, History, Fix Proposer | A loop: think, use a tool, look at the result, ..., submit |

### The tool loop, step by step

1. The agent gets a **small** context and a list of **allowed** tools (with their input forms).
2. The AI must call a tool every turn.
3. Before the tool runs, our code checks the inputs against the tool's form.
   **Wrong inputs never reach the tool.** The error goes back to the AI to fix.
4. To finish, the AI calls a special tool, `submit_result`. Its inputs must match the agent's
   output format. If not, the error goes back to the AI.
5. A **step limit** stops an agent that would loop forever. On its last step, the agent is told
   "submit now".
6. Big tool results are cut to 3000 characters (the free plan allows 8000 tokens per minute).

Tools come from a `ToolBox`. In Phase 11, the MCP client becomes the ToolBox.
**The agents will not change.**

## 4. Guardrails: code checks the AI

The AI suggests. **Code decides what is allowed.**

| Agent | Guardrail examples |
|---|---|
| Supervisor | Cannot "fix" without a **confirmed** cause. Cannot "find polluter" unless the cause is test order. When the budget or round limit is used up, it **reports without asking the AI at all** (saves tokens). |
| Designer | Every change must exist in the catalog and match its input form. Tests must exist. Total runs must fit the budget. |
| Forensics | One guess per cause. Ids renumbered (H1, H2...). Clues must exist. |
| Fix Proposer | A fix that skips, retries or loosens the test is rejected. Paths must stay inside the repo. |

The UI (Phase 15) will show when a guardrail changed a decision, and why.

## 5. Tests

- **19 agent tests** use a **scripted fake AI** (pre-written answers). They test our code:
  bad JSON, wrong tool inputs, unknown tools, endless loops, rate limits, guardrails.
  No internet, no cost, same result every time.
- **The live demo** (`scripts/demo_agents.py`) uses the **real** Groq AI and the **real** sandbox.

## 6. Live demo results

`python scripts/demo_agents.py order`

```text
BASELINE  fails 0/10 normally
[1] SUPERVISOR -> experiment [H1, H2]
    DESIGNER  H1: run test_login_sets_user first        SANDBOX 10/10 fail -> confirmed
    DESIGNER  H2: freeze clock at midnight              SANDBOX  0/10 fail -> inconclusive
[2] SUPERVISOR -> propose_fix [H1]
3 AI calls, about 3.5 seconds of AI time, 30 sandbox runs
```

`python scripts/demo_agents.py tz`: the Designer chose timezone `Asia/Kolkata` -> 10/10 fail
-> confirmed. The "time" guess stayed "not sure", and the Supervisor moved on to the fix.

**Why "inconclusive" and not "refuted"?** 0 failures in 10 runs does not prove much: the true
failure rate could still be up to 28%. The maths refuses to over-claim. With 30 runs it can say
"refuted". The real workflow (Phase 10) will use more runs.

## 7. A Windows bug we hit

The AI wrote a special hyphen character (`‑`). The Windows console uses an old encoding
(cp1252) and crashed while printing it. Fix: print in UTF-8. The backend will need the same care.
