# Phase 8 — The Flaky Zoo and the testlab engine (in simple words)

## 1. The Flaky Zoo (`flaky_zoo/`)

A tiny fake app (`src/zoo/`) with tests that have **planted** flaky bugs.
We know the true cause of every one. That makes the zoo our **answer key**:
later, we check whether the agents find the right cause.

| Folder | Cause | How many |
|---|---|---|
| `tests/order` | One test leaves "dirt", another test fails after it | 5 |
| `tests/time` | Depends on the current time | 4 |
| `tests/tz` | Depends on the timezone | 3 |
| `tests/randomness` | Random numbers | 4 (1 cannot be forced) |
| `tests/hashorder` | Python set order | 3 |
| `tests/timing` | Too slow when the CPU is busy | 4 |
| `tests/parallel` | Two tests use the same file/port/database at once | 3 |
| `tests/leak` | Things are taken and never given back | 3 |
| `tests/environment` | Env variables, current folder, terminal width | 3 |
| `tests/external` | Needs the internet | 2 |
| `tests/controls` | **Stable** tests that look suspicious | 8 |

`flaky_zoo/cases.yaml` is the answer key: the true cause, plus the exact **trigger**
that makes each test fail.

Fun fact: on your laptop, `test_format_epoch_zero` already fails, because your laptop is on
India time (+05:30) and the test assumes UTC. That is a real timezone flake.

## 2. How one experiment runs

```text
Your code (ExperimentSpec)            "run test X 30 times with the clock at 23:30"
        |
perturbations.py                      checks the inputs, turns them into a RunPlan
        |
engine.py                             starts ONE locked Docker box (no internet, read-only code)
        |
   inside the box: hb_driver.py       for each run: fresh copy of the code -> new pytest process
        |              hb_plugin.py   inside pytest: sets order, seeds, fake clock, repeats
        |
   every run prints one line:         HB:{"run": 3, "outcome": "failed", ...}
        |
engine.py                             reads the lines live (progress!), builds the report
        |
ExperimentReport                      passes, failures, errors, fingerprints
```

### Why a fresh copy and a fresh Python for every run?
So one run cannot change the next one. Otherwise we would create new flakiness ourselves.
(The only exception is `repeat_in_process`, where repeating in one Python **is** the experiment.)

### Failure vs error
- **Failure** = the test ran and said "no". This counts.
- **Error** = we could not tell (box crashed, timeout, test not found). This **never** counts.
  Otherwise a broken box could "prove" a wrong cause.

### The 10 kinds of change ("perturbations")

| Kind | What it does |
|---|---|
| `freeze_clock` | Starts the clock at a chosen moment |
| `timezone` | Changes the local timezone |
| `random_seed` | Fixes the random numbers (a list = a different seed per run) |
| `hash_seed` | Fixes Python's set order (`PYTHONHASHSEED`) |
| `cpu_limit` | Gives the box less CPU |
| `parallel` | Runs the test at the same time as other tests |
| `repeat_in_process` | Runs the test many times in one Python process |
| `env` | Sets environment variables (some are protected) |
| `cwd` | Runs from another folder |
| `network` | Turns the internet on (**needs your approval**) |

Each one has an input form (JSON schema). Agents will discover these forms through MCP in Phase 11.

## 3. Fingerprints

Different runs give messages like `assert 0.731 <= 1.0` and `assert 1.094 <= 1.0`.
They are the same bug. A fingerprint removes the changing parts (numbers, temp paths)
and gives a short ID like `cc5eaa26ed49`. Same ID = same kind of failure.

## 4. The maths (`backend/heisenbug/stats/`)

| Result | Rule (simple version) |
|---|---|
| **Proved** | With the change it fails a lot more, and that cannot be luck (p < 0.01), and it fails at least half the time |
| **Ruled out** | The change makes at most a 15% difference |
| **Not sure yet** | Anything else -> run more experiments |
| **Fix accepted** | 0 failures in 50 runs with the trigger, AND 0 in 20 normal runs |

Example: 4 fails out of 30 vs 1 out of 30 is **"not sure yet"**. It could be luck.
The system must run more tests, not guess.

## 5. Bugs that the tests caught in this phase

- A clock input of `"yesterday"` was accepted. The schema check for dates silently did
  nothing (it needs an extra library). Now we check dates ourselves.
- The PRD's "ruled out" rule could never be reached at 30 runs. Fixed to 15%.

## 6. The first answer-key check failed 8 of 42 cases (and that was useful)

`scripts/validate_zoo.py` runs every case normally and with its trigger.
The first run: **34/42 OK**. The 8 failures taught us 3 real lessons:

| Problem | What was really going on | Fix |
|---|---|---|
| Timezone + frozen clock did not fail | The clock library (`time_machine`) also **switches the timezone** when you give it a date with a timezone. So our `TZ=Pacific/Kiritimati` was silently undone. | Give the clock a plain number (seconds since 1970), which does not touch the timezone. |
| Parallel tests failed only 1–4 times in 6 | pytest-xdist does not promise that two tests run **at the same moment**. | The driver now starts the partner test in its own process, waits 0.5 s, then starts the target. Overlap is guaranteed. |
| Thread test passed even at 10% CPU | Python's **GIL**: only one thread runs Python code at a time. The busy thread kept the GIL, so the "sleeping" main thread woke up late (0.56 s instead of 0.15 s), after the job was already done. | The planted job now does hashing, which releases the GIL, like real I/O. |

The lesson: **a test of the tester is needed.** Without this check, the agents would later
have been graded against a wrong answer key.
