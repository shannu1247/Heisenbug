"""The tool loop shared by all tool-using agents.

How one agent works (simple words):
  1. It gets a SMALL context (only what it needs) and a list of allowed tools.
  2. The LLM must call a tool every turn (tool_choice="required").
  3. Before running a tool, we check the arguments against the tool's JSON schema.
     Bad arguments are NOT sent to the tool: the error goes back to the LLM to fix.
  4. To finish, the LLM calls the special tool `submit_result`. Its arguments must match the
     agent's output model (Pydantic). If they do not, the error goes back to the LLM.
  5. There is a hard step limit, so an agent can never loop forever.

Tools come from a `ToolBox`. In production that is heisenbug.mcp.AgentToolBox (the MCP hub,
filtered by the agent's permissions); tests use small fakes. Agents do not know the difference.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

import jsonschema
from pydantic import BaseModel, ValidationError

from ..llm import LLMError, LLMGateway, ToolSpec
from ..llm.gateway import wire_name

T = TypeVar("T", bound=BaseModel)
SUBMIT = "submit_result"
MAX_TOOL_RESULT_CHARS = 3000  # keep the context small: the free plan allows 8000 tokens/minute


@dataclass
class ToolResult:
    text: str
    is_error: bool = False


class ToolBox(Protocol):
    """Anything that can list tools and run them (the MCP hub's AgentToolBox, or a fake)."""

    def specs(self) -> list[ToolSpec]: ...

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolResult: ...


@dataclass
class AgentStep:
    """One step, recorded for the UI trace. Holds no hidden reasoning, only actions."""

    step: int
    tool: str
    arguments: dict[str, Any]
    ok: bool
    result_preview: str


@dataclass
class AgentRun[T: BaseModel]:
    agent: str
    output: T | None
    status: str  # "done" | "incomplete"
    steps: list[AgentStep] = field(default_factory=list)
    invalid_tool_calls: int = 0  # wrong tool name or arguments not matching the schema


class AgentStepHook(Protocol):
    def __call__(self, agent: str, step: AgentStep) -> None: ...


async def run_tool_agent[T: BaseModel](*, agent: str, llm: LLMGateway, system: str, user: str,
                         toolbox: ToolBox, output_model: type[T], max_steps: int = 6,
                         on_step: Callable[[str, AgentStep], None] | None = None) -> AgentRun[T]:
    tools = {t.name: t for t in toolbox.specs()}
    submit = ToolSpec(SUBMIT, "Call this ONCE when you are done, with your final answer.",
                      output_model.model_json_schema())
    specs = [*tools.values(), submit]
    messages: list[dict] = [{"role": "system", "content": system},
                            {"role": "user", "content": user}]
    run: AgentRun[T] = AgentRun(agent=agent, output=None, status="incomplete")
    malformed_in_a_row = 0

    for step_no in range(1, max_steps + 1):
        if step_no == max_steps or malformed_in_a_row >= 2:
            return await _finalize(llm, agent, system, user, messages, output_model, run,
                                   step_no, on_step)
        result = await llm.chat(agent=agent, messages=messages, tools=specs,
                                tool_choice="required")
        malformed_in_a_row = malformed_in_a_row + 1 if result.malformed else 0
        if result.malformed:
            run.invalid_tool_calls += 1
            salvaged = salvage_answer(result.malformed_output, output_model)
            run.steps.append(AgentStep(step_no, "(malformed)", {}, salvaged is not None,
                                       result.malformed[:300]))
            if salvaged is not None:
                # The model wrote its final answer as text instead of calling submit_result.
                # It passed the SAME schema validation a real submit would, so accept it.
                run.output, run.status = salvaged, "done"
                return run
            messages.append({"role": "user", "content": (
                f"Your last reply was rejected: {result.malformed[:150]}. Do NOT write the "
                f"answer as text. Call the tool named {SUBMIT} with JSON arguments matching "
                "its schema (no markdown, no tables), or call one other tool.")})
            continue
        if not result.tool_calls:
            messages.append({"role": "user", "content": f"You must call a tool (or {SUBMIT})."})
            continue

        messages.append({"role": "assistant", "content": result.content or None, "tool_calls": [
            {"id": c.id, "type": "function",
             "function": {"name": wire_name(c.name), "arguments": c.raw_arguments or json.dumps(c.arguments)}}
            for c in result.tool_calls]})

        for call in result.tool_calls:
            reply, ok = await _handle_call(call.name, call.arguments, tools, toolbox,
                                           output_model, run)
            step = AgentStep(step_no, call.name, call.arguments, ok, reply[:300])
            run.steps.append(step)
            if on_step:
                on_step(agent, step)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": reply})
            if run.output is not None:
                run.status = "done"
                return run
    return run


async def _finalize[T: BaseModel](llm: LLMGateway, agent: str, system: str, user: str,
                                  messages: list[dict], output_model: type[T], run: AgentRun[T],
                                  step_no: int, on_step) -> AgentRun[T]:
    """The final answer in JSON mode (validated, with retries) instead of a tool call.

    Used on the last step, or after 2 malformed tool calls in a row: some models handle a big
    `submit_result` tool schema badly but produce valid JSON reliably in JSON mode."""
    results = [m["content"] for m in messages if m["role"] == "tool"]
    seen = "\n\n".join(f"[{i}] {r[:1500]}" for i, r in enumerate(results, 1))[-6000:]
    final_user = (f"{user}\n\nWhat your tool calls returned:\n{seen or '(no tool results)'}"
                  "\n\nGive your final answer now.")
    try:
        run.output = await llm.structured(agent=agent, system=system, user=final_user,
                                          schema=output_model)
        run.status, ok, preview = "done", True, "accepted"
    except LLMError as e:
        ok, preview = False, str(e)[:300]
    step = AgentStep(step_no, "(final answer, JSON mode)", {}, ok, preview)
    run.steps.append(step)
    if on_step:
        on_step(agent, step)
    return run


def salvage_answer[T: BaseModel](text: str, output_model: type[T]) -> T | None:
    """Find a JSON object in rejected model output that validates as the final answer.

    Handles  {"name": "json", "arguments": {...}}  and a bare  {...}  (also inside prose)."""
    if not text or "{" not in text:
        return None
    decoder = json.JSONDecoder()
    candidates: list[Any] = []
    i = text.find("{")
    while i != -1 and len(candidates) < 20:
        try:
            obj, _ = decoder.raw_decode(text, i)
            candidates.append(obj)
            if isinstance(obj, dict) and isinstance(obj.get("arguments"), (dict, str)):
                args = obj["arguments"]
                candidates.append(json.loads(args) if isinstance(args, str) else args)
        except ValueError:
            pass
        i = text.find("{", i + 1)
    for obj in reversed(candidates):  # the outermost/last complete answer wins
        if isinstance(obj, dict):
            try:
                return output_model.model_validate(obj)
            except ValidationError:
                continue
    return None


async def _handle_call[T: BaseModel](name: str, args: dict, tools: dict[str, ToolSpec], toolbox: ToolBox,
                       output_model: type[T], run: AgentRun[T]) -> tuple[str, bool]:
    if "__invalid_json__" in args:
        run.invalid_tool_calls += 1
        return "ERROR: your arguments were not valid JSON. Send valid JSON.", False

    if name == SUBMIT:
        try:
            run.output = output_model.model_validate(args)
            return "accepted", True
        except ValidationError as e:
            run.invalid_tool_calls += 1
            errs = "; ".join(f"{'.'.join(map(str, x['loc'])) or '(root)'}: {x['msg']}"
                             for x in e.errors()[:5])
            return f"ERROR: result rejected: {errs}. Fix it and call {SUBMIT} again.", False

    spec = tools.get(name)
    if spec is None:
        run.invalid_tool_calls += 1
        return f"ERROR: unknown tool {name!r}. Allowed: {sorted(tools)} or {SUBMIT}.", False
    try:
        jsonschema.validate(args, spec.input_schema)
    except jsonschema.ValidationError as e:
        run.invalid_tool_calls += 1
        return f"ERROR: invalid arguments for {name}: {e.message}", False

    try:
        res = await toolbox.call(name, args)
    except Exception as e:  # noqa: BLE001 - a broken tool must not crash the agent
        return f"ERROR: tool {name} failed: {type(e).__name__}: {str(e)[:300]}", False
    text = res.text if len(res.text) <= MAX_TOOL_RESULT_CHARS else \
        res.text[:MAX_TOOL_RESULT_CHARS] + f"\n... [truncated, {len(res.text)} chars total]"
    return ("ERROR: " + text) if res.is_error else text, not res.is_error


__all__ = ["AgentRun", "AgentStep", "LLMError", "ToolBox", "ToolResult", "run_tool_agent"]
