# Heisenbug — Product Requirements Document

> Don't retry the flaky test. Make it fail on demand, explain why, and prove the fix.

Status: Phase 5 draft · 2026-11-26

---

## 1. Product vision

Heisenbug is a local, autonomous forensics lab for flaky tests. Given a repository and a
suspect test, a team of specialised agents forms root-cause hypotheses, runs controlled
experiments in an isolated sandbox, and only reports a cause once an experiment has
reproduced the failure on demand. Candidate fixes are accepted only after they survive
statistically meaningful re-runs under the exact condition that triggered the failure.

Every claim in a Heisenbug report is backed by an experiment ID that anyone can replay.

## 2. Problem statement

A flaky test passes and fails on the same code. Teams respond in three ways, all bad:

| Response | Cost |
|---|---|
| Retry (`pytest-rerunfailures`, CI auto-retry) | Hides real bugs (races, leaks) and burns CI minutes |
| Quarantine / skip | Coverage silently disappears |
| Investigate manually | Hours to days per test: the failure is rare (1–5%), context-dependent, and the evidence is spread across CI history, git history, test code, fixtures and the runtime environment |

Existing tools (Trunk Flaky Tests, BuildPulse, Datadog CI Visibility, FlaPy, iDFlakies)
**detect** and **quarantine**. None of them, in open source, runs the full loop:
hypothesis → controlled experiment → deterministic reproduction → verified fix.

## 3. Target users

| Persona | Need |
|---|---|
| **Platform / CI engineer** | Reduce CI reruns and quarantine backlog across a large suite |
| **QA / SDET** | Turn "it's flaky" into a concrete, reproducible defect report |
| **Application developer** | Get a minimal failing reproduction and a verified fix for the test they own |

## 4. Core use cases

| ID | Use case |
|---|---|
| UC-1 | **Investigate one test.** User gives repo path + test node ID → receives root cause, deterministic reproduction recipe, evidence, and a verified fix (or an honest "inconclusive"). |
| UC-2 | **Triage a suite.** User uploads JUnit XML history → Heisenbug ranks tests by flake rate × cost and separates *flaky* from *consistently broken*. |
| UC-3 | **Approve or reject a fix.** User reviews the proposed patch with its verification statistics and approves applying it to the working tree. |
| UC-4 | **Replay an investigation.** User opens a past investigation and inspects every agent step, MCP tool call and experiment. |
| UC-5 | **Resume after interruption.** An investigation paused for approval, or killed mid-run, continues from its last checkpoint. |
| UC-6 | **Benchmark the system.** Developer runs the evaluation harness against the Flaky Zoo corpus and gets accuracy metrics. |

## 5. Root-cause taxonomy (MVP: Python / pytest)

This taxonomy is the backbone of the product: each category maps to code signals the
agents look for and to perturbations the sandbox can apply.

| Category | Typical code signal | Perturbation that reproduces it |
|---|---|---|
| `ORDER_POLLUTION` | Module globals, class attributes, caches, singletons mutated by another test | Reverse / shuffle order; isolation run; polluter search (pairwise, then bisection) |
| `TIME` | `datetime.now()`, `time.time()`, date boundaries, DST | Freeze or shift clock (e.g. 23:59:59, month end, DST change) |
| `TIMEZONE_LOCALE` | Naive datetimes, locale-dependent formatting | `TZ`, `LANG`/`LC_ALL` sweep |
| `RANDOMNESS` | Unseeded `random`, `uuid`, `numpy.random` | Seed sweep |
| `HASH_ORDER` | Asserting on `set` order or on `str(set)` | `PYTHONHASHSEED` sweep |
| `ASYNC_TIMING` | `sleep`-based waits, thread races, asyncio without awaits | CPU throttling (`--cpus`), load injection |
| `PARALLEL_CONFLICT` | Shared temp files, fixed ports, shared DB rows | `pytest-xdist -n N` |
| `RESOURCE_LEAK` | Unclosed files/sockets, growing memory | Repeat in-process N times; lower `ulimit` |
| `ENVIRONMENT` | Reads env vars, CWD, home dir | Env / CWD perturbation |
| `EXTERNAL_DEPENDENCY` | Network calls, real services | Network disabled (default) vs. allowed (needs approval) |

Anything else is reported as `UNKNOWN` with the experiments already tried.

## 6. Functional requirements

### 6.1 Ingestion & triage
- **FR-1** Accept a local git repository path (mounted **read-only** into the sandbox).
- **FR-2** Accept a target as a pytest node ID, or "scan" mode over ingested CI history.
- **FR-3** Ingest JUnit XML files and store per-test run history.
- **FR-4** Compute per-test flake rate with a confidence interval, and classify each test as
  *stable*, *flaky*, or *broken* (fails consistently).
