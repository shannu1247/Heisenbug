# Phase 7 — Setup (in simple words)

## What we did

1. **Made a separate git repo** for this project.
   Before, the folder was inside a git repo for your whole home folder.
2. **Chose and pinned library versions.** We checked each library on PyPI (the official
   Python package site) and wrote the exact version in `pyproject.toml`.
   "Pinned" means: always install exactly this version. Then the project works the same every time.
3. **Read the installed library code** to check that the names we planned to use really exist.
4. **Tested MCP** with a tiny server and client (`scripts/smoke_mcp.py`).
5. **Built the Docker sandbox** (`sandbox/Dockerfile`) and tested its safety rules.
6. **Created the React website** skeleton (`frontend/`).
7. **Wrote the settings file** (`backend/heisenbug/config.py`) and the first tests.
8. **Tested local AI models** (`scripts/bench_llm.py`) to choose the best one for this laptop.

## Two surprises we found (and why checking matters)

| Library | What we expected | What is really installed |
|---|---|---|
| MCP SDK | version 1.x, class `FastMCP` | **version 2.3**, class renamed to **`MCPServer`** |
| React | version 18 | **version 19** |

If we had written code from memory, the MCP part would have crashed on the first import.
This is why every phase checks the real installed code.

## How the pieces are installed

| Piece | Where | How to install |
|---|---|---|
| Python libraries | `venv/` | `venv\Scripts\pip install -r requirements.txt` |
| Website libraries | `frontend/node_modules/` | `cd frontend` then `npm install` |
| Sandbox image | Docker | `docker build -t heisenbug-sandbox:py3.12 sandbox` |
| AI models | Ollama | `ollama pull qwen3:4b` |

`requirements.txt` has one line: `-e .[dev]`. It means "install this project, and its
developer tools, using the list in `pyproject.toml`". So the list lives in one place only.

## Settings

All settings start with `HB_` and can be changed in a `.env` file.
See `.env.example`. No API keys are needed. Everything runs on your laptop.

## The MCP smoke test, line by line

```text
1. handshake ok, server = smoke     <- client and server said hello
2. discovered tool: add | schema    <- client asked "what tools do you have?"
3. call add(2, 3) -> 5              <- client used the tool
4. resource smoke://hello -> ...    <- client read a piece of data by its address
```

These 4 steps are exactly what our real agents will do, with real tools.

## Choosing the AI model

**First try: local models (Ollama).** It failed. `llama3.1:8b` needs 4.8 GB of free memory,
and the laptop had only 0.5–2 GB free (VS Code, browsers and Docker use the rest).

**Decision: use Groq's free plan.** Groq runs the models on its own fast chips.
Ollama stays in the code as an offline backup.
Embeddings (turning text into numbers to find similar cases) still run locally, because that model is small.

**The test** (`scripts/bench_llm.py`): 6 tasks like real agent tasks.
Example: "Run this test 30 times with the clock frozen at 23:59:59" -> the model must choose
`testlab.run_experiment` and fill in the inputs correctly. We check every input with jsonschema.

| Model (all free) | Native tool calling | JSON-text mode | Avg time |
|---|---|---|---|
| **openai/gpt-oss-120b** | **6/6** | **6/6** | 0.6 s |
| openai/gpt-oss-20b | 6/6 | 5/6 | 0.6 s |
| qwen/qwen3.8-27b | 6/6 | 6/6 | 0.4–2.6 s |

**Chosen:** `openai/gpt-oss-120b` (main) and `qwen/qwen3.8-27b` (backup when the main one is busy).

**Free plan limits (per model):** 1,000 requests per day, **8,000 tokens per minute**.
The per-minute token limit is the real limit for us. So the code must:
- send each agent only what it needs (small prompts),
- wait and retry when Groq says "too many requests",
- switch to the backup model when the main one is at its limit.

**Native tool calling won**, so agents will use it. We still check every input
against the tool's schema before calling the tool.

## The sandbox safety test

`sandbox/selftest/test_sandbox_rules.py` runs **inside** the box and tries to break the rules:

| Check | Result |
|---|---|
| Is it running as admin (root)? | No |
| Can it change your code? | No (read-only) |
| Can it write to its own copy? | Yes |
| Can it reach the internet? | No |
| Can we fake the clock? | Yes |
