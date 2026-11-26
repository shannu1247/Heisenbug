# Heisenbug in Simple Words

This file explains the whole project in easy English.
The other two files ([PRD.md](PRD.md) and [ARCHITECTURE.md](ARCHITECTURE.md)) are the
exact technical plans. Read this file first. Then those files will make sense.

---

## 1. The problem

A **test** is a small piece of code that checks if your program works.

A **flaky test** is a test that sometimes passes and sometimes fails,
**even when nobody changed the code**.

Example: a test passes 97 times and fails 3 times. Nobody knows why.

Why is this bad?
- Developers stop trusting the tests.
- Teams press "run again" until it passes. This wastes time and money.
- Sometimes the flaky test is hiding a real bug.

Finding the cause by hand is hard. The failure is rare. The clues are in many places.

## 2. What Heisenbug does

Heisenbug is like a **team of detectives** for flaky tests.

1. It looks at the test code and finds suspicious things.
2. It makes guesses about the cause. We call a guess a **hypothesis**.
3. It runs **experiments** to check each guess.
4. When an experiment makes the test fail **every time**, we have found the cause.
5. It writes a fix, and tests the fix many times.
6. It asks **you** before changing your code.

The big rule: **Heisenbug never says "this is the cause" without proof.**
The proof is an experiment you can run again yourself.

## 3. The 10 common causes of flaky tests

| Cause | Simple meaning | Experiment that proves it |
|---|---|---|
| Test order | Test A leaves "dirt" behind. Test B fails if it runs after A. | Run B right after A. Run B alone. Compare. |
| Time | Test uses the current time. It fails at midnight or month end. | Pretend the clock says 23:59:59. |
| Timezone / language | Test works in India time, fails in US time. | Change the timezone setting. |
| Randomness | Test uses random numbers. Some numbers break it. | Try many fixed "random seeds". |
| Set order | Python sets have no fixed order. Test expects one. | Change Python's hash seed. |
| Slow computer | Test waits a fixed time with `sleep`. On a slow machine, that is not enough. | Give the test less CPU power. |
| Running in parallel | Two tests use the same file or port at the same time. | Run tests in parallel on purpose. |
| Leaks | Test does not close files. After many runs, things break. | Repeat the test many times in one process. |
| Environment | Test reads a setting from the computer. | Change those settings. |
| Network | Test talks to the internet. | Turn the network off. |

## 4. The detective team (the agents)

An **agent** = an LLM (AI model) that can **decide what to do next** and **use tools**.

We only use an agent where thinking is needed.
Simple jobs (running tests, doing maths) are normal code. Normal code is faster and never "imagines" things.

| Team member | Is it AI? | Job |
|---|---|---|
| **Supervisor** | Yes | The team leader. Looks at all guesses and results. Decides what to test next, and when to stop. |
| **Code Forensics** | Yes | Reads the test code. Finds clues. Makes guesses. |
| **History** | Yes | Reads git history. Finds when the flakiness started. |
| **Experiment Designer** | Yes | Turns a guess into an exact experiment. |
| **Fix Proposer** | Yes | Writes a small code fix. |
| Triage | Mostly no | Measures how often the test fails now. |
| Experiment Runner | No | Runs the experiments. |
| Statistical Verifier | No | Does the maths. Says "proved", "not proved", or "not sure yet". |
| Approval Gate | No | Stops and waits for you to say yes or no. |
| Reporter | Small AI part | Writes the final report. |

### How do they talk to each other?

They do **not** chat with each other like people.

They share one **whiteboard** (in code, this is called the **shared state**).
Each member reads from the whiteboard and writes a neat, fixed-format note on it.

Example notes:
- Forensics writes: "Guess H3: test order problem. Clue: line 12 changes a global variable."
- Designer writes: "Experiment X12: run test B after test A, 30 times."
- Runner writes: "X12 result: failed 30 out of 30."
- Verifier writes: "H3 is proved."

Because every note has a fixed format, the code can check it. Nothing gets lost in long text.