- **FR-5** Fingerprint failures (exception type + normalised message + top frames) so
  different failure modes of the same test are kept apart.

### 6.2 Investigation
- **FR-6** Measure a **baseline** failure rate in the sandbox before any perturbation.
- **FR-7** Generate hypotheses from the taxonomy, each with a prior, the evidence behind it
  (file/line references), and the experiment that would test it.
- **FR-8** Run independent experiments in parallel, within a configurable run budget.
- **FR-9** Decide every hypothesis status (`confirmed`, `refuted`, `inconclusive`) with a
  **deterministic statistical test** — never by LLM judgement (see §8).
- **FR-10** When several hypotheses are confirmed, resolve the conflict by combining
  experiments (e.g. order + clock) to find the minimal triggering condition.
- **FR-11** Produce a **reproduction recipe**: the exact command/environment that makes
  the test fail at ≥ 95% (target 100%).
- **FR-12** For order pollution, identify the polluting test(s) by bisection.
- **FR-13** Use git history to find when the flakiness started and which commits are related.

### 6.3 Fix & verification
- **FR-14** Propose a minimal patch, as a unified diff, for the confirmed category.
- **FR-15** Verify the patch in a sandbox copy: 0 failures in N runs under the triggering
  perturbation, plus the test still passes under the baseline condition.
- **FR-16** Never modify the user's repository without explicit human approval.

### 6.4 Human-in-the-loop
- **FR-17** Pause (LangGraph interrupt) and request approval for: exceeding the run budget,
  enabling network in the sandbox, and applying a patch.
- **FR-18** Approvals and rejections are recorded with timestamps; a rejection sends the
  workflow down an alternative path (e.g. report only).

### 6.5 Memory
- **FR-19** Persist every investigation (state checkpoints, experiments, verdicts).
- **FR-20** Store confirmed root causes in a knowledge base; when a new investigation
  starts, retrieve similar past cases (by embedding test code + failure fingerprint)
  to rank hypotheses.

### 6.6 MCP
- **FR-21** All repository, test-execution, CI-history and git access goes through MCP
  servers. Agents receive no direct file-system or subprocess access.
- **FR-22** Agents discover tools at runtime (`tools/list`). LLM-produced arguments are
  validated against each tool's `inputSchema` before invocation.
- **FR-23** A client-side permission policy enforces a per-agent tool allowlist and routes
  destructive tools through approval.

### 6.7 Dashboard (React)
- **FR-24** Start an investigation (repo, target, budget) and upload JUnit XML.
- **FR-25** Show the workflow graph live, with each node's state (pending / running / done / failed).
- **FR-26** A hypothesis board showing each hypothesis's status, failure rates and confidence intervals.
- **FR-27** An MCP inspector listing every tool call: server, tool, arguments, result, duration, errors.
- **FR-28** An approval panel for pending interrupts, showing the diff and verification statistics.
- **FR-29** Investigation history, plus an evaluation results page.

### 6.8 Observability & evaluation
- **FR-30** Record a trace for every agent step, LLM call (model, tokens, latency), MCP call,
  retry and error, all keyed by investigation ID.
- **FR-31** Redact secrets (env values, tokens) from logs and traces.
- **FR-32** An evaluation harness runs the system against the Flaky Zoo and reports the metrics in §10.

## 7. Non-functional requirements

| ID | Requirement |
|---|---|
| NFR-1 **Zero cost** | No paid APIs. LLM runs locally through Ollama. |
| NFR-2 **Hardware** | Runs on 16 GB RAM, 4-core laptop CPU, no GPU. Peak memory ≤ 10 GB (LLM + 2 sandbox containers). |
| NFR-3 **LLM budget** | ≤ 25 LLM calls per investigation. LLM is used only at decision points. |
| NFR-4 **Latency** | Typical investigation completes in ≤ 20 min on the target hardware. |
| NFR-5 **Isolation** | Sandbox containers: no network by default, read-only source mount, CPU/memory/PID limits, non-root user, auto-removed. |
| NFR-6 **Honesty** | No verdict without experiment evidence. "Inconclusive" is a valid outcome. |
| NFR-7 **Recoverability** | Every graph step is checkpointed. Killing the backend loses at most the in-flight step. |
| NFR-8 **Reproducibility** | Every experiment stores its full spec (command, env, perturbation, seed, image digest) and can be replayed. |
| NFR-9 **Security** | No secrets in code or logs. Configuration via environment variables. File access confined to the target repo. |
| NFR-10 **Quality** | Typed Python (Pydantic models), pytest suite, ruff lint, TypeScript frontend. |