```mermaid
flowchart LR
  F["Forensics<br/>makes guesses"] --> W[("Whiteboard")]
  W --> S["Supervisor<br/>chooses next test"]
  S --> D["Designer<br/>plans experiment"]
  D --> R["Runner<br/>runs it"]
  R --> W
  W --> V["Verifier<br/>does the maths"]
  V --> W
  S --> X["Fix Proposer"]
  X --> Y(("You<br/>approve?"))
```

## 5. LangGraph: the plan the team follows

**LangGraph** is the library that runs our team. Think of it as a **flowchart that runs by itself**.

| LangGraph word | Simple meaning |
|---|---|
| **State** | The whiteboard. |
| **Node** | One box in the flowchart. One job. |
| **Edge** | An arrow. "After this box, go to that box." |
| **Conditional edge** | An arrow with a question. "If proved, go to Fix. If not, go back to Supervisor." |
| **Parallel run** | Several boxes run at the same time. Example: Triage, History and Forensics start together. |
| **Send** | The Supervisor can start 2, 3 or 5 experiments at once. It decides how many while running. |
| **Checkpoint** | A save point, like in a video game. Saved after every step. |
| **Interrupt** | "Pause and ask the human." The flow stops until you click Approve or Reject. |
| **Recovery** | If the program crashes, it loads the last save point and continues. |

One small trap to remember: after a pause, LangGraph runs the paused box again **from the start**.
So we never do anything dangerous inside the box that asks the question.
The real code change happens in the **next** box.

## 6. MCP: how agents use tools

### The idea

**MCP (Model Context Protocol)** is a standard way for AI apps to use tools.

Think of it like a **restaurant menu**:
- The **MCP server** is the kitchen. It has dishes (tools).
- The **MCP client** is the waiter. It asks the kitchen "what is on the menu?", and then places orders.
- The **host** is the restaurant (our backend). It decides which customer (agent) may order what.

### Words to know

| Word | Simple meaning |
|---|---|
| **Normal API** | A programmer writes code to call a fixed address. The AI is not involved. |
| **Function calling** | The AI says "please run function X with these inputs". Our code runs it. The list of functions is fixed in our code. |
| **MCP tool** | A function that lives in an MCP server. It comes with a description and an input form (schema). |
| **Tool discovery** | The client asks "what tools do you have?" **while the program runs**. We do not hard-code the list. |
| **Schema** | The input form. It says which inputs a tool needs and what type each one is. |
| **Resource** | Data you can read by an address, like `testlab://runs/42`. |
| **Prompt** | A ready-made instruction template that the server offers. |
| **Transport** | How messages travel. **stdio** = through a pipe between two programs on the same computer. **HTTP** = over a network address. |

### Our 4 MCP servers

| Server | What it does | How we talk to it |
|---|---|---|
| **testlab** (we build it) | Runs tests inside a safe box (Docker) with changes like "freeze the clock" | HTTP |
| **codeintel** (we build it) | Reads and scans the code for clues | stdio |
| **cihistory** (we build it) | Remembers old test results from CI | stdio |
| **git** (already exists, made by others) | Reads git history | stdio |

### One tool call, step by step

1. At start, our app starts each server and says "hello" (the **handshake**).
2. It asks each server: "list your tools". It saves the answers.
3. Later, the Forensics agent says: "I want to use `scan_nondeterminism` on `tests/test_cache.py`."
4. Our app checks 3 things:
   - Is this agent **allowed** to use this tool?
   - Do the inputs **match the form** (schema)?
   - Does this tool **need human approval**?
5. Then it sends the request to the server.
6. The server does the work and sends back the result.
7. Our app records the call in the log, hides any secrets, and gives a short summary to the agent.

### Permissions (safety)

Every agent has a list of tools it may use. Everything else is blocked.
Example: the git server also has a "commit" tool. Our app can **see** that tool but **blocks** it.
Changing your real code needs your approval, every time.

## 7. The sandbox (Docker)

Running someone's tests can be risky. The code could delete files or use the internet.

So every experiment runs inside a **Docker container**.
A container is a **sealed box**: a small, separate computer inside your computer.

Our box rules:
- It can **see** your code, but **cannot change** it (read-only). It works on a copy.
- **No internet** (unless you approve).
- Limited memory and CPU.
- It is **thrown away** after each experiment.

Inside the box, a small helper (our pytest plugin) applies the "change" for the experiment,
for example "freeze the clock" or "run test A before test B".

Important: if the box itself breaks (crash, timeout), we call that an **error**, not a test failure.
Errors never count as proof.

## 8. The maths, in simple words

We never trust a single run. We count.

- **Baseline**: run the test 30 times normally. Example: it fails 0 times.
- **Experiment**: run it 30 times with the change. Example: it fails 30 times.
- 0 out of 30 versus 30 out of 30 is a huge difference. This cannot be luck. **Proved.**

The maths tools we use (Fisher test, Wilson interval) just answer one question:
**"Could this difference be luck?"** If the answer is "almost surely not", the guess is proved.

A fix is accepted only if the test passes **50 times in a row** under the exact condition that broke it before.

The AI never makes this decision. Only the maths code does.

## 9. Memory

| Kind | Simple meaning | Where it lives |
|---|---|---|
| Working memory | What one agent sees right now | The prompt |
| Short-term memory | The whiteboard for one investigation | LangGraph state |
| Saved progress | Save points, for pause and crash | `checkpoints.db` |
| Long-term memory | Past solved cases | `app.db` |

**Using past cases.** When a new investigation starts, we look for similar solved cases from the past.
To find "similar", we turn text into numbers (an **embedding**) and compare the numbers.
If a similar past case was a "test order" problem, we try that guess first.

**Giving agents only what they need.** Small AI models get confused by too much text.
So each agent gets only its part of the whiteboard. Example: the Supervisor sees the guesses and results, but not the code.
Big data is passed as a short ID (like `X12`), not the full text.

## 10. Backend and frontend

- **Backend (FastAPI, Python)**: receives your request, runs the team, saves everything.
- **Frontend (React)**: the website you look at.
- **Live updates (SSE)**: the backend **pushes** small messages to the website as things happen.
  Like a live cricket score: you do not refresh, the score just updates.

Website pages:
- Start a new investigation.
- **Live view**: the flowchart lights up as each step runs. You see every guess, experiment and tool call.
- Approve or reject a fix.
- History of past investigations.
- Upload old CI results and see the flakiest tests.
- See all MCP servers and their tools.
- Evaluation scores.

## 11. When things go wrong

| Problem | What Heisenbug does |
|---|---|
| AI gives a badly formatted answer | Shows the AI the mistake and asks again (2 times). Then uses a simple default plan. |
| A tool says "error" | The agent sees the error and can try a different input. |
| A server stops working | Reconnects, tries 3 times, then saves and marks the investigation "can be resumed". |
| Experiment box crashes | Marked as "error", not "failure". The Supervisor can rerun it. |
| Whole program crashes | On restart, it loads the last save point and continues. |
| Budget runs out | Pauses and asks you: "Run more experiments?" |
| AI keeps looping | Hard limit of 8 rounds. Then it writes the report. |

## 12. One full story

1. You type the test name and click **Start**.
2. The backend saves it and starts the team.
3. **At the same time**: Triage runs the test 30 times (0 fails). History finds a commit called "add login cache".
   Forensics finds that test A writes into a global `CACHE` that test B reads.
4. Forensics makes guesses: "test order" (likely) and "set order" (less likely).
5. Memory finds a similar old case. "Test order" moves to the top.
6. The Supervisor says: "Test both."
7. Two experiments run **in parallel** in two sealed boxes.
8. Results: test B after test A fails 30/30. Set-order experiment: 0/30.
9. The maths says: "test order" is **proved**; "set order" is **ruled out**.
10. The Fix Proposer writes a fix: clean the `CACHE` before each test.
11. The fix is tested: 50/50 passes.
12. The program **pauses** and shows you the fix and the numbers.
13. You click **Approve**. The fix is applied to your code.
14. The report is written, and the case is saved in memory for next time.

You can watch every one of these steps on the website.