## 8. Statistical decision rules

These rules are part of the spec because they are what makes the product trustworthy.

- **Baseline**: run the test `n₀` times (default 30) unperturbed → failure rate `p₀`.
- **Confirmed**: under perturbation, `n₁` runs (default 30) give failure rate `p₁`, with
  a one-sided Fisher exact test `p₁ > p₀` at p < 0.01, **and** `p₁ ≥ 0.5`.
- **Deterministic reproduction**: `p₁ = 1.0` over ≥ 20 runs.
- **Refuted**: the 95% upper bound on `p₁ − p₀` (Newcombe interval, built from Wilson
  intervals) is < 0.15. (Phase 8: 0.10 was unreachable at 30 runs, because 0/30 still allows
  a true rate of up to 11%.)
- Errors (container crash, timeout, collection error) are never counted as passes or failures.
- **Inconclusive**: anything else; the next experiment or more runs are scheduled while budget remains.
- **Fix verified**: 0 failures in ≥ 50 runs under the triggering perturbation (Wilson 95%
  upper bound on failure rate ≈ 7%) **and** 0 failures in ≥ 20 baseline runs.

## 9. Autonomy matrix

| Decision | Who decides |
|---|---|
| Which hypotheses to test, and in what order | Agents (autonomous) |
| Running experiments inside the sandbox, within budget | Autonomous |
| Hypothesis verdicts | Deterministic statistics code (not the LLM) |
| Exceeding the run budget | **Human approval** |
| Enabling network in the sandbox | **Human approval** |
| Applying a patch to the user's working tree | **Human approval** |
| Quarantining a test / opening a PR (roadmap) | **Human approval** |

## 10. Success metrics (evaluated on the Flaky Zoo)

| Metric | MVP target |
|---|---|
| Root-cause category accuracy | ≥ 80% |
| Deterministic reproduction rate (for reproducible categories) | ≥ 75% |
| False-flake rate (stable test labelled flaky) | 0% on control tests |
| Fix verification pass rate (for confirmed causes) | ≥ 60% |
| Tool selection accuracy (expected tool for hypothesis type) | ≥ 90% |
| Median LLM calls per investigation | ≤ 15 |
| Median wall-clock per investigation | ≤ 15 min |

The Flaky Zoo is a purpose-built repository of ~40 planted flaky tests (≈ 3–5 per category)
plus ~8 stable control tests, each labelled with its ground-truth category and polluter (if any).

## 11. System boundaries

**In scope (MVP)**: Python 3.10+ projects using pytest; local repositories; JUnit XML input;
local Docker sandbox; local Ollama models.

**Out of scope (MVP)**: other languages and test runners; flakes that depend on real
infrastructure (cloud services, specific CI hardware); managing CI providers; multi-user
authentication; hosted deployment.

## 12. Why agents instead of a script

- **The next step depends on evidence.** Which experiment to run next depends on what the
  code, the git history and the previous result showed. A fixed decision tree over 10
  categories × combinations of perturbations grows unmanageable; an agent plans over it.
- **Reading code is a judgement task.** Spotting that a fixture mutates a module-level cache
  used by another test needs semantic understanding; AST rules give candidates, the LLM
  ranks and explains them.
- **Fixes need code synthesis.** That is constrained, category-specific code generation, and it is always verified.
- **Where agents are *not* used**: running tests, statistics, fingerprinting, bisection
  mechanics, and verdicts are deterministic code. The design deliberately keeps the LLM
  out of anything that can be computed.

## 13. Expected outcomes

For each investigation the user receives:
1. Root-cause category and a plain-language explanation tied to file/line evidence.
2. A replayable reproduction recipe (or "inconclusive" plus the list of excluded causes).
3. A unified-diff fix with its verification statistics, applied only with approval.
4. A complete trace of agent decisions, MCP calls and experiments.

## 14. Limitations

- CPU-only inference makes the LLM steps slow (seconds per call), so investigations take minutes.
- Small local models are less reliable at tool-call arguments; this is mitigated with schema validation and retries, not hidden.
- Some flakes cannot be reproduced locally (CI-hardware timing, external services) and will correctly end as "inconclusive".
- Proposed fixes are minimal and category-specific; they are not a general code repair system.

## 15. Roadmap (post-MVP)

1. Jest (JavaScript) and JUnit (Java) adapters behind the same MCP interface.
2. GitHub Actions ingestion via the free API, and a GitHub App that comments diagnoses on flaky runs.
3. Suite-wide scheduled scans with a flakiness trend dashboard.
4. Merge gate: block PRs that introduce new flaky tests.
5. Shared knowledge base across repositories in an organisation.
